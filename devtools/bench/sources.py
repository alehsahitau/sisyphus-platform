"""Загрузчики официальных наборов GAIA2, PinchBench, tau2 и blocked Hermes Bench."""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol

import yaml
from devtools.bench.catalog import (
    BENCHMARKS,
    GAIA2_CONFIGS,
    GAIA2_DATASET,
    GAIA2_REVISION,
    GAIA2_TASKS_PER_CONFIG,
    PINCHBENCH_REF,
    TAU2_REF,
    BenchmarkSpec,
    source_specs,
)
from devtools.bench.fetchers import ExtractedFiles, extract_selected_members
from devtools.bench.paths import BenchPaths, atomic_write_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from devtools.bench.fetchers import DownloadedFile

__all__ = ['BenchPullError', 'FetcherProtocol', 'pull_benchmarks', 'write_catalog']

_SCHEMA_VERSION = 1


class FetcherProtocol(Protocol):
    """Минимальный интерфейс загрузчика для реального HTTP и тестовых подмен."""

    def get_json(self, url: str) -> Any:
        """GET JSON."""
        ...

    def get_bytes(self, url: str) -> bytes:
        """GET bytes."""
        ...

    def download(self, url: str, destination: Path) -> DownloadedFile:
        """Скачать URL в файл."""
        ...


class BenchPullError(RuntimeError):
    """Ошибка загрузки конкретного набора."""


def _now_iso(now: datetime | None) -> str:
    return (now or datetime.now(tz=UTC)).astimezone(UTC).isoformat().replace('+00:00', 'Z')


def _reset_payload(paths: BenchPaths, benchmark_id: str) -> Path:
    """Очистить только payload конкретного набора внутри home."""
    payload = paths.dataset_payload(benchmark_id)
    home = paths.home.resolve()
    resolved_parent = payload.parent.resolve()
    if home not in resolved_parent.parents and resolved_parent != home:
        raise BenchPullError('payload вне каталога benchmark home')
    if payload.exists():
        shutil.rmtree(payload)
    payload.mkdir(parents=True, exist_ok=True)
    return payload


def _extracted_records(extracted: ExtractedFiles) -> list[dict[str, Any]]:
    return [{'path': item.path, 'size': item.size, 'sha256': item.sha256} for item in extracted.files]


def _base_manifest(spec: BenchmarkSpec, *, now: datetime | None) -> dict[str, Any]:
    return {
        'schema_version': _SCHEMA_VERSION,
        'id': spec.id,
        'title': spec.title,
        'version': spec.version,
        'license': spec.license,
        'source_url': spec.source_url,
        'homepage': spec.homepage,
        'description': spec.description,
        'status': spec.status,
        'reason': spec.reason,
        'fetched_at': _now_iso(now),
        'task_count': None,
        'expected_task_count': spec.expected_task_count,
        'files': [],
        'configs': [],
    }


def _gaia2_manifest(
    paths: BenchPaths, spec: BenchmarkSpec, fetcher: FetcherProtocol, *, now: datetime | None
) -> dict[str, Any]:
    payload = _reset_payload(paths, spec.id)
    tree_url = f'https://huggingface.co/api/datasets/{GAIA2_DATASET}/tree/{GAIA2_REVISION}?recursive=true'
    tree = fetcher.get_json(tree_url)
    if not isinstance(tree, list):
        raise BenchPullError('GAIA2: неожиданный ответ API списка файлов')
    parquet_paths = sorted(
        str(item['path'])
        for item in tree
        if isinstance(item, dict)
        and item.get('type') == 'file'
        and str(item.get('path', '')).startswith('data/')
        and str(item.get('path', '')).endswith('.parquet')
    )
    expected_names = [f'data/{config}-test-00000-of-00001.parquet' for config in GAIA2_CONFIGS]
    missing = [name for name in expected_names if name not in parquet_paths]
    if missing:
        raise BenchPullError(f'GAIA2: в датасете нет ожидаемых configs: {", ".join(missing)}')
    files: list[dict[str, Any]] = []
    for rel in expected_names:
        dest = payload.joinpath(*PurePosixPath(rel).parts)
        url = f'https://huggingface.co/datasets/{GAIA2_DATASET}/resolve/{GAIA2_REVISION}/{rel}'
        downloaded = fetcher.download(url, dest)
        files.append({'path': rel, 'size': downloaded.size, 'sha256': downloaded.sha256})
    manifest = _base_manifest(spec, now=now)
    manifest.update(
        {
            'status': 'available',
            'reason': '',
            'task_count': GAIA2_TASKS_PER_CONFIG * len(GAIA2_CONFIGS),
            'configs': list(GAIA2_CONFIGS),
            'files': files,
            'source_ref': GAIA2_REVISION,
            'note': 'Сырые parquet-файлы 5 configs; по 160 сценариев на config.',
        }
    )
    return manifest


def _download_archive(fetcher: FetcherProtocol, url: str) -> tuple[Path, str, Path]:
    temp_dir = Path(tempfile.mkdtemp(prefix='sisyphus-bench-'))
    archive = temp_dir / 'source.tar.gz'
    downloaded = fetcher.download(url, archive)
    return archive, downloaded.sha256, temp_dir


def _pinchbench_manifest(
    paths: BenchPaths, spec: BenchmarkSpec, fetcher: FetcherProtocol, *, now: datetime | None
) -> dict[str, Any]:
    payload = _reset_payload(paths, spec.id)
    url = f'https://codeload.github.com/pinchbench/skill/tar.gz/refs/tags/{PINCHBENCH_REF}'
    archive, archive_sha, temp_dir = _download_archive(fetcher, url)
    try:
        extracted = extract_selected_members(
            archive,
            payload,
            allowed_prefixes=('tasks/', 'scripts/', 'assets/', 'BENCHMARK_VERSION', 'LICENSE'),
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    task_files = [
        item
        for item in extracted.files
        if item.path.startswith('tasks/task_') and item.path.endswith('.md') and item.path != 'tasks/TASK_TEMPLATE.md'
    ]
    manifest_yaml = payload / 'tasks' / 'manifest.yaml'
    task_ids: list[str] = []
    categories: list[str] = []
    if manifest_yaml.is_file():
        loaded = yaml.safe_load(manifest_yaml.read_text(encoding='utf-8')) or {}
        if isinstance(loaded, dict):
            raw_categories = loaded.get('categories')
            if isinstance(raw_categories, dict):
                categories = [str(name) for name in raw_categories]
                for values in raw_categories.values():
                    if isinstance(values, list):
                        task_ids.extend(str(item) for item in values)
            for item in loaded.get('run_first', []) or []:
                if str(item) not in task_ids:
                    task_ids.append(str(item))
    if not task_ids:
        task_ids = [Path(item.path).stem for item in task_files]
    manifest = _base_manifest(spec, now=now)
    manifest.update(
        {
            'status': 'available',
            'reason': '',
            'task_count': len(task_ids),
            'configs': categories,
            'task_ids': task_ids,
            'files': _extracted_records(extracted),
            'source_ref': PINCHBENCH_REF,
            'source_archive_sha256': archive_sha,
            'unsafe_members_skipped': list(extracted.skipped_unsafe),
        }
    )
    return manifest


def _count_tau2_tasks(payload: Path) -> tuple[int, list[str]]:
    tasks_root = payload / 'data' / 'tau2' / 'domains'
    total = 0
    domains: list[str] = []
    if tasks_root.is_dir():
        for domain_dir in sorted(path for path in tasks_root.iterdir() if path.is_dir()):
            domains.append(domain_dir.name)
            tasks_file = domain_dir / 'tasks.json'
            if not tasks_file.is_file():
                continue
            try:
                loaded = json.loads(tasks_file.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if isinstance(loaded, list):
                total += len(loaded)
    return total, domains


def _tau2_manifest(
    paths: BenchPaths, spec: BenchmarkSpec, fetcher: FetcherProtocol, *, now: datetime | None
) -> dict[str, Any]:
    payload = _reset_payload(paths, spec.id)
    url = f'https://codeload.github.com/sierra-research/tau2-bench/tar.gz/refs/tags/{TAU2_REF}'
    archive, archive_sha, temp_dir = _download_archive(fetcher, url)
    try:
        extracted = extract_selected_members(
            archive,
            payload,
            allowed_prefixes=(
                'data/tau2/domains/',
                'data/tau2/benchmarks/',
                'data/tau2/user_simulator/',
                'data/tau2/judge_catalog/',
                'data/tau2/task_subsets/',
                'LICENSE',
            ),
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    if not any(item.path.startswith('data/tau2/') for item in extracted.files):
        raise BenchPullError('tau2: в архиве нет data/tau2')
    task_count, domains = _count_tau2_tasks(payload)
    manifests_dir = payload / 'data' / 'tau2' / 'benchmarks'
    benchmark_manifests = sorted(path.name for path in manifests_dir.glob('*.json')) if manifests_dir.is_dir() else []
    manifest = _base_manifest(spec, now=now)
    manifest.update(
        {
            'status': 'available',
            'reason': '',
            'task_count': task_count,
            'configs': domains,
            'benchmark_manifests': benchmark_manifests,
            'files': _extracted_records(extracted),
            'source_ref': TAU2_REF,
            'source_archive_sha256': archive_sha,
            'unsafe_members_skipped': list(extracted.skipped_unsafe),
        }
    )
    return manifest


def _blocked_manifest(paths: BenchPaths, spec: BenchmarkSpec, *, now: datetime | None) -> dict[str, Any]:
    payload = paths.dataset_payload(spec.id)
    if payload.exists():
        shutil.rmtree(payload)
    manifest = _base_manifest(spec, now=now)
    manifest.update({'status': 'blocked', 'reason': spec.reason or 'источник недоступен', 'task_count': None})
    return manifest


def _pull_one(
    paths: BenchPaths,
    spec: BenchmarkSpec,
    fetcher: FetcherProtocol | None,
    *,
    now: datetime | None,
) -> dict[str, Any]:
    if spec.status == 'blocked':
        return _blocked_manifest(paths, spec, now=now)
    if fetcher is None:
        raise BenchPullError('fetcher не передан')
    if spec.id == 'gaia2':
        return _gaia2_manifest(paths, spec, fetcher, now=now)
    if spec.id == 'pinchbench':
        return _pinchbench_manifest(paths, spec, fetcher, now=now)
    if spec.id == 'tau2':
        return _tau2_manifest(paths, spec, fetcher, now=now)
    raise BenchPullError(f'нет загрузчика для {spec.id}')


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def write_catalog(paths: BenchPaths) -> list[dict[str, Any]]:
    """Собрать `.bench/datasets/catalog.json` из manifest-файлов."""
    manifests: list[dict[str, Any]] = []
    for item_id in BENCHMARKS:
        manifest = _read_json(paths.dataset_manifest(item_id))
        if manifest is not None:
            manifests.append(manifest)
    atomic_write_json(paths.catalog_path, {'schema_version': _SCHEMA_VERSION, 'benchmarks': manifests})
    return manifests


def pull_benchmarks(
    paths: BenchPaths,
    *,
    ids: Sequence[str] | None = None,
    force: bool = False,
    fetcher: FetcherProtocol | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Стянуть выбранные наборы в `.bench/datasets`; blocked-записи не качаются.

    Уже существующий manifest с той же версией и статусом переиспользуется без
    сети. Ошибка одного доступного источника не мешает остальным: она
    фиксируется manifest-ом со `status='error'`.
    """
    paths.ensure()
    specs = source_specs(tuple(ids) if ids else None)
    results: list[dict[str, Any]] = []
    for spec in specs:
        target = paths.dataset_manifest(spec.id)
        existing = _read_json(target)
        if (
            not force
            and existing is not None
            and existing.get('version') == spec.version
            and existing.get('status') in {'available', 'blocked'}
        ):
            results.append(existing)
            continue
        try:
            manifest = _pull_one(paths, spec, fetcher, now=now)
        except Exception as exc:  # noqa: BLE001 - ошибка источника фиксируется, остальные продолжаются
            manifest = _base_manifest(spec, now=now)
            manifest.update(
                {
                    'status': 'error',
                    'reason': f'{type(exc).__name__}: {exc}',
                    'task_count': None,
                }
            )
        atomic_write_json(target, manifest)
        results.append(manifest)
    write_catalog(paths)
    return results
