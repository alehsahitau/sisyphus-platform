"""GAIA2 wrapper: локальные environment-tools и OracleEvent-оценка сценариев.

Запускается как `--command` native-адаптера GAIA2. Читает parquet-сценарии из
`BENCH_DATASET_DIR` (или JSON через `--scenario-file`/`GAIA2_SCENARIO_FILE`),
поднимает in-process `Gaia2Environment` с 12 приложениями, даёт агенту
`gaia2_list_apps`/`gaia2_read_app`/`gaia2_act`/`gaia2_current_time` и пишет
канонический JSONL trials. Это локальный dev-адаптер; официальный лидерборд
считается официальным `gaia2-runner`/evaluator-ом.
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

from devtools.bench.gaia2_env import (  # noqa: E402 - sys.path настроен выше для запуска скриптом
    Gaia2Environment,
    Gaia2Scenario,
    build_gaia2_tools,
    evaluate_gaia2,
    load_gaia2_scenario_file,
    load_gaia2_scenarios,
)
from devtools.bench.wrappers.pinchbench_agent import (  # noqa: E402 - общий разбор transcript/usage
    _collect_tool_stats,
    _content_text,
    _transcript_from_messages,
)

__all__ = ['Gaia2WrapperOptions', 'main']


@dataclass(frozen=True, slots=True)
class Gaia2WrapperOptions:
    """Параметры локального GAIA2 wrapper-а."""

    provider: str = ''
    model: str = ''
    configs: tuple[str, ...] = ()
    timeout_sec: float = 120.0
    scenario_file: str = ''


def _parse_args(argv: list[str] | None) -> tuple[Gaia2WrapperOptions, list[str], int | None]:
    parser = argparse.ArgumentParser(description='GAIA2 Sisyphus environment wrapper')
    parser.add_argument('--provider', default=os.environ.get('BENCH_PROVIDER', ''))
    parser.add_argument('--model', default=os.environ.get('BENCH_MODEL', ''))
    parser.add_argument('--configs', default='', help='список configs через запятую')
    parser.add_argument('--scenario-file', default=os.environ.get('GAIA2_SCENARIO_FILE', ''))
    parser.add_argument('--timeout-sec', type=float, default=float(os.environ.get('BENCH_TASK_TIMEOUT_SEC') or 120))
    args = parser.parse_args(argv)
    raw_ids = os.environ.get('BENCH_TASK_IDS', '')
    task_ids = [item.strip() for item in raw_ids.split(',') if item.strip()]
    raw_limit = os.environ.get('BENCH_LIMIT', '').strip()
    limit = int(raw_limit) if raw_limit else None
    options = Gaia2WrapperOptions(
        provider=args.provider.strip(),
        model=args.model.strip(),
        configs=tuple(item.strip() for item in args.configs.split(',') if item.strip()),
        timeout_sec=max(1.0, float(args.timeout_sec)),
        scenario_file=args.scenario_file.strip(),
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


async def _build_gaia2_handle(*, model: Any, env: Gaia2Environment, options: Gaia2WrapperOptions) -> Any:
    from src.agent_core.agents.factory import build_agent  # noqa: PLC0415 - тяжёлый импорт только в runner-е
    from src.agent_core.agents.settings import AgentCapabilities, AgentSpec  # noqa: PLC0415 - тяжёлый импорт

    spec = AgentSpec(
        name='gaia2_solver',
        system_prompt=(
            'You are an autonomous assistant solving a GAIA2 scenario. Use the provided environment tools '
            'to inspect apps (Contacts, Emails, Messages, Chats, Calendar, Files, Shopping, RentAFlat, City, '
            'Cabs, InternalContacts, AgentUserInterface), perform the required actions, and reply to the user '
            'in AgentUserInterface.send_message_to_user. Do not invent data: read app state first. Finish '
            'with a concise final answer to the user.'
        ),
        provider=options.provider or None,
        tools=tuple(build_gaia2_tools(env)),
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


async def _run_scenario(
    scenario: Gaia2Scenario,
    options: Gaia2WrapperOptions,
    *,
    run_id: str,
    model_factory: Callable[[], Any] | None = None,
    handle_factory: Callable[..., Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Выполнить один GAIA2-сценарий и вернуть канонический trial + details."""
    from src.agent_core.models import get_chat_model  # noqa: PLC0415 - модель строится из конфига стенда

    started = time.monotonic()
    env = Gaia2Environment(scenario.scenario)
    details: dict[str, Any] = {
        'task_id': scenario.task_id,
        'category': scenario.config,
        'config': scenario.config,
        'prompt': scenario.prompt,
        'workspace_mode': 'in-process',
        'wrapper_version': 'gaia2-local-1',
        'grading_type': 'environment_oracle',
    }
    try:
        model = (model_factory or (lambda: get_chat_model(options.provider or None, model=options.model or None)))()
        factory = handle_factory or _build_gaia2_handle
        handle = await factory(model=model, env=env, options=options)
        state = await asyncio.wait_for(
            handle.ainvoke(
                scenario.prompt,
                thread_id=f'{run_id}-{scenario.task_id}',
                user_id='benchmark',
                run_id=f'{run_id}-{scenario.task_id}',
            ),
            timeout=options.timeout_sec,
        )
        messages = list(state.get('messages', [])) if isinstance(state, dict) else []
        final_reply = _last_assistant_text(messages)
        transcript, usage = _transcript_from_messages(messages)
        tool_stats = _collect_tool_stats(messages)
        evaluation = evaluate_gaia2(env, scenario.scenario, final_reply)
        status = 'passed' if evaluation['passed'] else 'failed'
        score = float(evaluation['score'])
        error = ''
    except Exception as exc:  # noqa: BLE001 - ошибка одного сценария фиксируется отдельным trial-ом
        latency_ms = round((time.monotonic() - started) * 1000, 1)
        error = f'{type(exc).__name__}: {str(exc)[:500]}'
        details.update({'error': error, 'actions': env.action_log, 'latency_ms': latency_ms})
        row = {
            'task_id': scenario.task_id,
            'status': 'error',
            'passed': False,
            'score': 0.0,
            'category': scenario.config,
            'latency_ms': latency_ms,
            'cost_usd': None,
            'error': error,
            'trace_id': None,
            'metadata': {
                'wrapper_version': 'gaia2-local-1',
                'workspace_mode': 'in-process',
                'grading_type': 'environment_oracle',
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
        'wrapper_version': 'gaia2-local-1',
        'workspace_mode': 'in-process',
        'grading_type': 'environment_oracle',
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
        'task_id': scenario.task_id,
        'status': status,
        'passed': evaluation['passed'],
        'score': score,
        'category': scenario.config,
        'latency_ms': latency_ms,
        'cost_usd': None,
        'error': error or None,
        'trace_id': None,
        'metadata': metadata,
    }
    return row, details


async def _run_selected(
    scenarios: list[Gaia2Scenario],
    *,
    options: Gaia2WrapperOptions,
    run_dir: Path,
    output_path: Path,
    run_id: str,
    model_factory: Callable[[], Any] | None = None,
    handle_factory: Callable[..., Any] | None = None,
) -> int:
    details_dir = run_dir / 'task-details'
    details_dir.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open('w', encoding='utf-8') as sink:
        for scenario in scenarios:
            row, details = await _run_scenario(
                scenario,
                options,
                run_id=run_id,
                model_factory=model_factory,
                handle_factory=handle_factory,
            )
            (details_dir / f'{scenario.task_id}.json').write_text(
                json.dumps(details, ensure_ascii=False, indent=2, default=str),
                encoding='utf-8',
            )
            sink.write(json.dumps(row, ensure_ascii=False) + '\n')
            sink.flush()
            print(f'[gaia2-wrapper] {scenario.task_id}: status={row["status"]} score={row["score"]}', flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Выполнить выбранные GAIA2-сценарии локальным wrapper-ом."""
    os.environ.setdefault('APP_CONFIG_DIR', str(_REPO_ROOT))
    options, task_ids, limit = _parse_args(argv)
    output_path = Path(os.environ.get('BENCH_OUTPUT_JSONL') or '').resolve()
    run_dir = Path(os.environ.get('BENCH_RUN_DIR') or output_path.parent).resolve()
    if not os.environ.get('BENCH_OUTPUT_JSONL'):
        print('[gaia2-wrapper] BENCH_OUTPUT_JSONL не задан', file=sys.stderr)
        return 2
    scenario_file = Path(options.scenario_file).resolve() if options.scenario_file else None
    if scenario_file is not None and scenario_file.is_file():
        scenarios = load_gaia2_scenario_file(scenario_file)
        if task_ids:
            wanted = set(task_ids)
            scenarios = [item for item in scenarios if item.task_id in wanted]
        if limit is not None and limit > 0:
            scenarios = scenarios[:limit]
    else:
        payload_dir = Path(os.environ.get('BENCH_DATASET_DIR') or '').resolve()
        if not str(payload_dir) or not payload_dir.is_dir():
            print('[gaia2-wrapper] BENCH_DATASET_DIR не задан или не найден', file=sys.stderr)
            return 2
        try:
            scenarios = load_gaia2_scenarios(
                payload_dir,
                configs=list(options.configs) or None,
                task_ids=task_ids or None,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001 - понятная ошибка запуска
            print(
                f'[gaia2-wrapper] не удалось загрузить сценарии: {type(exc).__name__}: {str(exc)[:300]}',
                file=sys.stderr,
            )
            return 2
    if not scenarios:
        print('[gaia2-wrapper] не выбрано ни одного сценария', file=sys.stderr)
        return 2
    run_id = run_dir.name or 'gaia2-run'
    return asyncio.run(
        _run_selected(
            scenarios,
            options=options,
            run_dir=run_dir,
            output_path=output_path,
            run_id=run_id,
        )
    )


if __name__ == '__main__':
    raise SystemExit(main())
