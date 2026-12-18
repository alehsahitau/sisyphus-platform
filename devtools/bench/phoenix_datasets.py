"""Сборка dataset-примеров из локальной папки и синхронизация с Phoenix."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import yaml
from devtools.bench.paths import BenchPaths, atomic_write_json
from devtools.bench.phoenix_api import DatasetInfo, PhoenixApiError
from devtools.bench.runs import RunRecord, load_selected_runs

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'DatasetPayload',
    'build_dataset_payload',
    'dataset_name',
    'sync_datasets_to_phoenix',
    'sync_runs_to_experiments',
]


class PhoenixSyncClient(Protocol):
    """Минимальный REST-контракт Phoenix, нужный синхронизации datasets/experiments."""

    def find_dataset(self, name: str) -> DatasetInfo | None: ...

    def get_examples(self, dataset_id: str) -> list[dict[str, Any]]: ...

    def upload_dataset(
        self,
        *,
        name: str,
        description: str,
        action: str,
        inputs: Sequence[dict[str, Any]],
        outputs: Sequence[dict[str, Any]],
        metadata: Sequence[dict[str, Any]],
        example_ids: Sequence[str],
    ) -> DatasetInfo: ...

    def list_experiments(self, dataset_id: str) -> list[dict[str, Any]]: ...

    def delete_experiment(self, experiment_id: str) -> None: ...

    def create_experiment(
        self,
        *,
        dataset_id: str,
        name: str,
        description: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]: ...

    def create_experiment_run(
        self,
        *,
        experiment_id: str,
        dataset_example_id: str,
        output: dict[str, Any],
        start_time: str,
        end_time: str,
        error: str | None = None,
    ) -> str: ...

    def upsert_evaluation(
        self,
        *,
        experiment_run_id: str,
        name: str,
        label: str,
        score: float | None,
        explanation: str,
        start_time: str,
        end_time: str,
    ) -> None: ...


class _DatasetBuildError(ValueError):
    """Локальный набор нельзя превратить в Phoenix dataset."""


@dataclass(frozen=True, slots=True)
class DatasetPayload:
    """Готовые arrays для `POST /v1/datasets/upload`."""

    benchmark_id: str
    name: str
    description: str
    version: str
    inputs: tuple[dict[str, Any], ...]
    outputs: tuple[dict[str, Any], ...]
    metadata: tuple[dict[str, Any], ...]
    example_ids: tuple[str, ...]


def dataset_name(benchmark_id: str) -> str:
    """Стабильное имя Phoenix dataset для локального набора."""
    return f'bench/{benchmark_id}'


def _example_id(benchmark_id: str, task_id: str) -> str:
    digest = hashlib.sha256(f'{benchmark_id}:{task_id}'.encode()).hexdigest()[:24]
    return f'b_{digest}'


def _read_manifest(paths: BenchPaths, benchmark_id: str) -> dict[str, Any] | None:
    path = paths.dataset_manifest(benchmark_id)
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _section(markdown: str, title: str) -> str:
    pattern = re.compile(rf'^##\s+{re.escape(title)}\s*$', re.IGNORECASE | re.MULTILINE)
    match = pattern.search(markdown)
    if match is None:
        return ''
    rest = markdown[match.end() :]
    next_section = re.search(r'^##\s+', rest, re.MULTILINE)
    return (rest[: next_section.start()] if next_section else rest).strip()


def _frontmatter(markdown: str) -> tuple[dict[str, Any], str]:
    if not markdown.startswith('---'):
        return {}, markdown
    end = markdown.find('\n---', 3)
    if end == -1:
        return {}, markdown
    raw = markdown[3:end].strip()
    try:
        loaded = yaml.safe_load(raw) or {}
    except yaml.YAMLError:
        loaded = {}
    body = markdown[end + 4 :].lstrip('\n')
    return (loaded if isinstance(loaded, dict) else {}), body


def _payload(
    *,
    benchmark_id: str,
    name: str,
    description: str,
    version: str,
    records: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]],
) -> DatasetPayload:
    inputs: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    metadata: list[dict[str, Any]] = []
    ids: list[str] = []
    seen: set[str] = set()
    for task_id, input_data, output_data, meta in records:
        if task_id in seen:
            continue
        seen.add(task_id)
        inputs.append(input_data)
        outputs.append(output_data)
        metadata.append(meta)
        ids.append(_example_id(benchmark_id, task_id))
    if not inputs:
        raise _DatasetBuildError(f'{benchmark_id}: нет примеров для Phoenix dataset')
    return DatasetPayload(
        benchmark_id=benchmark_id,
        name=name,
        description=description,
        version=version,
        inputs=tuple(inputs),
        outputs=tuple(outputs),
        metadata=tuple(metadata),
        example_ids=tuple(ids),
    )


def _pinchbench_payload(paths: BenchPaths, manifest: dict[str, Any]) -> DatasetPayload:
    payload_root = paths.dataset_payload('pinchbench')
    tasks_dir = payload_root / 'tasks'
    task_ids = [str(item) for item in manifest.get('task_ids') or []]
    if not task_ids and tasks_dir.is_dir():
        task_ids = sorted(path.stem for path in tasks_dir.glob('task_*.md') if path.name != 'TASK_TEMPLATE.md')
    records: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for task_id in task_ids:
        path = tasks_dir / f'{task_id}.md'
        if not path.is_file():
            continue
        markdown = path.read_text(encoding='utf-8')
        front, body = _frontmatter(markdown)
        prompt = _section(body, 'Prompt')
        expected = _section(body, 'Expected Behavior')
        criteria = _section(body, 'Grading Criteria')
        category = str(front.get('category') or '')
        grading_type = str(front.get('grading_type') or '')
        metadata: dict[str, Any] = {
            'benchmark_id': 'pinchbench',
            'version': str(manifest.get('version') or ''),
            'task_id': task_id,
            'category': category,
            'grading_type': grading_type,
            'source_file': f'tasks/{task_id}.md',
        }
        if front.get('timeout_seconds') is not None:
            metadata['timeout_seconds'] = int(front['timeout_seconds'])
        records.append(
            (
                task_id,
                {'task_id': task_id, 'prompt': prompt, 'category': category},
                {'grading_type': grading_type, 'expected_behavior': expected, 'grading_criteria': criteria},
                metadata,
            )
        )
    return _payload(
        benchmark_id='pinchbench',
        name=dataset_name('pinchbench'),
        description=f'PinchBench {manifest.get("version", "")} · MIT · {len(records)} tasks из локальной папки',
        version=str(manifest.get('version') or ''),
        records=records,
    )


def _tau2_payload(paths: BenchPaths, manifest: dict[str, Any]) -> DatasetPayload:
    domains_dir = paths.dataset_payload('tau2') / 'data' / 'tau2' / 'domains'
    records: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    if domains_dir.is_dir():
        for domain_dir in sorted(path for path in domains_dir.iterdir() if path.is_dir()):
            tasks_path = domain_dir / 'tasks.json'
            if not tasks_path.is_file():
                continue
            try:
                tasks = json.loads(tasks_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(tasks, list):
                continue
            domain = domain_dir.name
            for raw in tasks:
                if not isinstance(raw, dict) or raw.get('id') is None:
                    continue
                raw_id = str(raw['id'])
                task_id = f'{domain}:{raw_id}'
                scenario = _as_dict(raw.get('user_scenario'))
                instructions = _as_dict(scenario.get('instructions'))
                description = _as_dict(raw.get('description'))
                input_data = {
                    'task_id': task_id,
                    'domain': domain,
                    'reason_for_call': str(instructions.get('reason_for_call') or ''),
                    'known_info': str(instructions.get('known_info') or ''),
                }
                output_data = {
                    'purpose': str(description.get('purpose') or ''),
                    'relevant_policies': description.get('relevant_policies'),
                }
                meta = {
                    'benchmark_id': 'tau2',
                    'version': str(manifest.get('version') or ''),
                    'task_id': task_id,
                    'domain': domain,
                    'category': domain,
                    'source_file': f'data/tau2/domains/{domain}/tasks.json',
                }
                records.append((task_id, input_data, output_data, meta))
    return _payload(
        benchmark_id='tau2',
        name=dataset_name('tau2'),
        description=f'tau2-bench {manifest.get("version", "")} · MIT · {len(records)} task-записей доменов из локальной папки',
        version=str(manifest.get('version') or ''),
        records=records,
    )


def _gaia2_payload(paths: BenchPaths, manifest: dict[str, Any]) -> DatasetPayload:
    del paths
    configs = [str(item) for item in manifest.get('configs') or []]
    files = [item for item in manifest.get('files') or [] if isinstance(item, dict)]
    by_config: dict[str, dict[str, Any]] = {}
    for item in files:
        path = str(item.get('path') or '')
        name = Path(path).name
        config = name.split('-', 1)[0]
        by_config[config] = item
    records: list[tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for config in configs:
        item = by_config.get(config, {})
        task_id = f'gaia2:{config}'
        records.append(
            (
                task_id,
                {
                    'task_id': task_id,
                    'config': config,
                    'file': str(item.get('path') or ''),
                    'sha256': str(item.get('sha256') or ''),
                },
                {'expected_task_count': 160},
                {
                    'benchmark_id': 'gaia2',
                    'version': str(manifest.get('version') or ''),
                    'task_id': task_id,
                    'config': config,
                    'category': config,
                    'source_file': str(item.get('path') or ''),
                    'note': 'GAIA2 CLI config-level dataset example (parquet rows run via native runner).',
                },
            )
        )
    return _payload(
        benchmark_id='gaia2',
        name=dataset_name('gaia2'),
        description=f'GAIA2 CLI {manifest.get("version", "")} · CC BY 4.0 · 5 configs (800 сценариев) из локальной папки',
        version=str(manifest.get('version') or ''),
        records=records,
    )


def build_dataset_payload(paths: BenchPaths, benchmark_id: str) -> DatasetPayload:
    """Собрать payload датасета из скачанного manifest/payload."""
    manifest = _read_manifest(paths, benchmark_id)
    if manifest is None or manifest.get('status') != 'available':
        reason = str((manifest or {}).get('reason') or 'набор не скачан или недоступен')
        raise _DatasetBuildError(f'{benchmark_id}: {reason}')
    if benchmark_id == 'pinchbench':
        return _pinchbench_payload(paths, manifest)
    if benchmark_id == 'tau2':
        return _tau2_payload(paths, manifest)
    if benchmark_id == 'gaia2':
        return _gaia2_payload(paths, manifest)
    raise _DatasetBuildError(f'{benchmark_id}: нет builder-а Phoenix dataset')


def sync_datasets_to_phoenix(
    paths: BenchPaths,
    client: PhoenixSyncClient,
    *,
    only: Sequence[str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Перегрузить доступные наборы из `.bench/datasets` в Phoenix datasets.

    Dataset name стабилен (`bench/<id>`), example_ids детерминированы, поэтому
    повторный запуск обновляет существующий dataset, а не плодит копии.
    """
    paths.ensure()
    ids = list(only) if only else ['gaia2', 'pinchbench', 'tau2']
    results: list[dict[str, Any]] = []
    for benchmark_id in ids:
        try:
            payload = build_dataset_payload(paths, benchmark_id)
            existing = client.find_dataset(payload.name)
            action = 'update' if existing is not None else 'create'
            info = client.upload_dataset(
                name=payload.name,
                description=payload.description,
                action=action,
                inputs=payload.inputs,
                outputs=payload.outputs,
                metadata=payload.metadata,
                example_ids=payload.example_ids,
            )
            results.append(
                {
                    'benchmark_id': benchmark_id,
                    'status': 'ok',
                    'action': action,
                    'dataset_id': info.id,
                    'name': info.name,
                    'example_count': info.example_count,
                    'version': payload.version,
                }
            )
        except Exception as exc:  # noqa: BLE001 - ошибка одного набора не блокирует остальные
            results.append(
                {
                    'benchmark_id': benchmark_id,
                    'status': 'error',
                    'reason': f'{type(exc).__name__}: {exc}',
                }
            )
    atomic_write_json(
        paths.reports / 'phoenix-datasets.json',
        {
            'schema_version': 1,
            'status': 'ok' if all(item.get('status') == 'ok' for item in results) else 'error',
            'synced_at': (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z'),
            'datasets': results,
        },
    )
    return results


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _example_task_map(examples: Sequence[dict[str, Any]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    suffix_counts: dict[str, int] = {}
    for example in examples:
        input_data = _as_dict(example.get('input'))
        metadata = _as_dict(example.get('metadata'))
        task_id = str(input_data.get('task_id') or metadata.get('task_id') or '')
        example_id = str(example.get('node_id') or example.get('id') or example.get('example_id') or '')
        if not task_id or not example_id:
            continue
        mapping[task_id] = example_id
        if ':' in task_id:
            suffix = task_id.split(':', 1)[1]
            suffix_counts[suffix] = suffix_counts.get(suffix, 0) + 1
            mapping[f'__suffix__:{suffix}'] = example_id
    for example in examples:
        input_data = _as_dict(example.get('input'))
        metadata = _as_dict(example.get('metadata'))
        task_id = str(input_data.get('task_id') or metadata.get('task_id') or '')
        if ':' in task_id:
            suffix = task_id.split(':', 1)[1]
            if suffix_counts.get(suffix) == 1:
                mapping[suffix] = mapping[f'__suffix__:{suffix}']
    return mapping


def _iso(now: datetime | None) -> str:
    return (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _run_experiment(
    client: PhoenixSyncClient,
    record: RunRecord,
    dataset_id: str,
    examples: Sequence[dict[str, Any]],
    *,
    now: datetime | None,
) -> dict[str, Any]:
    task_map = _example_task_map(examples)
    timestamp = _iso(now)
    experiment_name = record.run_id
    for existing in client.list_experiments(dataset_id):
        if str(existing.get('name') or '') == experiment_name:
            client.delete_experiment(str(existing.get('id') or ''))
    manifest = record.manifest
    experiment = client.create_experiment(
        dataset_id=dataset_id,
        name=experiment_name,
        description=f'{manifest.get("name") or record.run_id} · {manifest.get("benchmark_id") or ""}',
        metadata={
            'run_id': record.run_id,
            'benchmark_id': manifest.get('benchmark_id') or '',
            'benchmark_version': manifest.get('benchmark_version') or '',
            'agent': manifest.get('agent') or '',
            'model': manifest.get('model') or '',
            'harness': manifest.get('harness') or '',
            'status': manifest.get('status') or 'recorded',
            'created_at': manifest.get('created_at') or '',
        },
    )
    experiment_id = str(experiment['id'])
    created_runs = 0
    unmatched: list[str] = []
    for trial in record.trials:
        task_id = str(trial.get('task_id') or '')
        example_id = task_map.get(task_id)
        if example_id is None:
            unmatched.append(task_id)
            continue
        output = {
            'task_id': task_id,
            'category': str(trial.get('category') or ''),
            'status': str(trial.get('status') or ''),
            'passed': trial.get('passed'),
            'score': trial.get('score'),
            'latency_ms': trial.get('latency_ms'),
            'cost_usd': trial.get('cost_usd'),
            'error_present': bool(trial.get('error')),
        }
        run_id = client.create_experiment_run(
            experiment_id=experiment_id,
            dataset_example_id=example_id,
            output=output,
            start_time=timestamp,
            end_time=timestamp,
        )
        created_runs += 1
        status = str(trial.get('status') or 'unknown')
        score = trial.get('score')
        explanation = f'task={task_id}; status={status}; category={trial.get("category") or "—"}'
        client.upsert_evaluation(
            experiment_run_id=run_id,
            name='benchmark_score',
            label=status,
            score=float(score) if isinstance(score, (int, float)) else None,
            explanation=explanation,
            start_time=timestamp,
            end_time=timestamp,
        )
        client.upsert_evaluation(
            experiment_run_id=run_id,
            name='benchmark_pass',
            label='pass' if status == 'passed' else ('skip' if status == 'skipped' else 'fail'),
            score=1.0 if status == 'passed' else 0.0,
            explanation=explanation,
            start_time=timestamp,
            end_time=timestamp,
        )
    return {
        'run_id': record.run_id,
        'experiment_id': experiment_id,
        'experiment_name': experiment_name,
        'dataset_id': dataset_id,
        'runs_created': created_runs,
        'unmatched_tasks': unmatched,
        'status': 'ok',
    }


def sync_runs_to_experiments(
    paths: BenchPaths,
    client: PhoenixSyncClient,
    *,
    run_ids: Sequence[str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Пересобрать Phoenix experiments для локальных прогонов."""
    paths.ensure()
    records = load_selected_runs(paths, run_ids)
    results: list[dict[str, Any]] = []
    dataset_results: list[dict[str, Any]] = []
    dataset_cache: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for record in records:
        benchmark_id = str(record.manifest.get('benchmark_id') or 'custom')
        try:
            if benchmark_id not in dataset_cache:
                info = client.find_dataset(dataset_name(benchmark_id))
                if info is not None:
                    dataset_id = info.id
                else:
                    synced = sync_datasets_to_phoenix(paths, client, only=[benchmark_id], now=now)
                    dataset_results.extend(synced)
                    item = synced[0]
                    if item.get('status') != 'ok':
                        raise PhoenixApiError(str(item.get('reason') or 'dataset не синхронизирован'))
                    dataset_id = str(item['dataset_id'])
                dataset_cache[benchmark_id] = (dataset_id, client.get_examples(dataset_id))
            dataset_id, examples = dataset_cache[benchmark_id]
            results.append(_run_experiment(client, record, dataset_id, examples, now=now))
        except Exception as exc:  # noqa: BLE001 - ошибка одного run не блокирует остальные
            results.append(
                {
                    'run_id': record.run_id,
                    'status': 'error',
                    'reason': f'{type(exc).__name__}: {exc}',
                }
            )
    atomic_write_json(
        paths.reports / 'phoenix-experiments.json',
        {
            'schema_version': 1,
            'status': 'ok' if all(item.get('status') == 'ok' for item in results) else 'error',
            'synced_at': _iso(now),
            'datasets': dataset_results,
            'experiments': results,
        },
    )
    return results
