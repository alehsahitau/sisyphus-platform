"""Нативные runner-адаптеры GAIA2/PinchBench/tau2 поверх официальных CLI.

Адаптер не переписывает симуляторы бенчмарков: он собирает команду официального
раннера, прокидывает контекст через `BENCH_*` и переменные-плейсхолдеры, а
результат ждёт в каноническом JSONL (`BENCH_OUTPUT_JSONL`). Если официальный
рантайм не установлен, `run_native_benchmark` создаёт честный error-run с
причиной и подсказкой, не подменяя прогон synthetic-данными.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from devtools.bench.runs import BenchRunError, RunRecord, normalize_trials, write_run_manifest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from devtools.bench.paths import BenchPaths

__all__ = [
    'AdapterUnavailableError',
    'NativeRunOptions',
    'benchmark_id_from_dataset_name',
    'get_adapter',
    'run_native_benchmark',
]


class AdapterUnavailableError(RuntimeError):
    """Официальный рантайм бенчмарка не установлен/не настроен."""


@dataclass(frozen=True, slots=True)
class NativeRunOptions:
    """Параметры запуска native-адаптера."""

    benchmark_id: str
    dataset_name: str = ''
    dataset_id: str = ''
    model: str = ''
    provider: str = ''
    agent: str = 'sisyphus'
    harness: str = 'deepagents'
    command_override: str = ''
    task_ids: tuple[str, ...] = ()
    limit: int | None = None
    timeout_sec: int = 3600
    owner_label: str = ''


@dataclass(frozen=True, slots=True)
class NativeAdapter:
    """Описание официального CLI и его плейсхолдеров."""

    benchmark_id: str
    title: str
    default_tokens: tuple[str, ...]
    install_hint: str
    required_file_template: str | None = None
    placeholders: tuple[str, ...] = field(default_factory=tuple)


_QUOTE_PAIR_LEN = 2

_ADAPTERS: dict[str, NativeAdapter] = {
    'gaia2': NativeAdapter(
        benchmark_id='gaia2',
        title='GAIA2 CLI',
        default_tokens=(
            'gaia2-runner',
            'run-dataset',
            '--dataset',
            '{dataset_dir}',
            '--image',
            'localhost/gaia2-oc:latest',
            '--provider',
            '{provider}',
            '--model',
            '{model}',
            '--output',
            '{output}',
        ),
        install_hint=(
            'Нужен официальный gaia2-runner (facebookresearch/meta-agents-research-environments) '
            'и Docker-образ localhost/gaia2-oc; можно передать --command со своим wrapper-ом, '
            'который пишет канонический JSONL в {output}.'
        ),
        placeholders=('dataset_dir', 'provider', 'model', 'output'),
    ),
    'pinchbench': NativeAdapter(
        benchmark_id='pinchbench',
        title='PinchBench',
        default_tokens=('bash', '{dataset_dir}/scripts/run.sh', '--model', '{model}'),
        install_hint=(
            'Нужны OpenClaw и scripts/run.sh из pinchbench/skill; можно передать --command '
            'со своим wrapper-ом, который пишет канонический JSONL в {output}.'
        ),
        required_file_template='{dataset_dir}/scripts/run.sh',
        placeholders=('dataset_dir', 'model', 'output'),
    ),
    'tau2': NativeAdapter(
        benchmark_id='tau2',
        title='tau2-bench',
        default_tokens=(
            'tau2',
            'run',
            '--benchmark',
            'text',
            '--agent-llm',
            '{model}',
            '--save-to',
            '{run_id}',
        ),
        install_hint=(
            'Нужен официальный CLI tau2 (sierra-research/tau2-bench, отдельное окружение Python <3.14, требование tau2); '
            'можно передать --command со своим wrapper-ом, который пишет канонический JSONL в {output}.'
        ),
        placeholders=('model', 'run_id', 'output'),
    ),
}


def get_adapter(benchmark_id: str) -> NativeAdapter:
    """Вернуть адаптер по id набора."""
    adapter = _ADAPTERS.get(benchmark_id)
    if adapter is None:
        raise AdapterUnavailableError(f'{benchmark_id}: native-адаптер не реализован')
    return adapter


def benchmark_id_from_dataset_name(dataset_name: str) -> str:
    """Извлечь id бенчмарка из стабильного имени Phoenix dataset `bench/<id>`."""
    prefix = 'bench/'
    if dataset_name.startswith(prefix):
        candidate = dataset_name[len(prefix) :].strip()
        if candidate:
            return candidate
    raise AdapterUnavailableError(f'не удалось определить benchmark из dataset {dataset_name!r}')


def _iso_now(now: datetime | None) -> str:
    return (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _slug(value: str) -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9._-]+', '-', value.strip().lower()).strip('-')
    return cleaned[:48] or 'run'


def _run_id(now: datetime | None, benchmark_id: str, options: NativeRunOptions) -> str:
    moment = (now or datetime.now(tz=UTC)).astimezone(UTC)
    raw = json.dumps(
        {
            'benchmark': benchmark_id,
            'dataset': options.dataset_name,
            'model': options.model,
            'command': options.command_override,
            'task_ids': list(options.task_ids),
            'limit': options.limit,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    suffix = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:8]
    return f'{moment.strftime("%Y%m%dT%H%M%SZ")}-{_slug(benchmark_id)}-{suffix}'


def _split_command(command: str) -> tuple[str, ...]:
    if command.strip().startswith('['):
        try:
            loaded = json.loads(command)
        except ValueError as exc:
            raise AdapterUnavailableError('команда в JSON-виде некорректна') from exc
        if isinstance(loaded, list) and all(isinstance(item, str) for item in loaded) and loaded:
            return tuple(str(item) for item in loaded)
        raise AdapterUnavailableError('JSON-команда должна быть непустым списком строк')
    raw = shlex.split(command, posix=os.name != 'nt')
    tokens = tuple(
        token[1:-1] if len(token) >= _QUOTE_PAIR_LEN and token[0] == token[-1] and token[0] in {'"', "'"} else token
        for token in raw
    )
    if not tokens:
        raise AdapterUnavailableError('пустая команда runner-а')
    return tokens


def _substitute(
    tokens: Sequence[str],
    values: dict[str, str],
) -> tuple[str, ...]:
    def replace(token: str) -> str:
        result = token
        for key, value in values.items():
            result = result.replace('{' + key + '}', value)
        return result

    return tuple(replace(token) for token in tokens)


def _check_runtime(
    adapter: NativeAdapter,
    tokens: Sequence[str],
    values: dict[str, str],
    *,
    check_required_file: bool = True,
) -> None:
    """Проверить наличие первого исполняемого файла и файла-скрипта."""
    executable = tokens[0]
    executable_path = Path(executable)
    if executable_path.is_absolute() or os.sep in executable or (os.altsep and os.altsep in executable):
        if not Path(executable).exists():
            raise AdapterUnavailableError(
                f'{adapter.benchmark_id}: не найден executable {executable!r}. {adapter.install_hint}'
            )
    elif shutil.which(executable) is None:
        raise AdapterUnavailableError(
            f'{adapter.benchmark_id}: команда {executable!r} не найдена в PATH. {adapter.install_hint}'
        )
    if check_required_file and adapter.required_file_template:
        required = _substitute((adapter.required_file_template,), values)[0]
        if required and not Path(required).is_file():
            raise AdapterUnavailableError(f'{adapter.benchmark_id}: не найден {required!r}. {adapter.install_hint}')


def _write_error_run(
    paths: BenchPaths,
    *,
    run_id: str,
    benchmark_id: str,
    options: NativeRunOptions,
    error: str,
    now: datetime | None,
    manifest_extra: dict[str, Any] | None = None,
) -> RunRecord:
    manifest_extra = manifest_extra or {}
    source_manifest = {}
    path = paths.dataset_manifest(benchmark_id)
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
        source_manifest = loaded if isinstance(loaded, dict) else {}
    except OSError, ValueError:
        source_manifest = {}
    manifest: dict[str, Any] = {
        'schema_version': 1,
        'run_id': run_id,
        'name': options.dataset_name or benchmark_id,
        'benchmark_id': benchmark_id,
        'benchmark_version': str(source_manifest.get('version') or ''),
        'agent': options.agent,
        'model': options.model,
        'harness': options.harness,
        'status': 'error',
        'created_at': _iso_now(now),
        'source_file': 'native',
        'notes': '',
        'trial_count': 0,
        'adapter': 'native',
        'error': error[:1000],
        'dataset_id': options.dataset_id,
        'dataset_name': options.dataset_name,
        **manifest_extra,
    }
    write_run_manifest(paths, manifest, ())
    return RunRecord(manifest, ())


def run_native_benchmark(  # noqa: C901, PLR0911, PLR0915 - линейный сценарий запуска с error-run ответвлениями
    paths: BenchPaths,
    options: NativeRunOptions,
    *,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
    now: datetime | None = None,
) -> RunRecord:
    """Запустить native-адаптер, собрать канонический run или честный error-run."""
    paths.ensure()
    try:
        adapter = get_adapter(options.benchmark_id)
    except AdapterUnavailableError as exc:
        return _write_error_run(
            paths,
            run_id=_run_id(now, options.benchmark_id, options),
            benchmark_id=options.benchmark_id,
            options=options,
            error=str(exc),
            now=now,
        )
    source_manifest_path = paths.dataset_manifest(options.benchmark_id)
    try:
        source_manifest = json.loads(source_manifest_path.read_text(encoding='utf-8'))
    except OSError, ValueError:
        source_manifest = {}
    if not isinstance(source_manifest, dict) or source_manifest.get('status') != 'available':
        return _write_error_run(
            paths,
            run_id=_run_id(now, options.benchmark_id, options),
            benchmark_id=options.benchmark_id,
            options=options,
            error=f'{options.benchmark_id}: набор не скачан или unavailable ({source_manifest.get("reason") or "no manifest"})',
            now=now,
        )
    run_id = _run_id(now, options.benchmark_id, options)
    run_dir = paths.run_dir(run_id)
    workspace = run_dir / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    output_path = run_dir / 'native-trial-results.jsonl'
    log_path = run_dir / 'native.log'
    dataset_dir = paths.dataset_payload(options.benchmark_id)
    effective_model = options.model or os.getenv('BENCH_MODEL', '')
    values = {
        'output': str(output_path),
        'home': str(paths.home),
        'run_dir': str(run_dir),
        'dataset_dir': str(dataset_dir),
        'dataset_name': options.dataset_name,
        'dataset_id': options.dataset_id,
        'benchmark': options.benchmark_id,
        'run_id': run_id,
        'model': effective_model,
        'provider': options.provider,
        'agent': options.agent,
        'harness': options.harness,
        'task_ids': ','.join(options.task_ids),
        'limit': str(options.limit) if options.limit is not None else '',
    }
    try:
        using_override = bool(options.command_override.strip())
        tokens = _split_command(options.command_override) if using_override else adapter.default_tokens
        tokens = _substitute(tokens, values)
        _check_runtime(adapter, tokens, values, check_required_file=not using_override)
    except AdapterUnavailableError as exc:
        return _write_error_run(
            paths,
            run_id=run_id,
            benchmark_id=options.benchmark_id,
            options=options,
            error=str(exc),
            now=now,
        )
    env = os.environ.copy()
    env.update(
        {
            'BENCH_HOME': str(paths.home),
            'BENCH_RUN_DIR': str(run_dir),
            'BENCH_OUTPUT_JSONL': str(output_path),
            'BENCH_BENCHMARK_ID': options.benchmark_id,
            'BENCH_DATASET_DIR': str(dataset_dir),
            'BENCH_DATASET_NAME': options.dataset_name,
            'BENCH_DATASET_ID': options.dataset_id,
            'BENCH_MODEL': effective_model,
            'BENCH_PROVIDER': options.provider,
            'BENCH_AGENT': options.agent,
            'BENCH_HARNESS': options.harness,
            'BENCH_TASK_IDS': ','.join(options.task_ids),
            'BENCH_LIMIT': values['limit'],
        }
    )
    executor = runner or subprocess.run
    started = time.monotonic()
    error = ''
    exit_code: int | None = None
    stdout = b''
    stderr = b''
    try:
        completed = executor(
            list(tokens),
            cwd=str(workspace),
            env=env,
            capture_output=True,
            timeout=options.timeout_sec,
            check=False,
        )
        exit_code = int(completed.returncode)
        stdout = (
            completed.stdout if isinstance(completed.stdout, bytes) else str(completed.stdout or '').encode('utf-8')
        )
        stderr = (
            completed.stderr if isinstance(completed.stderr, bytes) else str(completed.stderr or '').encode('utf-8')
        )
        if exit_code != 0:
            error = f'runner завершился с кодом {exit_code}'
    except subprocess.TimeoutExpired:
        error = f'timeout {options.timeout_sec}s'
    except OSError as exc:
        error = f'не удалось запустить runner: {type(exc).__name__}: {exc}'
    duration_ms = round((time.monotonic() - started) * 1000, 1)
    log_path.write_bytes(b'$ ' + ' '.join(tokens).encode('utf-8', errors='replace') + b'\n' + stdout + b'\n' + stderr)
    if error:
        return _write_error_run(
            paths,
            run_id=run_id,
            benchmark_id=options.benchmark_id,
            options=options,
            error=error,
            now=now,
            manifest_extra={'exit_code': exit_code, 'duration_ms': duration_ms, 'adapter': adapter.title},
        )
    if not output_path.is_file():
        return _write_error_run(
            paths,
            run_id=run_id,
            benchmark_id=options.benchmark_id,
            options=options,
            error=(
                f'канонический результат не найден: {output_path.name}; wrapper должен записать JSONL '
                'с task_id/status/score в {output}'
            ),
            now=now,
            manifest_extra={'exit_code': exit_code, 'duration_ms': duration_ms, 'adapter': adapter.title},
        )
    try:
        raw_rows = [json.loads(line) for line in output_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        trials = normalize_trials(raw_rows)
    except (ValueError, BenchRunError) as exc:
        return _write_error_run(
            paths,
            run_id=run_id,
            benchmark_id=options.benchmark_id,
            options=options,
            error=f'некорректный канонический результат: {exc}',
            now=now,
            manifest_extra={'exit_code': exit_code, 'duration_ms': duration_ms, 'adapter': adapter.title},
        )
    if not trials:
        return _write_error_run(
            paths,
            run_id=run_id,
            benchmark_id=options.benchmark_id,
            options=options,
            error='runner вернул пустой список trials',
            now=now,
            manifest_extra={'exit_code': exit_code, 'duration_ms': duration_ms, 'adapter': adapter.title},
        )
    manifest: dict[str, Any] = {
        'schema_version': 1,
        'run_id': run_id,
        'name': options.dataset_name or f'{options.benchmark_id} native run',
        'benchmark_id': options.benchmark_id,
        'benchmark_version': str(source_manifest.get('version') or ''),
        'agent': options.agent,
        'model': effective_model,
        'harness': options.harness,
        'status': 'recorded',
        'created_at': _iso_now(now),
        'source_file': 'native',
        'notes': '',
        'trial_count': len(trials),
        'adapter': adapter.title,
        'exit_code': exit_code,
        'duration_ms': duration_ms,
        'dataset_id': options.dataset_id,
        'dataset_name': options.dataset_name,
        'command_kind': 'override' if options.command_override.strip() else 'default',
    }
    write_run_manifest(paths, manifest, trials)
    return RunRecord(manifest, tuple(trials))
