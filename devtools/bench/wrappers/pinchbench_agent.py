"""PinchBench wrapper v2: Sisyphus middleware, sandbox-воркеры, таймауты и судья.

Запускается как `--command` native-адаптера PinchBench. Читает контракт
окружения (`BENCH_DATASET_DIR`, `BENCH_OUTPUT_JSONL`, `BENCH_RUN_DIR`,
`BENCH_TASK_IDS`, `BENCH_PROVIDER`, `BENCH_MODEL`) и пишет канонический JSONL
trials. Отличия от v1:

* агент собирается через `build_agent`/`AgentSpec` с middleware-бюджетами,
  retry/loop guard, контекстным окном и HITL-политикой продукта, а не голым
  `create_deep_agent`;
* в sandbox-режиме доступны `code_worker` и `data_analyst` (data-tools только
  у аналитика), а workspace материализуется в Docker/E2B и обратно для grading;
* учитываются `task.timeout_seconds`, fixtures из `assets/`, tool-call
  статистика, токены и необязательная стоимость по ценам 1M токенов;
* `hybrid`/`llm_judge` оцениваются официальным `lib_grading` с судьёй на
  Sisyphus-модели; ошибка судьи не превращается в `passed`.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import shlex
import shutil
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

__all__ = [
    'WrapperOptions',
    'main',
]

_WRAPPER_VERSION = '2'
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_MAX_SANDBOX_FILES = 1000
_MAX_MATERIALIZED_BYTES = 50 * 1024 * 1024
_SHIM_DIR = Path(__file__).resolve().parent.parent / 'shims'
_BENCH_INTERNAL_FILES = frozenset({'.profile'})
_BENCH_INTERNAL_PREFIXES = ('.sisyphus/', '.bench_bin/', '.bench_state/')


def _is_bench_internal(relative: str) -> bool:
    return relative in _BENCH_INTERNAL_FILES or any(relative.startswith(prefix) for prefix in _BENCH_INTERNAL_PREFIXES)


@contextmanager
def _shell_execute_scope(enabled: bool) -> Generator[None]:
    """Включить execute в harness-профиле только на время sandbox-прогона."""
    from src.agent_core.harness.profiles import set_shell_execute_allowed  # noqa: PLC0415 - нужен только runner-у

    previous = set_shell_execute_allowed(enabled)
    try:
        yield
    finally:
        set_shell_execute_allowed(previous)


@dataclass(frozen=True, slots=True)
class WrapperOptions:
    """Параметры запуска PinchBench wrapper v2."""

    workspace_mode: str = 'auto'
    provider: str = ''
    model: str = ''
    judge_provider: str = ''
    judge_model: str = ''
    timeout_multiplier: float = 1.0
    task_timeout_sec: float | None = None
    model_call_limit: int | None = None
    tool_call_limit: int | None = None
    max_total_tokens: int | None = None
    max_wall_clock_sec: float | None = None
    price_input_per_1m: float | None = None
    price_output_per_1m: float | None = None


def _load_pinchbench(payload_dir: Path) -> tuple[Any, Any]:
    scripts_dir = payload_dir / 'scripts'
    if not scripts_dir.is_dir():
        raise RuntimeError(f'PinchBench scripts not found: {scripts_dir}')
    scripts_text = str(scripts_dir)
    if scripts_text not in sys.path:
        sys.path.insert(0, scripts_text)
    lib_grading: Any = importlib.import_module('lib_grading')
    lib_tasks: Any = importlib.import_module('lib_tasks')

    return lib_tasks, lib_grading


def _split_task_ids(value: str) -> list[str]:
    return [item.strip() for item in value.split(',') if item.strip()]


def _select_tasks(
    tasks: list[Any],
    core_ids: list[str],
    *,
    task_ids: list[str],
    limit: int | None,
) -> list[Any]:
    by_id = {task.task_id: task for task in tasks}
    if task_ids:
        missing = [task_id for task_id in task_ids if task_id not in by_id]
        if missing:
            raise ValueError(f'неизвестные task_id: {missing}')
        selected = [by_id[task_id] for task_id in task_ids]
    else:
        if limit is None:
            raise ValueError('укажите --task-ids или --limit (все 147 задач требуют явного выбора)')
        order = core_ids or [task.task_id for task in tasks]
        selected = [by_id[task_id] for task_id in order if task_id in by_id]
    return selected[:limit] if limit is not None and limit > 0 else selected


def _workspace_dest(workspace: Path, raw_path: str) -> Path:
    """Разрешить путь fixture только внутри workspace задачи."""
    text = str(raw_path or '').strip()
    if not text or '\x00' in text:
        raise ValueError('fixture без корректного пути')
    candidate = Path(text)
    if candidate.is_absolute():
        raise ValueError(f'fixture вне workspace: {text}')
    root = workspace.resolve()
    dest = (root / candidate).resolve()
    if root not in dest.parents:
        raise ValueError(f'fixture вне workspace: {text}')
    return dest


def _prepare_workspace(payload_dir: Path, workspace: Path, task: Any) -> None:
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    assets_root = (payload_dir / 'assets').resolve()
    for file_spec in task.workspace_files:
        if not isinstance(file_spec, dict):
            continue
        if 'content' in file_spec:
            dest = _workspace_dest(workspace, str(file_spec.get('path') or file_spec.get('dest') or ''))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(str(file_spec['content']), encoding='utf-8')
            continue
        source_rel = str(file_spec.get('source') or '')
        dest_rel = str(file_spec.get('dest') or source_rel)
        dest = _workspace_dest(workspace, dest_rel)
        source = (assets_root / source_rel).resolve()
        if assets_root not in source.parents or not source.is_file():
            raise FileNotFoundError(f'fixture не скачан: {source_rel}')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(source.read_bytes())


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get('text')
                if isinstance(text, str):
                    parts.append(text)
        return '\n'.join(parts)
    return str(value or '')


def _tool_call_block(call: Any) -> dict[str, Any] | None:
    """Нормализовать tool call LangChain в блок `toolCall` канонического transcript."""
    if not isinstance(call, dict):
        return None
    raw_function = call.get('function')
    function = raw_function if isinstance(raw_function, dict) else {}
    name = str(call.get('name') or function.get('name') or '').strip()
    if not name:
        return None
    args = call.get('args')
    if args is None:
        args = call.get('arguments')
    if args is None:
        args = function.get('arguments')
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except ValueError:
            parsed = {'raw': args}
        args = parsed
    if not isinstance(args, dict):
        args = {} if args is None else {'value': args}
    block: dict[str, Any] = {'type': 'toolCall', 'name': name, 'arguments': args}
    call_id = call.get('id')
    if call_id:
        block['id'] = str(call_id)
    return block


def _transcript_from_messages(messages: list[Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Собрать канонический transcript PinchBench (toolCall/toolResult) и usage."""
    transcript: list[dict[str, Any]] = []
    usage = {'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0, 'request_count': 0}
    for message in messages:
        role = str(getattr(message, 'type', '') or getattr(message, 'role', '') or '').lower()
        normalized_role = {
            'ai': 'assistant',
            'human': 'user',
            'tool': 'toolResult',
            'system': 'system',
        }.get(role, role)
        text = _content_text(getattr(message, 'content', message))
        content_blocks: list[dict[str, Any]] = [{'type': 'text', 'text': text}] if text else []
        tool_calls = getattr(message, 'tool_calls', None) or []
        for call in tool_calls:
            block = _tool_call_block(call)
            if block is not None:
                content_blocks.append(block)
        if not content_blocks:
            continue
        payload: dict[str, Any] = {'role': normalized_role, 'content': content_blocks}
        if normalized_role == 'toolResult':
            call_id = getattr(message, 'tool_call_id', None)
            if call_id:
                payload['toolCallId'] = str(call_id)
            tool_name = getattr(message, 'name', None)
            if tool_name:
                payload['toolName'] = str(tool_name)
        transcript.append({'type': 'message', 'message': payload})
        if normalized_role == 'assistant':
            usage['request_count'] += 1
            raw_usage = getattr(message, 'usage_metadata', None)
            if isinstance(raw_usage, dict):
                usage['input_tokens'] += int(raw_usage.get('input_tokens') or 0)
                usage['output_tokens'] += int(raw_usage.get('output_tokens') or 0)
                usage['total_tokens'] += int(raw_usage.get('total_tokens') or 0)
    return transcript, usage


def _collect_tool_stats(messages: list[Any]) -> dict[str, dict[str, int]]:
    """Посчитать вызовы и ошибки инструментов по сообщениям графа."""
    stats: dict[str, dict[str, int]] = {}
    for message in messages:
        role = str(getattr(message, 'type', '') or getattr(message, 'role', '') or '').lower()
        if role in {'ai', 'assistant'}:
            for call in getattr(message, 'tool_calls', None) or []:
                if not isinstance(call, dict):
                    continue
                raw_name = call.get('name') or (call.get('function') or {}).get('name')
                name = str(raw_name or '').strip()
                if not name:
                    continue
                entry = stats.setdefault(name, {'calls': 0, 'errors': 0})
                entry['calls'] += 1
        elif role == 'tool':
            name = str(getattr(message, 'name', '') or '').strip()
            status = str(getattr(message, 'status', '') or '').lower()
            if name in stats and status == 'error':
                stats[name]['errors'] += 1
    return stats


def _compute_cost(
    *,
    input_tokens: int,
    output_tokens: int,
    price_input_per_1m: float | None,
    price_output_per_1m: float | None,
) -> float | None:
    if price_input_per_1m is None and price_output_per_1m is None:
        return None
    cost = (input_tokens / 1_000_000) * (price_input_per_1m or 0.0) + (output_tokens / 1_000_000) * (
        price_output_per_1m or 0.0
    )
    return round(cost, 6)


def _resolve_prices(options: WrapperOptions, provider: str, model_name: str) -> tuple[float | None, float | None]:
    if options.price_input_per_1m is not None or options.price_output_per_1m is not None:
        return options.price_input_per_1m, options.price_output_per_1m
    try:
        from src.agent_core.models.settings import LLMConfig  # noqa: PLC0415 - конфиг нужен только для расчёта цены

        pricing = LLMConfig.load().price_for(provider or None, model_name or None)
    except Exception:  # noqa: BLE001 - отсутствие pricing не должно ломать обёртку
        return None, None
    if pricing is None:
        return None, None
    return float(pricing.input_per_1m), float(pricing.output_per_1m)


def _system_prompt(
    *,
    workspace_mode: str,
    workspace_dir: str,
    has_workers: bool,
    has_web: bool = False,
) -> str:
    date = datetime.now(tz=UTC).date().isoformat()
    if workspace_mode == 'sandbox':
        location = (
            f'Your workspace is {workspace_dir} inside an isolated sandbox. Create and edit files using '
            f'absolute paths such as {workspace_dir}/weather.py; shell commands run in the sandbox without network.'
        )
    else:
        location = (
            "Your virtual filesystem root '/' is the isolated task workspace. "
            'Create and edit files at absolute paths such as /weather.py.'
        )
    if has_workers:
        delegation = (
            ' For tabular data analysis use start_async_task with subagent_type data_analyst; for code execution, '
            'multi-file edits that need shell, or running tests use subagent_type code_worker; for PDFs, '
            'DOCX/PPTX, HTML, large logs or transcripts use subagent_type doc_analyst. For gws/gh CLI workflows, '
            'run the CLI commands directly with execute in the sandbox so tool calls are visible in the transcript; '
            'use subagent_type integration_worker only for planning/synthesis if needed. After starting a task, '
            'finish your turn; the result arrives automatically in the continuation.'
        )
    else:
        delegation = ''
    web = ' Use web_search and fetch_page for current external facts and cite source URLs.' if has_web else ''
    return (
        'You are an autonomous benchmark agent. Use the available tools to inspect the workspace and complete '
        f'the user request. {location} Complete the request directly without asking clarifying questions; '
        f'create all requested files before finishing.{delegation}{web} Current date (UTC): {date}.'
    )


def _task_timeout(task: Any, options: WrapperOptions) -> float:
    if options.task_timeout_sec is not None:
        return max(1.0, float(options.task_timeout_sec))
    return max(1.0, float(getattr(task, 'timeout_seconds', 120) or 120) * options.timeout_multiplier)


def _mkdir_for(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _upload_workspace_to_sandbox(routing: Any, workspace: Path, workspace_dir: str) -> None:
    files: list[tuple[str, bytes]] = []
    for path in sorted(workspace.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(workspace).as_posix()
        if _is_bench_internal(rel) or '..' in rel.split('/'):
            continue
        files.append((f'{workspace_dir}/{rel}', path.read_bytes()))
    if not files:
        return
    responses = routing.upload_files(files)
    errors = [item for item in responses if getattr(item, 'error', None)]
    if errors:
        raise RuntimeError(f'не удалось загрузить fixtures в sandbox: {len(errors)} файл(ов)')


def _upload_benchmark_cli_shims(routing: Any, workspace_dir: str, timeout_sec: int) -> None:
    """Загрузить benchmark-only CLI-шимы gws/gh и PATH в sandbox workspace."""
    profile_line = f'export PATH={shlex.quote(f"{workspace_dir}/.bench_bin")}:$PATH\n'
    files = [
        (f'{workspace_dir}/.bench_bin/gws', (_SHIM_DIR / 'gws').read_bytes()),
        (f'{workspace_dir}/.bench_bin/gh', (_SHIM_DIR / 'gh').read_bytes()),
        (f'{workspace_dir}/.profile', profile_line.encode()),
    ]
    responses = routing.upload_files(files)
    errors = [item for item in responses if getattr(item, 'error', None)]
    if errors:
        raise RuntimeError(f'не удалось загрузить benchmark CLI-шимы: {len(errors)} файл(ов)')
    chmod = routing.execute(
        f'chmod +x {shlex.quote(workspace_dir)}/.bench_bin/gws {shlex.quote(workspace_dir)}/.bench_bin/gh',
        timeout=max(30, timeout_sec),
    )
    if getattr(chmod, 'exit_code', None) != 0:
        raise RuntimeError('не удалось сделать benchmark CLI-шимы исполняемыми')


def _sync_workspace_from_sandbox(  # noqa: C901, PLR0912 - материализация файлов и проверки путей
    routing: Any, workspace: Path, workspace_dir: str, timeout_sec: int
) -> list[str]:
    """Скачать итоговые файлы sandbox в host-workspace для официального grader."""
    response = routing.execute(f'find {shlex.quote(workspace_dir)} -type f -print', timeout=max(30, timeout_sec))
    if getattr(response, 'exit_code', None) != 0:
        raise RuntimeError('не удалось перечислить файлы sandbox-workspace')
    paths: list[str] = []
    for line in str(getattr(response, 'output', '') or '').splitlines():
        candidate = line.strip()
        if not candidate.startswith(f'{workspace_dir}/'):
            continue
        rel = candidate[len(workspace_dir) + 1 :]
        if not rel or _is_bench_internal(rel) or '..' in rel.split('/'):
            continue
        if len(paths) >= _MAX_SANDBOX_FILES:
            break
        paths.append(candidate)
    downloads = routing.download_files(paths) if paths else []
    if workspace.exists():
        for child in list(workspace.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
    else:
        workspace.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    total_bytes = 0
    root_resolved = workspace.resolve()
    for source_path, download in zip(paths, downloads, strict=True):
        error = getattr(download, 'error', None)
        if error:
            warnings.append(f'{source_path}: {error}')
            continue
        content = getattr(download, 'content', None)
        if not isinstance(content, (bytes, bytearray)):
            warnings.append(f'{source_path}: нет содержимого')
            continue
        if len(content) > _MAX_MATERIALIZED_BYTES or total_bytes + len(content) > _MAX_MATERIALIZED_BYTES:
            warnings.append(f'{source_path}: файл пропущен из-за размера')
            continue
        rel = source_path[len(workspace_dir) + 1 :]
        dest = (root_resolved / rel).resolve()
        if root_resolved not in dest.parents:
            warnings.append(f'{source_path}: недопустимый путь')
            continue
        _mkdir_for(dest)
        dest.write_bytes(bytes(content))
        total_bytes += len(content)
    return warnings


async def _build_task_handle(
    *,
    model: Any,
    backend: Any,
    workspace_mode: str,
    workspace_dir: str,
    options: WrapperOptions,
    tools: Sequence[Any] = (),
    async_workers: Sequence[Any] = (),
    subagent_tasks: Any | None = None,
) -> Any:
    from src.agent_core.agents.factory import build_agent  # noqa: PLC0415 - тяжёлый импорт только в runner-е
    from src.agent_core.agents.settings import AgentCapabilities, AgentSpec  # noqa: PLC0415 - тяжёлый импорт

    capability_kwargs: dict[str, Any] = {
        'todo_list': True,
        'filesystem_mode': 'all',
        'allow_shell_execute': workspace_mode == 'sandbox',
        'allow_user_mcp': False,
        'interrupt_on': {},
    }
    if async_workers:
        capability_kwargs['async_subagents'] = tuple(async_workers)
    if options.model_call_limit is not None:
        capability_kwargs['model_call_limit'] = options.model_call_limit
    if options.tool_call_limit is not None:
        capability_kwargs['tool_call_limit'] = options.tool_call_limit
    if options.max_total_tokens is not None:
        capability_kwargs['max_total_tokens'] = options.max_total_tokens
    if options.max_wall_clock_sec is not None:
        capability_kwargs['max_wall_clock_sec'] = options.max_wall_clock_sec
    spec = AgentSpec(
        name='pinchbench_solver',
        system_prompt=_system_prompt(
            workspace_mode=workspace_mode,
            workspace_dir=workspace_dir,
            has_workers=bool(async_workers),
            has_web=bool(tools),
        ),
        provider=options.provider or None,
        tools=tuple(tools),
        capabilities=AgentCapabilities(**capability_kwargs),
        backend=backend,
    )
    if not async_workers:
        return await build_agent(spec, model=model, tracing=False)
    from langgraph.checkpoint.memory import InMemorySaver  # noqa: PLC0415 - benchmark-контур без БД

    from src.agent_core.agents.builders import MiddlewareDependencies  # noqa: PLC0415 - только async-путь
    from src.agent_core.agents.settings import AgentRuntimeConfig  # noqa: PLC0415 - только async-путь

    runtime = AgentRuntimeConfig.load().model_copy(update={'checkpoint_durability': 'sync'})
    deps = MiddlewareDependencies(subagent_tasks=subagent_tasks)
    return await build_agent(
        spec,
        model=model,
        config=runtime,
        deps=deps,
        checkpointer=InMemorySaver(),
        tracing=False,
    )


class _InMemorySearchUsage:
    """Локальный счётчик поисковых вызовов для benchmark-wrapper-а (без БД)."""

    def __init__(self) -> None:
        self._counts: dict[tuple[str, str], int] = {}

    async def claim(self, *, conversation_id: str, user_id: str) -> int:
        """Вернуть следующий номер поискового вызова в разговоре."""
        key = (user_id, conversation_id)
        self._counts[key] = self._counts.get(key, 0) + 1
        return self._counts[key]


def _build_bench_web_tools() -> tuple[Any, ...]:
    """Собрать generic `web_search`/`fetch_page` для benchmark-агента."""
    from src.bootstrap.factories.web_access import build_public_web, build_web_search_service  # noqa: PLC0415 - ленивый импорт
    from src.bootstrap.tools.web_tools import build_web_tools  # noqa: PLC0415 - ленивый импорт

    search_service = None
    fetcher = None
    try:
        search_service = build_web_search_service(usage=_InMemorySearchUsage())
    except Exception as exc:  # noqa: BLE001 - недоступный поиск не должен ломать benchmark
        print(f'[pinchbench-wrapper-v2] web_search недоступен: {type(exc).__name__}', file=sys.stderr)
    try:
        fetcher = build_public_web()
    except Exception as exc:  # noqa: BLE001 - недоступный fetch не должен ломать benchmark
        print(f'[pinchbench-wrapper-v2] fetch_page недоступен: {type(exc).__name__}', file=sys.stderr)
    return build_web_tools(search_service=search_service, fetcher=fetcher)


def _make_judge_callable(options: WrapperOptions) -> Callable[..., dict[str, Any]]:
    def _call_judge_api(*, prompt: str, model: str, timeout_seconds: float = 120.0) -> dict[str, Any]:
        del model
        from langchain_core.messages import HumanMessage, SystemMessage  # noqa: PLC0415 - ленивый импорт LLM-зависимости

        from src.agent_core.models import get_chat_model  # noqa: PLC0415 - модель нужна только для grading

        try:
            judge = get_chat_model(
                options.judge_provider or options.provider or None,
                model=options.judge_model or options.model or None,
                timeout=timeout_seconds,
            )
            response = judge.invoke(
                [
                    SystemMessage(
                        content=(
                            'You are a strict grading function. Respond with ONLY a JSON object, '
                            'no prose, no markdown fences, no extra text.'
                        )
                    ),
                    HumanMessage(content=prompt),
                ]
            )
            return {'status': 'success', 'text': _content_text(getattr(response, 'content', response))}
        except Exception as exc:  # noqa: BLE001 - ошибка судьи фиксируется в notes/grade
            return {'status': 'error', 'text': '', 'error': f'{type(exc).__name__}: {str(exc)[:200]}'}

    return _call_judge_api


def _grade_task(
    *,
    task: Any,
    payload_dir: Path,
    workspace: Path,
    transcript: list[dict[str, Any]],
    lib_grading: Any,
    options: WrapperOptions,
) -> tuple[Any, str]:
    """Оценить задачу официальным grader-ом; вернуть `(GradeResult, status_error)`."""
    execution = {'transcript': transcript, 'workspace': str(workspace), 'status': 'success'}
    original_judge = getattr(lib_grading, 'call_judge_api', None)
    if task.grading_type != 'automated' and original_judge is not None:
        lib_grading.call_judge_api = _make_judge_callable(options)
    try:
        grade = lib_grading.grade_task(
            task=task,
            execution_result=execution,
            skill_dir=payload_dir,
            judge_model=f'{options.judge_provider or options.provider}:{options.judge_model or options.model}',
            judge_backend='api',
            verbose=False,
        )
    finally:
        if task.grading_type != 'automated' and original_judge is not None:
            lib_grading.call_judge_api = original_judge
    notes = str(getattr(grade, 'notes', '') or '')
    grading_error = ''
    if task.grading_type in {'hybrid', 'llm_judge'} and any(
        marker in notes for marker in ('LLM judge failed', 'no parseable response')
    ):
        grading_error = notes[:500] or 'LLM judge failed'
    return grade, grading_error


def _build_row(  # noqa: PLR0913 - явные поля trial
    *,
    task: Any,
    grade: Any | None,
    status: str,
    latency_ms: float,
    error: str,
    usage: dict[str, int],
    tool_stats: dict[str, dict[str, int]],
    cost_usd: float | None,
    details: dict[str, Any],
) -> dict[str, Any]:
    score = 0.0 if grade is None else max(0.0, min(1.0, float(grade.score)))
    passed = status == 'passed' and score >= 1.0
    metadata = {
        'wrapper_version': _WRAPPER_VERSION,
        'grading_type': str(getattr(task, 'grading_type', '') or ''),
        'input_tokens': usage['input_tokens'],
        'output_tokens': usage['output_tokens'],
        'total_tokens': usage['total_tokens'],
        'request_count': usage['request_count'],
        'tool_calls': tool_stats,
        'tool_call_count': sum(item['calls'] for item in tool_stats.values()),
        'tool_error_count': sum(item['errors'] for item in tool_stats.values()),
        'breakdown': dict(getattr(grade, 'breakdown', {}) or {}) if grade is not None else {},
    }
    if details.get('workspace_mode'):
        metadata['workspace_mode'] = details['workspace_mode']
    if details.get('judge_model'):
        metadata['judge_model'] = details['judge_model']
    return {
        'task_id': task.task_id,
        'status': status,
        'passed': passed,
        'score': score,
        'category': str(task.category or ''),
        'latency_ms': latency_ms,
        'cost_usd': cost_usd,
        'error': error or None,
        'metadata': metadata,
    }


_CONTINUATION_PROMPT = 'Продолжи работу по результатам фоновых задач.'
_MAX_ASYNC_CONTINUATIONS = 5


async def _drain_async_tasks(
    handle: Any,
    *,
    task_id: str,
    thread_id: str,
    run_id: str,
    deadline: float,
    subagent_tasks: Any,
    messages: list[Any],
    seen: dict[str, int],
) -> None:
    """Дождаться локальных фоновых задач и повторить вызов родителя с результатами."""
    for _ in range(_MAX_ASYNC_CONTINUATIONS):
        if not subagent_tasks.has_active_tasks() and not subagent_tasks.has_pending_outcomes():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'таймаут задачи {task_id} (ожидание фоновых задач)')
        if subagent_tasks.has_active_tasks():
            await subagent_tasks.wait_for_tasks(timeout_sec=remaining)
        if not subagent_tasks.has_pending_outcomes():
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'таймаут задачи {task_id} (продолжение по фоновым задачам)')
        try:
            state = await asyncio.wait_for(
                handle.ainvoke(
                    _CONTINUATION_PROMPT,
                    thread_id=thread_id,
                    user_id='benchmark',
                    run_id=run_id,
                ),
                timeout=remaining,
            )
        except TimeoutError as exc:
            raise TimeoutError(f'таймаут задачи {task_id} (продолжение по фоновым задачам)') from exc
        current_messages = list(state.get('messages', [])) if isinstance(state, dict) else []
        previous_count = seen.get(thread_id, 0)
        messages.extend(current_messages[previous_count:])
        seen[thread_id] = len(current_messages)


async def _invoke_task_sessions(  # noqa: C901 - разбор multi-session frontmatter и агрегация сообщений
    handle: Any,
    task: Any,
    *,
    conversation_id: str,
    run_id: str,
    timeout_sec: float,
    subagent_tasks: Any | None = None,
) -> list[Any]:
    """Выполнить prompt или последовательность `frontmatter.sessions` с общим workspace."""
    frontmatter = getattr(task, 'frontmatter', {}) or {}
    raw_sessions = frontmatter.get('sessions') if isinstance(frontmatter, dict) else None
    sessions: list[tuple[str, str, bool]] = []
    if isinstance(raw_sessions, list) and raw_sessions:
        for index, item in enumerate(raw_sessions, 1):
            if not isinstance(item, dict):
                continue
            prompt = str(item.get('prompt') or '').strip()
            if not prompt:
                continue
            sessions.append((str(item.get('id') or f'session-{index}'), prompt, bool(item.get('new_session'))))
    if not sessions:
        sessions = [('main', str(task.prompt), False)]
    deadline = time.monotonic() + timeout_sec
    current_thread = conversation_id
    seen: dict[str, int] = {}
    messages: list[Any] = []
    for index, (session_id, prompt, new_session) in enumerate(sessions):
        if index == 0:
            current_thread = conversation_id if not new_session else f'{conversation_id}-{session_id}'
        elif new_session:
            current_thread = f'{conversation_id}-{session_id}'
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'таймаут задачи {task.task_id} (сессия {session_id}, {timeout_sec:.1f}s)')
        session_run_id = f'{run_id}-{session_id}' if len(sessions) > 1 else run_id
        try:
            state = await asyncio.wait_for(
                handle.ainvoke(
                    prompt,
                    thread_id=current_thread,
                    user_id='benchmark',
                    run_id=session_run_id,
                ),
                timeout=remaining,
            )
        except TimeoutError as exc:
            raise TimeoutError(f'таймаут задачи {task.task_id} (сессия {session_id}, {timeout_sec:.1f}s)') from exc
        current_messages = list(state.get('messages', [])) if isinstance(state, dict) else []
        previous_count = seen.get(current_thread, 0)
        messages.extend(current_messages[previous_count:])
        seen[current_thread] = len(current_messages)
        if subagent_tasks is not None:
            await _drain_async_tasks(
                handle,
                task_id=str(task.task_id),
                thread_id=current_thread,
                run_id=session_run_id,
                deadline=deadline,
                subagent_tasks=subagent_tasks,
                messages=messages,
                seen=seen,
            )
    return messages


def _build_async_worker_runner(
    *,
    workers: Sequence[Any],
    model: Any,
    conversation_id: str,
    run_id: str,
) -> Callable[[str, str], Any]:
    """Собрать исполнитель локального адаптера задач для benchmark-воркеров."""
    from src.agent_core.agents.factory import build_agent  # noqa: PLC0415 - тяжёлый импорт только в runner-е
    from src.agent_core.agents.text import extract_text  # noqa: PLC0415 - ленивый импорт

    specs_by_type = {str(getattr(worker, 'agent_type', getattr(worker, 'name', ''))): worker for worker in workers}
    handles: dict[str, Any] = {}

    async def _run(agent_name: str, instruction: str) -> str:
        spec = specs_by_type.get(agent_name)
        if spec is None:
            raise ValueError(f'неизвестный тип фонового воркера: {agent_name}')
        handle = handles.get(agent_name)
        if handle is None:
            handle = await build_agent(spec, model=model, tracing=False)
            handles[agent_name] = handle
        state = await handle.ainvoke(
            instruction,
            thread_id=f'{conversation_id}-{agent_name}',
            user_id='benchmark',
            run_id=f'{run_id}-{agent_name}',
        )
        return extract_text(state) if isinstance(state, dict) else ''

    return _run


async def _run_task(  # noqa: C901, PLR0912, PLR0913, PLR0915 - жизненный цикл одной задачи
    *,
    task: Any,
    payload_dir: Path,
    workspace_root: Path,
    options: WrapperOptions,
    lib_grading: Any,
    run_id: str,
    sandbox_runtime: Any | None,
    sandbox_config: Any | None,
    model_factory: Callable[[], Any] | None = None,
    web_tools: Sequence[Any] = (),
    async_workers: Sequence[Any] = (),
    subagent_tasks: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Выполнить одну PinchBench-задачу в local или sandbox workspace."""
    from deepagents.backends import FilesystemBackend  # noqa: PLC0415 - backend нужен только на задаче

    from src.agent_core.models import get_chat_model  # noqa: PLC0415 - модель строится из конфига стенда
    from src.agent_core.skills import build_agent_backend  # noqa: PLC0415 - backend нужен только на задаче
    from src.infrastructure.sandbox import SandboxWorkspaceBackend, WorkspaceKey, workspace_scope  # noqa: PLC0415 - sandbox нужен только в sandbox-режиме

    mode = options.workspace_mode
    if mode == 'auto':
        mode = 'sandbox' if sandbox_runtime is not None else 'local'
    if mode == 'sandbox' and (sandbox_runtime is None or sandbox_config is None):
        raise RuntimeError('sandbox-режим недоступен: не удалось собрать sandbox runtime')
    started = time.monotonic()
    workspace = workspace_root / task.task_id
    workspace_mode = mode
    details: dict[str, Any] = {
        'task_id': task.task_id,
        'category': task.category,
        'workspace': str(workspace),
        'workspace_mode': workspace_mode,
        'wrapper_version': _WRAPPER_VERSION,
        'tool_calls': {},
        'usage': {},
        'timeout_sec': _task_timeout(task, options),
    }
    if task.grading_type not in {'automated', 'hybrid', 'llm_judge'}:
        raise ValueError(f'неизвестный grading_type: {task.grading_type!r}')
    timeout_sec = float(details['timeout_sec'])
    _prepare_workspace(payload_dir, workspace, task)
    model = (model_factory or (lambda: get_chat_model(options.provider or None, model=options.model or None)))()
    conversation_id = f'{run_id}-{task.task_id}'
    warnings: list[str] = []
    if workspace_mode == 'sandbox':
        if sandbox_runtime is None or sandbox_config is None:
            raise RuntimeError('sandbox-режим недоступен: не удалось собрать sandbox runtime')
        provider = sandbox_runtime.provider
        workspace_dir = str(sandbox_config.workspace_dir)
        routing = SandboxWorkspaceBackend(provider, fallback_enabled=False)
        composite = build_agent_backend(
            workspace_backend=routing,
            artifacts_root=f'{workspace_dir}/.sisyphus',
        )
        from src.bootstrap.factories.sandbox_workers import (  # noqa: PLC0415 - factory нужен только в sandbox-режиме
            build_sandbox_worker_subagents,
        )
        from src.infrastructure.agent_runtime.local_subagent_tasks import (  # noqa: PLC0415 - только benchmark-контур
            LocalSubagentTaskAdapter,
        )

        if async_workers:
            workers = tuple(async_workers)
        else:
            worker_specs = build_sandbox_worker_subagents(
                backend=routing,
                workspace_dir=workspace_dir,
                timeout_sec=max(1, int(sandbox_config.command_timeout_sec)),
                include_integration=True,
                agent_backend=composite,
            )
            worker_updates: dict[str, Any] = {'backend': composite}
            if options.provider:
                worker_updates['provider'] = options.provider
            if options.model:
                worker_updates['model_params'] = {'model': options.model}
            workers = tuple(worker.model_copy(update=worker_updates) for worker in worker_specs)
        adapter = subagent_tasks or LocalSubagentTaskAdapter(
            runner=_build_async_worker_runner(
                workers=workers,
                model=model,
                conversation_id=conversation_id,
                run_id=f'{run_id}-{task.task_id}',
            )
        )
        details['judge_model'] = f'{options.judge_provider or options.provider}:{options.judge_model or options.model}'
        with workspace_scope(conversation_id, 'benchmark'):
            try:
                await asyncio.to_thread(_upload_workspace_to_sandbox, routing, workspace, workspace_dir)
                await asyncio.to_thread(
                    _upload_benchmark_cli_shims,
                    routing,
                    workspace_dir,
                    max(1, int(sandbox_config.command_timeout_sec)),
                )
                handle = await _build_task_handle(
                    model=model,
                    backend=composite,
                    workspace_mode='sandbox',
                    workspace_dir=workspace_dir,
                    options=options,
                    tools=web_tools,
                    async_workers=workers,
                    subagent_tasks=adapter,
                )
                messages = await _invoke_task_sessions(
                    handle,
                    task,
                    conversation_id=conversation_id,
                    run_id=f'{run_id}-{task.task_id}',
                    timeout_sec=timeout_sec,
                    subagent_tasks=adapter,
                )
                transcript, usage = _transcript_from_messages(messages)
                tool_stats = _collect_tool_stats(messages)
                warnings.extend(
                    await asyncio.to_thread(
                        _sync_workspace_from_sandbox,
                        routing,
                        workspace,
                        workspace_dir,
                        int(sandbox_config.command_timeout_sec),
                    )
                )
            finally:
                if subagent_tasks is None:
                    await adapter.shutdown()
                try:
                    await asyncio.to_thread(provider.remove, WorkspaceKey(conversation_id, 'benchmark'))
                except Exception as exc:  # noqa: BLE001 - очистка best-effort, задача уже завершена
                    warnings.append(f'cleanup sandbox: {type(exc).__name__}')
    else:
        workspace_dir = '/'
        fs_backend = FilesystemBackend(root_dir=workspace, virtual_mode=True)
        composite = build_agent_backend(workspace_backend=fs_backend)
        handle = await _build_task_handle(
            model=model,
            backend=composite,
            workspace_mode='local',
            workspace_dir=workspace_dir,
            options=options,
            tools=web_tools,
            async_workers=async_workers,
            subagent_tasks=subagent_tasks,
        )
        messages = await _invoke_task_sessions(
            handle,
            task,
            conversation_id=conversation_id,
            run_id=f'{run_id}-{task.task_id}',
            timeout_sec=timeout_sec,
            subagent_tasks=subagent_tasks,
        )
        transcript, usage = _transcript_from_messages(messages)
        tool_stats = _collect_tool_stats(messages)
    latency_ms = round((time.monotonic() - started) * 1000, 1)
    grade, grading_error = _grade_task(
        task=task,
        payload_dir=payload_dir,
        workspace=workspace,
        transcript=transcript,
        lib_grading=lib_grading,
        options=options,
    )
    score = max(0.0, min(1.0, float(grade.score)))
    if grading_error:
        status, error = 'error', grading_error
    elif score >= 1.0:
        status, error = 'passed', ''
    else:
        status, error = 'failed', ''
    price_in, price_out = _resolve_prices(options, options.provider, options.model)
    cost_usd = _compute_cost(
        input_tokens=usage['input_tokens'],
        output_tokens=usage['output_tokens'],
        price_input_per_1m=price_in,
        price_output_per_1m=price_out,
    )
    details.update(
        {
            'score': score,
            'breakdown': dict(getattr(grade, 'breakdown', {}) or {}),
            'notes': str(getattr(grade, 'notes', '') or ''),
            'grading_type': task.grading_type,
            'transcript': transcript,
            'usage': usage,
            'tool_calls': tool_stats,
            'latency_ms': latency_ms,
            'cost_usd': cost_usd,
            'warnings': warnings,
        }
    )
    row = _build_row(
        task=task,
        grade=grade,
        status=status,
        latency_ms=latency_ms,
        error=error,
        usage=usage,
        tool_stats=tool_stats,
        cost_usd=cost_usd,
        details=details,
    )
    return row, details


def _error_row(
    task: Any, *, latency_ms: float, error: str, workspace_mode: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    details = {
        'task_id': task.task_id,
        'category': task.category,
        'workspace_mode': workspace_mode,
        'wrapper_version': _WRAPPER_VERSION,
        'error': error[:1000],
    }
    row = _build_row(
        task=task,
        grade=None,
        status='error',
        latency_ms=latency_ms,
        error=error[:500],
        usage={'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0, 'request_count': 0},
        tool_stats={},
        cost_usd=None,
        details=details,
    )
    return row, details


def _optional_int_env(name: str) -> int | None:
    raw = os.environ.get(name, '').strip()
    return int(raw) if raw else None


def _optional_float_env(name: str) -> float | None:
    raw = os.environ.get(name, '').strip()
    return float(raw) if raw else None


def _parse_options(argv: list[str] | None) -> tuple[WrapperOptions, int | None]:
    parser = argparse.ArgumentParser(description='PinchBench Sisyphus wrapper v2')
    parser.add_argument(
        '--workspace-mode', choices=('auto', 'local', 'sandbox'), default=os.environ.get('BENCH_WORKSPACE_MODE', 'auto')
    )
    parser.add_argument('--provider', default=os.environ.get('BENCH_PROVIDER', ''))
    parser.add_argument('--model', default=os.environ.get('BENCH_MODEL', ''))
    parser.add_argument('--judge-provider', default=os.environ.get('BENCH_JUDGE_PROVIDER', ''))
    parser.add_argument('--judge-model', default=os.environ.get('BENCH_JUDGE_MODEL', ''))
    parser.add_argument(
        '--timeout-multiplier', type=float, default=float(os.environ.get('BENCH_TASK_TIMEOUT_MULTIPLIER', '1'))
    )
    parser.add_argument('--task-timeout-sec', type=float, default=_optional_float_env('BENCH_TASK_TIMEOUT_SEC'))
    parser.add_argument('--model-call-limit', type=int, default=_optional_int_env('BENCH_MODEL_CALL_LIMIT'))
    parser.add_argument('--tool-call-limit', type=int, default=_optional_int_env('BENCH_TOOL_CALL_LIMIT'))
    parser.add_argument('--max-total-tokens', type=int, default=_optional_int_env('BENCH_MAX_TOTAL_TOKENS'))
    parser.add_argument('--max-wall-clock-sec', type=float, default=_optional_float_env('BENCH_MAX_WALL_CLOCK_SEC'))
    parser.add_argument('--price-input-per-1m', type=float, default=_optional_float_env('BENCH_PRICE_INPUT_PER_1M'))
    parser.add_argument('--price-output-per-1m', type=float, default=_optional_float_env('BENCH_PRICE_OUTPUT_PER_1M'))
    args = parser.parse_args(argv)
    raw_limit = os.environ.get('BENCH_LIMIT', '').strip()
    limit = int(raw_limit) if raw_limit else None
    options = WrapperOptions(
        workspace_mode=args.workspace_mode,
        provider=args.provider.strip(),
        model=args.model.strip(),
        judge_provider=args.judge_provider.strip(),
        judge_model=args.judge_model.strip(),
        timeout_multiplier=args.timeout_multiplier,
        task_timeout_sec=args.task_timeout_sec,
        model_call_limit=args.model_call_limit,
        tool_call_limit=args.tool_call_limit,
        max_total_tokens=args.max_total_tokens,
        max_wall_clock_sec=args.max_wall_clock_sec,
        price_input_per_1m=args.price_input_per_1m,
        price_output_per_1m=args.price_output_per_1m,
    )
    return options, limit


def _resolve_workspace_mode(options: WrapperOptions) -> tuple[str, Any | None, Any | None, str]:
    if options.workspace_mode == 'local':
        return 'local', None, None, ''
    if options.workspace_mode == 'auto':
        from src.infrastructure.sandbox import SandboxConfig  # noqa: PLC0415 - конфиг нужен только для auto

        if not SandboxConfig.load().enabled:
            return 'local', None, None, ''
    from src.infrastructure.sandbox import SandboxConfig, build_sandbox_workspace  # noqa: PLC0415 - sandbox нужен только в sandbox-режиме

    try:
        config = SandboxConfig.load().model_copy(update={'enabled': True})
        config.check_invariants()
        runtime = build_sandbox_workspace(config)
    except Exception as exc:  # noqa: BLE001 - ошибка конфигурации превращается в error-trials
        return 'sandbox', None, None, f'{type(exc).__name__}: {str(exc)[:400]}'
    if runtime.backend is None or runtime.provider is None:
        reason = runtime.reason or 'sandbox backend не создан'
        return 'sandbox', None, None, f'sandbox недоступен: {reason}; выполните make sandbox-up'
    return 'sandbox', runtime, config, ''


async def _run_selected(  # noqa: PLR0913 - параметры прогона и зависимостей
    *,
    selected: list[Any],
    payload_dir: Path,
    workspace_root: Path,
    details_dir: Path,
    output_path: Path,
    options: WrapperOptions,
    lib_grading: Any,
    run_id: str,
    model_factory: Callable[[], Any] | None = None,
) -> int:
    resolved_mode, sandbox_runtime, sandbox_config, setup_error = _resolve_workspace_mode(options)
    effective_options = replace(options, workspace_mode=resolved_mode)
    web_tools = _build_bench_web_tools() if not setup_error else ()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    details_dir.mkdir(parents=True, exist_ok=True)  # noqa: ASYNC240 - локальные артефакты прогона
    with _shell_execute_scope(resolved_mode == 'sandbox'), output_path.open('w', encoding='utf-8') as sink:
        for task in selected:
            started = time.monotonic()
            if setup_error:
                latency_ms = round((time.monotonic() - started) * 1000, 1)
                row, details = _error_row(task, latency_ms=latency_ms, error=setup_error, workspace_mode=resolved_mode)
            else:
                try:
                    row, details = await _run_task(
                        task=task,
                        payload_dir=payload_dir,
                        workspace_root=workspace_root,
                        options=effective_options,
                        lib_grading=lib_grading,
                        run_id=run_id,
                        sandbox_runtime=sandbox_runtime,
                        sandbox_config=sandbox_config,
                        model_factory=model_factory,
                        web_tools=web_tools,
                    )
                except Exception as exc:  # noqa: BLE001 - ошибка одной задачи фиксируется отдельным trial-ом
                    latency_ms = round((time.monotonic() - started) * 1000, 1)
                    error = f'{type(exc).__name__}: {str(exc)[:500]}'
                    row, details = _error_row(
                        task,
                        latency_ms=latency_ms,
                        error=error,
                        workspace_mode=resolved_mode,
                    )
            (details_dir / f'{task.task_id}.json').write_text(
                json.dumps(details, ensure_ascii=False, indent=2, default=str),
                encoding='utf-8',
            )
            sink.write(json.dumps(row, ensure_ascii=False) + '\n')
            sink.flush()
            print(
                f'[pinchbench-wrapper-v2] {task.task_id}: status={row["status"]} score={row["score"]} '
                f'latency_ms={row["latency_ms"]}',
                flush=True,
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    """Выполнить выбранные задачи PinchBench wrapper-ом v2 и записать trials JSONL."""
    # Native adapter запускает wrapper из workspace задачи; конфиги стенда лежат в корне репозитория.
    os.environ.setdefault('APP_CONFIG_DIR', str(_REPO_ROOT))
    payload_dir = Path(os.environ.get('BENCH_DATASET_DIR') or '').resolve()
    output_path = Path(os.environ.get('BENCH_OUTPUT_JSONL') or '').resolve()
    run_dir = Path(os.environ.get('BENCH_RUN_DIR') or output_path.parent).resolve()
    if not str(payload_dir) or not payload_dir.is_dir():
        print('[pinchbench-wrapper] BENCH_DATASET_DIR не задан или не найден', file=sys.stderr)
        return 2
    if not str(output_path):
        print('[pinchbench-wrapper] BENCH_OUTPUT_JSONL не задан', file=sys.stderr)
        return 2
    try:
        options, limit = _parse_options(argv)
    except (ValueError, SystemExit) as exc:
        if isinstance(exc, SystemExit):
            return int(exc.code or 0) if int(exc.code or 0) == 0 else 2
        print(f'[pinchbench-wrapper] некорректные параметры: {exc}', file=sys.stderr)
        return 2
    task_ids = _split_task_ids(os.environ.get('BENCH_TASK_IDS', ''))
    lib_tasks, lib_grading = _load_pinchbench(payload_dir)
    loader = lib_tasks.TaskLoader(payload_dir / 'tasks')
    tasks = loader.load_all_tasks()
    try:
        selected = _select_tasks(tasks, list(loader.core_tasks), task_ids=task_ids, limit=limit)
    except ValueError as exc:
        print(f'[pinchbench-wrapper] {exc}', file=sys.stderr)
        return 2
    run_id = (
        os.environ.get('BENCH_RUN_DIR', '').strip().rstrip('/\\').replace('\\', '/').rsplit('/', 1)[-1]
        or 'pinchbench-run'
    )
    return asyncio.run(
        _run_selected(
            selected=selected,
            payload_dir=payload_dir,
            workspace_root=run_dir / 'workspaces',
            details_dir=run_dir / 'task-details',
            output_path=output_path,
            options=options,
            lib_grading=lib_grading,
            run_id=run_id,
        )
    )


if __name__ == '__main__':
    raise SystemExit(main())
