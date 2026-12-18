"""Канонические прогоны, импорт результатов и статистика."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from devtools.bench.paths import BenchPaths, atomic_write_json, write_jsonl

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

__all__ = [
    'BenchRunError',
    'RunRecord',
    'import_run',
    'load_runs',
    'load_selected_runs',
    'normalize_trials',
    'overall_summary',
    'read_trials',
    'summarize_run',
    'write_run_manifest',
]

_SCHEMA_VERSION = 1
_STATUSES = frozenset({'passed', 'failed', 'error', 'skipped'})


class BenchRunError(ValueError):
    """Ошибка формата импортируемого прогона."""


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Манифест и trials одного прогона."""

    manifest: dict[str, Any]
    trials: tuple[dict[str, Any], ...]

    @property
    def run_id(self) -> str:
        """Идентификатор прогона из манифеста."""
        return str(self.manifest['run_id'])


def _iso_now(now: datetime | None) -> str:
    return (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _parse_number(value: Any, *, field: str, index: int) -> float | None:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise BenchRunError(f'trial {index}: {field} должен быть числом, не bool')
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise BenchRunError(f'trial {index}: {field} должен быть числом') from exc
    if math.isnan(number) or math.isinf(number):
        raise BenchRunError(f'trial {index}: {field} не может быть NaN/Inf')
    return number


def _normalize_trial(raw: Any, index: int) -> dict[str, Any]:  # noqa: C901 - разбор нестрогой формы trial
    if not isinstance(raw, dict):
        raise BenchRunError(f'trial {index}: ожидался объект')
    task_id = str(raw.get('task_id') or raw.get('id') or raw.get('instance_id') or raw.get('example_id') or '').strip()
    if not task_id:
        raise BenchRunError(f'trial {index}: отсутствует task_id')
    score = _parse_number(raw.get('score'), field='score', index=index)
    passed_raw = raw.get('passed')
    status_raw = str(raw.get('status') or '').strip().lower()
    if isinstance(passed_raw, bool):
        passed: bool | None = passed_raw
    elif passed_raw is None:
        passed = None
    else:
        raise BenchRunError(f'trial {index}: passed должен быть bool')
    if status_raw:
        status = status_raw
        if status not in _STATUSES:
            raise BenchRunError(f'trial {index}: неизвестный статус {status!r}')
    elif passed is not None:
        status = 'passed' if passed else 'failed'
    elif score is not None:
        passed = score >= 1.0
        status = 'passed' if passed else 'failed'
    else:
        raise BenchRunError(f'trial {index}: нужен status, passed или score')
    if status == 'passed':
        passed = True if passed is None else passed
    elif status in {'failed', 'error', 'skipped'} and passed is None:
        passed = False if status == 'failed' else None
    return {
        'task_id': task_id,
        'status': status,
        'passed': passed,
        'score': score,
        'category': str(raw.get('category') or raw.get('group') or '').strip(),
        'latency_ms': _parse_number(raw.get('latency_ms', raw.get('duration_ms')), field='latency_ms', index=index),
        'cost_usd': _parse_number(raw.get('cost_usd', raw.get('cost')), field='cost_usd', index=index),
        'error': str(raw.get('error') or '').strip() or None,
        'trace_id': str(raw.get('trace_id') or '').strip() or None,
        'metadata': dict(raw['metadata']) if isinstance(raw.get('metadata'), dict) else {},
    }


def normalize_trials(raw_trials: Sequence[Any]) -> list[dict[str, Any]]:
    """Нормализовать список trial-объектов в канонический формат."""
    return [_normalize_trial(raw, index) for index, raw in enumerate(raw_trials)]


def write_run_manifest(paths: BenchPaths, manifest: dict[str, Any], trials: Sequence[dict[str, Any]]) -> None:
    """Записать manifest.json и trials.jsonl прогона в `.bench/runs/<run_id>/`."""
    run_id = str(manifest.get('run_id') or '').strip()
    if not run_id:
        raise BenchRunError('run_id обязателен для manifest')
    run_dir = paths.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(run_dir / 'trials.jsonl', trials)
    atomic_write_json(run_dir / 'manifest.json', manifest)


def _read_input_trials(path: Path) -> tuple[list[Any], dict[str, Any]]:
    if not path.is_file():
        raise BenchRunError(f'файл не найден: {path}')
    text = path.read_text(encoding='utf-8')
    if path.suffix.lower() == '.jsonl':
        rows: list[Any] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rows.append(json.loads(stripped))
            except ValueError as exc:
                raise BenchRunError(f'строка {line_no}: некорректный JSON') from exc
        return rows, {}
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise BenchRunError('файл не является корректным JSON') from exc
    if isinstance(payload, list):
        return payload, {}
    if isinstance(payload, dict):
        trials = payload.get('trials')
        if not isinstance(trials, list):
            raise BenchRunError('в JSON-объекте нет списка trials')
        meta = {
            key: payload[key]
            for key in ('benchmark_id', 'benchmark', 'agent', 'model', 'harness', 'notes', 'status')
            if key in payload
        }
        meta['name'] = payload.get('name') or payload.get('run_name')
        return trials, meta
    raise BenchRunError('ожидался JSON-объект, список trials или JSONL')


def _slug(value: str) -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9._-]+', '-', value.strip().lower()).strip('-')
    return cleaned[:48] or 'run'


def _run_id(now: datetime | None, name: str, benchmark_id: str, trials: Sequence[dict[str, Any]]) -> str:
    moment = (now or datetime.now(tz=UTC)).astimezone(UTC)
    digest = hashlib.sha256(
        json.dumps(
            {'benchmark': benchmark_id, 'name': name, 'trials': trials}, ensure_ascii=False, sort_keys=True
        ).encode('utf-8')
    ).hexdigest()[:8]
    return f'{moment.strftime("%Y%m%dT%H%M%SZ")}-{_slug(name or benchmark_id)}-{digest}'


def import_run(  # noqa: PLR0913 - CLI-совместимый импорт с явными метаданными
    paths: BenchPaths,
    input_path: Path,
    *,
    benchmark_id: str | None = None,
    name: str | None = None,
    agent: str = '',
    model: str = '',
    harness: str = '',
    version: str = '',
    notes: str = '',
    now: datetime | None = None,
) -> RunRecord:
    """Импортировать JSON/JSONL результатов в `.bench/runs/<run_id>/`."""
    raw_trials, meta = _read_input_trials(input_path)
    if not raw_trials:
        raise BenchRunError('входной файл не содержит trials')
    resolved_benchmark = (benchmark_id or meta.get('benchmark_id') or meta.get('benchmark') or '').strip() or 'custom'
    resolved_name = (name or meta.get('name') or resolved_benchmark).strip()
    trials = normalize_trials(raw_trials)
    run_id = _run_id(now, resolved_name, resolved_benchmark, trials)
    manifest: dict[str, Any] = {
        'schema_version': _SCHEMA_VERSION,
        'run_id': run_id,
        'name': resolved_name,
        'benchmark_id': resolved_benchmark,
        'benchmark_version': (version or '').strip(),
        'agent': (agent or str(meta.get('agent') or '')).strip(),
        'model': (model or str(meta.get('model') or '')).strip(),
        'harness': (harness or str(meta.get('harness') or '')).strip(),
        'status': str(meta.get('status') or 'recorded'),
        'created_at': _iso_now(now),
        'source_file': input_path.name,
        'notes': notes or str(meta.get('notes') or ''),
        'trial_count': len(trials),
    }
    write_run_manifest(paths, manifest, trials)
    return RunRecord(manifest, tuple(trials))


def _read_manifest(run_dir: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads((run_dir / 'manifest.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict) or not loaded.get('run_id'):
        return None
    return loaded


def read_trials(run_dir: Path) -> tuple[dict[str, Any], ...]:
    """Прочитать trials.jsonl; битые строки пропускаются."""
    path = run_dir / 'trials.jsonl'
    if not path.is_file():
        return ()
    trials: list[dict[str, Any]] = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            trials.append(item)
    return tuple(trials)


def load_runs(paths: BenchPaths) -> list[RunRecord]:
    """Загрузить все прогоны из `.bench/runs` в порядке created_at."""
    if not paths.runs.is_dir():
        return []
    records: list[RunRecord] = []
    for run_dir in paths.runs.iterdir():
        if not run_dir.is_dir():
            continue
        manifest = _read_manifest(run_dir)
        if manifest is None:
            continue
        records.append(RunRecord(manifest, read_trials(run_dir)))
    records.sort(key=lambda item: (str(item.manifest.get('created_at') or ''), item.run_id))
    return records


def load_selected_runs(paths: BenchPaths, run_ids: Sequence[str] | None = None) -> list[RunRecord]:
    """Загрузить все прогоны либо только перечисленные run_id."""
    runs = load_runs(paths)
    if not run_ids:
        return runs
    wanted = set(run_ids)
    return [item for item in runs if item.run_id in wanted]


def _wilson(passed: int, total: int) -> list[float] | None:
    if total <= 0:
        return None
    z = 1.96
    p = passed / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return [round(max(0.0, centre - margin), 4), round(min(1.0, centre + margin), 4)]


def _percentile(values: Iterable[float], percentile: float) -> float | None:
    """Линейная интерполяция процентиля; пустой ряд — None."""
    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * percentile
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return round(ordered[lower], 2)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower), 2)


def _metrics(trials: Sequence[dict[str, Any]]) -> dict[str, Any]:
    passed = sum(1 for item in trials if item.get('status') == 'passed')
    failed = sum(1 for item in trials if item.get('status') == 'failed')
    errors = sum(1 for item in trials if item.get('status') == 'error')
    skipped = sum(1 for item in trials if item.get('status') == 'skipped')
    completed = passed + failed
    scores = [float(item['score']) for item in trials if isinstance(item.get('score'), (int, float))]
    costs = [float(item['cost_usd']) for item in trials if isinstance(item.get('cost_usd'), (int, float))]
    latencies = [float(item['latency_ms']) for item in trials if isinstance(item.get('latency_ms'), (int, float))]
    total_cost = round(sum(costs), 6) if costs else None
    return {
        'total': len(trials),
        'completed': completed,
        'passed': passed,
        'failed': failed,
        'errors': errors,
        'skipped': skipped,
        'pass_rate': round(passed / completed, 4) if completed else None,
        'pass_rate_ci95': _wilson(passed, completed),
        'score_count': len(scores),
        'mean_score': round(sum(scores) / len(scores), 4) if scores else None,
        'cost_total_usd': total_cost,
        'cost_per_success_usd': round(total_cost / passed, 6) if total_cost is not None and passed else None,
        'latency_ms': {
            'count': len(latencies),
            'p50': _percentile(latencies, 0.50),
            'p95': _percentile(latencies, 0.95),
        },
    }


def summarize_run(run: RunRecord) -> dict[str, Any]:
    """Посчитать статистику одного прогона, включая разрез по категориям."""
    base = _metrics(run.trials)
    categories: dict[str, list[dict[str, Any]]] = {}
    for trial in run.trials:
        category = str(trial.get('category') or 'uncategorized')
        categories.setdefault(category, []).append(trial)
    return {
        'schema_version': _SCHEMA_VERSION,
        'run_id': run.run_id,
        'name': run.manifest.get('name') or run.run_id,
        'benchmark_id': run.manifest.get('benchmark_id') or 'custom',
        'benchmark_version': run.manifest.get('benchmark_version') or '',
        'agent': run.manifest.get('agent') or '',
        'model': run.manifest.get('model') or '',
        'harness': run.manifest.get('harness') or '',
        'status': run.manifest.get('status') or 'recorded',
        'created_at': run.manifest.get('created_at') or '',
        'metrics': base,
        'by_category': {name: _metrics(items) for name, items in sorted(categories.items())},
    }


def overall_summary(runs: Sequence[RunRecord]) -> dict[str, Any]:
    """Сводка по всем прогонам."""
    all_trials = [trial for run in runs for trial in run.trials]
    metrics = _metrics(all_trials)
    return {'run_count': len(runs), 'trial_count': len(all_trials), 'metrics': metrics}
