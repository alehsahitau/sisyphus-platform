"""tau2 wrapper: доменные tools, user simulator и локальная оценка задач.

Запускается как `--command` native-адаптера tau2 (нужно указать `--domain` или
`BENCH_TAU2_DOMAIN`). Для каждой задачи поднимает `Tau2Environment` над
`policy.md`/`db.json`/`documents`, даёт агенту `tau2_*`-инструменты, ведёт
диалог через `Tau2UserSimulator` и пишет канонический JSONL trials. Оценка
локальная (сверка action_log/communicate_info с `evaluation_criteria`); для
официального reward используется `tau2` CLI.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from devtools.bench.tau2_env import (  # noqa: E402 - sys.path настроен выше для запуска скриптом
    Tau2Environment,
    Tau2Task,
    Tau2UserSimulator,
    build_tau2_tools,
    evaluate_tau2,
    load_tau2_tasks,
)
from devtools.bench.wrappers.pinchbench_agent import (  # noqa: E402 - общий разбор transcript/usage
    _collect_tool_stats,
    _content_text,
    _transcript_from_messages,
)

__all__ = ['Tau2WrapperOptions', 'main']


@dataclass(frozen=True, slots=True)
class Tau2WrapperOptions:
    """Параметры локального tau2 wrapper-а."""

    domain: str = ''
    provider: str = ''
    model: str = ''
    timeout_sec: float = 120.0
    max_turns: int = 3


def _parse_args(argv: list[str] | None) -> tuple[Tau2WrapperOptions, list[str], int | None]:
    parser = argparse.ArgumentParser(description='tau2 Sisyphus domain wrapper')
    parser.add_argument('--domain', default=os.environ.get('BENCH_TAU2_DOMAIN', ''))
    parser.add_argument('--provider', default=os.environ.get('BENCH_PROVIDER', ''))
    parser.add_argument('--model', default=os.environ.get('BENCH_MODEL', ''))
    parser.add_argument('--timeout-sec', type=float, default=float(os.environ.get('BENCH_TASK_TIMEOUT_SEC') or 120))
    parser.add_argument('--max-turns', type=int, default=int(os.environ.get('BENCH_TAU2_MAX_TURNS') or 3))
    args = parser.parse_args(argv)
    raw_ids = os.environ.get('BENCH_TASK_IDS', '')
    task_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
    raw_limit = os.environ.get('BENCH_LIMIT', '').strip()
    limit = int(raw_limit) if raw_limit else None
    options = Tau2WrapperOptions(
        domain=args.domain.strip(),
        provider=args.provider.strip(),
        model=args.model.strip(),
        timeout_sec=max(1.0, float(args.timeout_sec)),
        max_turns=max(1, min(int(args.max_turns), 6)),
    )
    return options, task_ids, limit


def _last_assistant_text(messages: list[Any]) -> str:
    for message in reversed(messages):
        role = str(getattr(message, 'type', '') or getattr(message, 'role', '') or '').lower()
        if role in {'ai', 'assistant'}:
            text = _content_text(getattr(message, 'content', '')).strip()
            if text:
                return text
    return ''


async def _build_tau2_handle(*, model: Any, env: Tau2Environment, options: Tau2WrapperOptions) -> Any:
    from src.agent_core.agents.factory import build_agent  # noqa: PLC0415 - тяжёлый импорт только в runner-е
    from src.agent_core.agents.settings import AgentCapabilities, AgentSpec  # noqa: PLC0415 - тяжёлый импорт

    policy = env.policy_text or 'Политика домена не задана; следуй здравому смыслу и данным инструментов.'
    spec = AgentSpec(
        name='tau2_solver',
        system_prompt=(
            'You are a customer-service agent solving a tau2-bench task. Follow the domain policy exactly. '
            'Inspect domain data with tau2_db_query/tau2_documents_search, perform required actions with '
            'tau2_action, and answer the user. Never invent data that is not returned by tools.\n\n'
            f'<domain_policy>\n{policy}\n</domain_policy>'
        ),
        provider=options.provider or None,
        tools=tuple(build_tau2_tools(env)),
        capabilities=AgentCapabilities(
            todo_list=False,
            filesystem_mode='none',
            allow_shell_execute=False,
            allow_user_mcp=False,
            general_purpose_subagent=False,
            model_call_limit=25,
            tool_call_limit=40,
            interrupt_on={},
        ),
    )
    return await build_agent(spec, model=model, tracing=False)


async def _run_task(
    task: Tau2Task,
    domain_dir: Path,
    options: Tau2WrapperOptions,
    *,
    run_id: str,
    model_factory: Callable[[], Any] | None = None,
    handle_factory: Callable[..., Any] | None = None,
    simulator: Tau2UserSimulator | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Выполнить одну tau2-задачу и вернуть канонический trial + details."""
    from src.agent_core.models import get_chat_model  # noqa: PLC0415 - модель строится из конфига стенда

    started = time.monotonic()
    env = Tau2Environment(domain_dir, task.task)
    user = simulator or Tau2UserSimulator(task.task)
    details: dict[str, Any] = {
        'task_id': task.task_id,
        'category': task.domain,
        'domain': task.domain,
        'prompt': task.prompt,
        'workspace_mode': 'in-process',
        'wrapper_version': 'tau2-local-1',
        'grading_type': 'domain_criteria',
    }
    messages_all: list[Any] = []
    try:
        model = (model_factory or (lambda: get_chat_model(options.provider or None, model=options.model or None)))()
        factory = handle_factory or _build_tau2_handle
        handle = await factory(model=model, env=env, options=options)
        deadline = time.monotonic() + options.timeout_sec
        prompt = user.initial_message()
        thread_id = f'{run_id}-{task.task_id}'
        seen = 0
        final_reply = ''
        for turn in range(options.max_turns):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'таймаут задачи {task.task_id} ({options.timeout_sec:.1f}s)')
            state = await asyncio.wait_for(
                handle.ainvoke(
                    prompt,
                    thread_id=thread_id,
                    user_id='benchmark',
                    run_id=f'{run_id}-{task.task_id}-{turn}',
                ),
                timeout=remaining,
            )
            messages = list(state.get('messages', [])) if isinstance(state, dict) else []
            messages_all.extend(messages[seen:])
            seen = len(messages)
            final_reply = _last_assistant_text(messages) or final_reply
            next_prompt = user.next_message(final_reply)
            if not next_prompt:
                break
            prompt = next_prompt
        transcript, usage = _transcript_from_messages(messages_all)
        tool_stats = _collect_tool_stats(messages_all)
        evaluation = evaluate_tau2(env, task.task, final_reply)
        status = 'passed' if evaluation['passed'] else 'failed'
        score = float(evaluation['score'])
        error = ''
    except Exception as exc:  # noqa: BLE001 - ошибка одной задачи фиксируется отдельным trial-ом
        latency_ms = round((time.monotonic() - started) * 1000, 1)
        error = f'{type(exc).__name__}: {str(exc)[:500]}'
        details.update({'error': error, 'actions': env.action_log, 'latency_ms': latency_ms})
        row = {
            'task_id': task.task_id,
            'status': 'error',
            'passed': False,
            'score': 0.0,
            'category': task.domain,
            'latency_ms': latency_ms,
            'cost_usd': None,
            'error': error,
            'trace_id': None,
            'metadata': {
                'wrapper_version': 'tau2-local-1',
                'workspace_mode': 'in-process',
                'grading_type': 'domain_criteria',
                'tool_calls': {},
                'tool_call_count': 0,
                'tool_error_count': 0,
                'input_tokens': 0,
                'output_tokens': 0,
                'total_tokens': 0,
                'request_count': 0,
                'breakdown': {},
            },
        }
        return row, details
    latency_ms = round((time.monotonic() - started) * 1000, 1)
    details.update(
        {
            'transcript': transcript,
            'usage': usage,
            'tool_calls': tool_stats,
            'actions': env.action_log,
            'evaluation': evaluation,
            'score': score,
            'breakdown': evaluation['breakdown'],
            'notes': evaluation['notes'],
            'latency_ms': latency_ms,
        }
    )
    metadata = {
        'wrapper_version': 'tau2-local-1',
        'workspace_mode': 'in-process',
        'grading_type': 'domain_criteria',
        'tool_calls': tool_stats,
        'tool_call_count': sum(item['calls'] for item in tool_stats.values()),
        'tool_error_count': sum(item['errors'] for item in tool_stats.values()),
        'input_tokens': usage['input_tokens'],
        'output_tokens': usage['output_tokens'],
        'total_tokens': usage['total_tokens'],
        'request_count': usage['request_count'],
        'breakdown': evaluation['breakdown'],
    }
    row = {
        'task_id': task.task_id,
        'status': status,
        'passed': evaluation['passed'],
        'score': score,
        'category': task.domain,
        'latency_ms': latency_ms,
        'cost_usd': None,
        'error': error or None,
        'trace_id': None,
        'metadata': metadata,
    }
    return row, details


async def _run_selected(  # noqa: PLR0913 - параметры runner-а и зависимостей
    tasks: list[Tau2Task],
    domain_dir: Path,
    *,
    options: Tau2WrapperOptions,
    run_dir: Path,
    output_path: Path,
    run_id: str,
    model_factory: Callable[[], Any] | None = None,
    handle_factory: Callable[..., Any] | None = None,
    simulator: Tau2UserSimulator | None = None,
) -> int:
    details_dir = run_dir / 'task-details'
    details_dir.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('w', encoding='utf-8') as sink:
        for task in tasks:
            row, details = await _run_task(
                task,
                domain_dir,
                options,
                run_id=run_id,
                model_factory=model_factory,
                handle_factory=handle_factory,
                simulator=simulator,
            )
            (details_dir / f'{task.task_id}.json').write_text(
                json.dumps(details, ensure_ascii=False, indent=2, default=str),
                encoding='utf-8',
            )
            sink.write(json.dumps(row, ensure_ascii=False) + '\n')
            sink.flush()
            print(f'[tau2-wrapper] {task.task_id}: status={row["status"]} score={row["score"]}', flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Выполнить выбранные tau2-задачи локальным wrapper-ом."""
    os.environ.setdefault('APP_CONFIG_DIR', str(_REPO_ROOT))
    options, task_ids, limit = _parse_args(argv)
    if not options.domain:
        print('[tau2-wrapper] укажите --domain или BENCH_TAU2_DOMAIN', file=sys.stderr)
        return 2
    output_path = Path(os.environ.get('BENCH_OUTPUT_JSONL') or '').resolve()
    run_dir = Path(os.environ.get('BENCH_RUN_DIR') or output_path.parent).resolve()
    payload_dir = Path(os.environ.get('BENCH_DATASET_DIR') or '').resolve()
    if not os.environ.get('BENCH_OUTPUT_JSONL') or not str(payload_dir) or not payload_dir.is_dir():
        print('[tau2-wrapper] нужны BENCH_OUTPUT_JSONL и существующий BENCH_DATASET_DIR', file=sys.stderr)
        return 2
    domain_dir = payload_dir / 'data' / 'tau2' / 'domains' / options.domain
    try:
        tasks = load_tau2_tasks(payload_dir, options.domain, task_ids=task_ids or None, limit=limit)
    except Exception as exc:  # noqa: BLE001 - понятная ошибка запуска
        print(f'[tau2-wrapper] не удалось загрузить задачи: {type(exc).__name__}: {str(exc)[:300]}', file=sys.stderr)
        return 2
    if not tasks:
        print('[tau2-wrapper] не выбрано ни одной задачи', file=sys.stderr)
        return 2
    run_id = run_dir.name or 'tau2-run'
    return asyncio.run(
        _run_selected(
            tasks,
            domain_dir,
            options=options,
            run_dir=run_dir,
            output_path=output_path,
            run_id=run_id,
        )
    )


if __name__ == '__main__':
    raise SystemExit(main())
