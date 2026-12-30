"""Локальный benchmark-контур: pull, импорт, статистика, dev-UI и Phoenix sink."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from devtools.bench import cli
from devtools.bench.analyst import ask_analyst, build_run_context, sanitize_bench_html
from devtools.bench.catalog import GAIA2_CONFIGS
from devtools.bench.fetchers import DownloadedFile, extract_selected_members
from devtools.bench.native import (
    NativeRunOptions,
    benchmark_id_from_dataset_name,
    run_native_benchmark,
)
from devtools.bench.paths import BenchPaths
from devtools.bench.phoenix_api import DatasetInfo
from devtools.bench.phoenix_datasets import (
    build_dataset_payload,
    dataset_name,
    sync_datasets_to_phoenix,
    sync_runs_to_experiments,
)
from devtools.bench.phoenix_sink import sync_runs_to_phoenix
from devtools.bench.report import build_report
from devtools.bench.runs import BenchRunError, import_run, load_runs, summarize_run
from devtools.bench.sources import pull_benchmarks
from devtools.bench.wrappers import pinchbench_agent as pinch_wrapper
from devtools.bench.wrappers.pinchbench_agent import (
    _prepare_workspace,
    _select_tasks,
    _split_task_ids,
    _transcript_from_messages,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import src.agent_core.models as models_module

if TYPE_CHECKING:
    from collections.abc import Mapping


_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _tar_gz(root: str, files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for relative, payload in files.items():
            info = tarfile.TarInfo(f'{root}/{relative}')
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _fixture_bytes() -> dict[str, bytes]:
    pinch_files = {
        'BENCHMARK_VERSION': b'2.0.0\n',
        'LICENSE': b'MIT\n',
        'README.md': b'ignored\n',
        'tasks/TASK_TEMPLATE.md': b'template\n',
        'tasks/task_sanity.md': b'---\nid: task_sanity\n---\n',
        'tasks/task_a.md': b'---\nid: task_a\n---\n',
        'tasks/task_b.md': b'---\nid: task_b\n---\n',
        'tasks/manifest.yaml': (
            b'run_first:\n  - task_sanity\ncategories:\n  productivity:\n    - task_a\n  research:\n    - task_b\n'
        ),
    }
    tau_files = {
        'LICENSE': b'MIT\n',
        'docs/readme.md': b'ignored\n',
        'data/tau2/domains/airline/tasks.json': b'[{"id": "a1"}, {"id": "a2"}]',
        'data/tau2/domains/retail/tasks.json': b'[{"id": "r1"}]',
        'data/tau2/benchmarks/text.json': b'{"name": "text-v1"}',
        'data/tau2/user_simulator/policy.md': b'policy\n',
    }
    gaia_tree = [
        {'type': 'file', 'path': f'data/{config}-test-00000-of-00001.parquet', 'size': 10} for config in GAIA2_CONFIGS
    ]
    return {
        'pinchbench': _tar_gz('skill-2.0.0', pinch_files),
        'tau2': _tar_gz('tau2-bench-2.0.0', tau_files),
        'gaia_tree': json.dumps(gaia_tree).encode('utf-8'),
    }


class _FakeFetcher:
    """Подменяет сеть: отдаёт фикстуры и пишет скачанные файлы в dest."""

    def __init__(self) -> None:
        self.fixtures = _fixture_bytes()
        self.calls: list[str] = []

    def get_json(self, url: str) -> Any:
        self.calls.append(url)
        if url.endswith('?recursive=true'):
            return json.loads(self.fixtures['gaia_tree'])
        raise AssertionError(f'неожиданный get_json: {url}')

    def get_bytes(self, url: str) -> bytes:
        self.calls.append(url)
        if 'gaia2-cli/resolve' in url:
            return b'parquet:' + url.rsplit('/', 1)[-1].encode('utf-8')
        raise AssertionError(f'неожиданный get_bytes: {url}')

    def download(self, url: str, destination: Path) -> DownloadedFile:
        self.calls.append(url)
        if 'pinchbench/skill' in url:
            payload = self.fixtures['pinchbench']
        elif 'tau2-bench' in url:
            payload = self.fixtures['tau2']
        elif 'gaia2-cli/resolve' in url:
            payload = b'parquet:' + url.rsplit('/', 1)[-1].encode('utf-8')
        else:
            raise AssertionError(f'неожиданный download: {url}')
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        return DownloadedFile(destination, len(payload), hashlib.sha256(payload).hexdigest())


def _pull(paths: BenchPaths, fetcher: _FakeFetcher | None = None) -> dict[str, dict[str, Any]]:
    manifests = pull_benchmarks(paths, fetcher=fetcher or _FakeFetcher(), now=_NOW)
    return {str(item['id']): item for item in manifests}


def test_pull_sources_extracts_expected_payloads_and_marks_hermes_blocked(tmp_path: Path) -> None:
    """GAIA2/PinchBench/tau2 сохраняют payload; официальный Hermes Bench — blocked."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    fetcher = _FakeFetcher()

    manifests = _pull(paths, fetcher)

    assert manifests['gaia2']['status'] == 'available'
    assert manifests['gaia2']['task_count'] == 800
    assert manifests['gaia2']['configs'] == list(GAIA2_CONFIGS)
    assert len(manifests['gaia2']['files']) == 5
    assert (paths.dataset_payload('gaia2') / 'data' / 'search-test-00000-of-00001.parquet').is_file()

    assert manifests['pinchbench']['status'] == 'available'
    assert manifests['pinchbench']['task_count'] == 3
    assert manifests['pinchbench']['configs'] == ['productivity', 'research']
    assert (paths.dataset_payload('pinchbench') / 'tasks' / 'task_a.md').is_file()
    assert not (paths.dataset_payload('pinchbench') / 'README.md').exists()

    assert manifests['tau2']['status'] == 'available'
    assert manifests['tau2']['task_count'] == 3
    assert manifests['tau2']['configs'] == ['airline', 'retail']
    assert (paths.dataset_payload('tau2') / 'data' / 'tau2' / 'benchmarks' / 'text.json').is_file()

    assert manifests['hermes_bench']['status'] == 'blocked'
    assert 'не опубликован' in manifests['hermes_bench']['reason']
    assert manifests['hermes_bench']['task_count'] is None
    assert not paths.dataset_payload('hermes_bench').exists()
    assert paths.catalog_path.is_file()


def test_second_pull_skips_existing_and_force_redownloads(tmp_path: Path) -> None:
    """Повторный pull без force не ходит в сеть; force перекачивает."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())
    calls_after_first = 0
    fetcher = _FakeFetcher()

    manifests = _pull(paths, fetcher)

    assert {item['status'] for item in manifests.values()} == {'available', 'blocked'}
    assert fetcher.calls == []
    assert calls_after_first == 0

    forced = _FakeFetcher()
    forced_manifests = pull_benchmarks(paths, ids=['tau2'], force=True, fetcher=forced, now=_NOW)
    assert forced_manifests[0]['status'] == 'available'
    assert forced.calls


def test_pull_error_is_recorded_without_breaking_other_sources(tmp_path: Path) -> None:
    """Сбой одного источника фиксируется status=error, остальные продолжаются."""

    class _BrokenFetcher(_FakeFetcher):
        def download(self, url: str, destination: Path) -> DownloadedFile:
            if 'tau2-bench' in url:
                raise RuntimeError('network down')
            return super().download(url, destination)

    paths = BenchPaths.resolve(tmp_path / 'bench')
    manifests = _pull(paths, _BrokenFetcher())

    assert manifests['pinchbench']['status'] == 'available'
    assert manifests['tau2']['status'] == 'error'
    assert 'RuntimeError' in manifests['tau2']['reason']


def test_extract_selected_members_rejects_traversal(tmp_path: Path) -> None:
    """Tar-члены с `..` или абсолютным путём не извлекаются."""
    archive = tmp_path / 'bad.tar.gz'
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
        for name in ('root/tasks/ok.md', 'root/../evil.md', '/absolute.md'):
            info = tarfile.TarInfo(name)
            info.size = 2
            tar.addfile(info, io.BytesIO(b'ok'))
    archive.write_bytes(buffer.getvalue())

    extracted = extract_selected_members(archive, tmp_path / 'out', allowed_prefixes=('tasks/',))

    assert [item.path for item in extracted.files] == ['tasks/ok.md']
    assert len(extracted.skipped_unsafe) == 2
    assert not (tmp_path / 'evil.md').exists()
    assert not (tmp_path / 'out' / '..' / 'evil.md').exists()


def _trial_rows() -> list[dict[str, Any]]:
    return [
        {'task_id': 't1', 'status': 'passed', 'score': 1.0, 'category': 'math', 'latency_ms': 100, 'cost_usd': 0.1},
        {'task_id': 't2', 'status': 'failed', 'score': 0.0, 'category': 'math', 'latency_ms': 300, 'cost_usd': 0.2},
        {'task_id': 't3', 'status': 'error', 'category': 'math', 'latency_ms': 200, 'error': 'boom'},
        {'task_id': 't4', 'status': 'passed', 'score': 0.8, 'category': 'other', 'latency_ms': 500, 'cost_usd': 0.05},
        {'task_id': 't5', 'status': 'skipped', 'category': 'other'},
    ]


def test_import_run_and_report_are_local_and_complete(tmp_path: Path) -> None:
    """Импорт считает статистику, строит отчёт/UI без внешних ресурсов и скрывает blocked-причину."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())
    source = tmp_path / 'trials.jsonl'
    source.write_text('\n'.join(json.dumps(row) for row in _trial_rows()) + '\n', encoding='utf-8')

    record = import_run(
        paths,
        source,
        benchmark_id='gaia2',
        name='smoke',
        agent='sisyphus',
        model='test-model',
        harness='deepagents',
        now=_NOW,
    )
    run_stats = summarize_run(record)

    assert run_stats['metrics']['total'] == 5
    assert run_stats['metrics']['passed'] == 2
    assert run_stats['metrics']['failed'] == 1
    assert run_stats['metrics']['errors'] == 1
    assert run_stats['metrics']['skipped'] == 1
    assert run_stats['metrics']['pass_rate'] == pytest.approx(2 / 3, abs=1e-3)
    assert run_stats['metrics']['mean_score'] == pytest.approx(0.6)
    assert run_stats['metrics']['cost_total_usd'] == pytest.approx(0.35)
    assert run_stats['metrics']['cost_per_success_usd'] == pytest.approx(0.175)
    assert run_stats['metrics']['latency_ms']['p50'] == 250.0
    assert run_stats['metrics']['pass_rate_ci95'] is not None
    assert run_stats['by_category']['math']['passed'] == 1
    assert run_stats['by_category']['math']['errors'] == 1

    artifacts = build_report(paths, now=_NOW)
    stats = json.loads(Path(artifacts.statistics).read_text(encoding='utf-8'))
    markdown = Path(artifacts.markdown).read_text(encoding='utf-8')
    html = Path(artifacts.ui).read_text(encoding='utf-8')

    assert stats['overall']['run_count'] == 1
    assert stats['overall']['trial_count'] == 5
    assert {item['id'] for item in stats['benchmarks']} >= {'gaia2', 'pinchbench', 'tau2', 'hermes_bench'}
    assert record.run_id in markdown
    assert 'Sisyphus bench' in markdown
    assert 'hermes_bench' in html
    assert 'не опубликован' in html
    assert record.run_id in html
    assert '<script' not in html.lower()
    assert 'src=' not in html.lower()
    assert 'href="http' not in html.lower()
    assert 'fetch(' not in html.lower()
    assert str(paths.home) in html


def test_import_rejects_invalid_trial_and_accepts_json_object(tmp_path: Path) -> None:
    """JSON-объект с trials принимается; trial без статуса/score отклоняется."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    bad = tmp_path / 'bad.jsonl'
    bad.write_text(json.dumps({'task_id': 't1'}) + '\n', encoding='utf-8')
    with pytest.raises(BenchRunError, match='status'):
        import_run(paths, bad, benchmark_id='demo', now=_NOW)

    good = tmp_path / 'run.json'
    good.write_text(
        json.dumps(
            {
                'benchmark': 'demo',
                'agent': 'a',
                'model': 'm',
                'trials': [{'id': 'x', 'status': 'passed', 'score': 1.0, 'category': 'c'}],
            }
        ),
        encoding='utf-8',
    )
    record = import_run(paths, good, name='json-run', now=_NOW)
    assert record.manifest['benchmark_id'] == 'demo'
    assert record.manifest['agent'] == 'a'
    assert len(load_runs(paths)) == 1


def test_cli_import_report_and_ui_use_only_home(tmp_path: Path) -> None:
    """CLI import-run/report пишут отчёт и dev-UI в указанный home."""
    home = tmp_path / 'home'
    source = tmp_path / 'run.jsonl'
    source.write_text('\n'.join(json.dumps(row) for row in _trial_rows()[:2]) + '\n', encoding='utf-8')

    code = cli.main(
        [
            '--home',
            str(home),
            'import-run',
            str(source),
            '--benchmark',
            'demo',
            '--agent',
            'agent-a',
            '--model',
            'model-b',
            '--harness',
            'harness-c',
        ]
    )
    assert code == 0
    assert (home / 'reports' / 'index.html').is_file()
    assert (home / 'reports' / 'statistics.json').is_file()
    assert (home / 'reports' / 'report.md').is_file()
    assert (home / 'runs').is_dir()

    code = cli.main(['--home', str(home), 'report'])
    assert code == 0


async def _noop_shutdown() -> None:
    return None


async def test_phoenix_sink_exports_metrics_and_local_dev_content(tmp_path: Path) -> None:
    """В локальном dev-профиле Phoenix sink сохраняет prompt/output/error/PII в спанах."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    source = tmp_path / 'run.jsonl'
    source.write_text(
        '\n'.join(
            json.dumps(row)
            for row in (
                {
                    'task_id': 'task-secret',
                    'status': 'error',
                    'category': 'math',
                    'latency_ms': 123,
                    'cost_usd': 0.01,
                    'error': 'TOP_SECRET_ERROR_TEXT',
                    'metadata': {'prompt': 'TOP_SECRET_PROMPT', 'output': 'TOP_SECRET_OUTPUT'},
                },
                {'task_id': 'task-ok', 'status': 'passed', 'score': 1.0, 'category': 'math'},
            )
        )
        + '\n',
        encoding='utf-8',
    )
    record = import_run(paths, source, benchmark_id='demo', name='phoenix-smoke', now=_NOW)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('test-bench')

    result = await sync_runs_to_phoenix(paths, tracer=tracer, capture_content=True, now=_NOW)

    assert result.status == 'exported'
    assert result.run_count == 1
    assert result.trial_count == 2
    assert result.span_count == 3
    spans = exporter.get_finished_spans()
    assert len(spans) == 3
    run_span = next(span for span in spans if span.name == 'bench.run')
    assert run_span.attributes is not None
    assert run_span.attributes['sisyphus.bench.run_id'] == record.run_id
    assert run_span.attributes['sisyphus.bench.trials'] == 2
    assert run_span.attributes['sisyphus.bench.errors'] == 1
    trial_spans = [span for span in spans if span.name == 'bench.trial']
    assert {span.attributes['sisyphus.bench.task_id'] for span in trial_spans if span.attributes} == {
        'task-secret',
        'task-ok',
    }
    serialized = str([dict(span.attributes or {}) for span in spans])
    assert 'TOP_SECRET_PROMPT' in serialized
    assert 'TOP_SECRET_OUTPUT' in serialized
    assert 'TOP_SECRET_ERROR_TEXT' in serialized
    assert (paths.reports / 'phoenix-sync.json').is_file()
    assert json.loads((paths.reports / 'phoenix-sync.json').read_text(encoding='utf-8'))['last']['status'] == 'exported'


async def test_phoenix_sink_redacts_content_in_prod_profile(tmp_path: Path) -> None:
    """В production-профиле Phoenix sink не пишет prompt/output/error в спаны."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    source = tmp_path / 'run.jsonl'
    source.write_text(
        json.dumps(
            {
                'task_id': 'task-secret',
                'status': 'error',
                'error': 'PROD_SECRET_ERROR',
                'metadata': {'prompt': 'PROD_SECRET_PROMPT', 'output': 'PROD_SECRET_OUTPUT'},
            }
        )
        + '\n',
        encoding='utf-8',
    )
    import_run(paths, source, benchmark_id='demo', name='phoenix-prod', now=_NOW)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer('test-bench-prod')

    result = await sync_runs_to_phoenix(paths, tracer=tracer, capture_content=False, now=_NOW)

    assert result.status == 'exported'
    serialized = str([dict(span.attributes or {}) for span in exporter.get_finished_spans()])
    assert 'PROD_SECRET' not in serialized


async def test_phoenix_sink_skips_gracefully_when_collector_disabled(tmp_path: Path) -> None:
    """Недоступный Phoenix даёт skipped с причиной и не ломает локальные данные."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    source = tmp_path / 'run.jsonl'
    source.write_text(json.dumps({'task_id': 't', 'status': 'passed'}) + '\n', encoding='utf-8')
    import_run(paths, source, benchmark_id='demo', now=_NOW)

    async def _disabled_setup() -> Any:
        return SimpleNamespace(enabled=False, reason='collector unavailable', project_name='sisyphus')

    result = await sync_runs_to_phoenix(paths, setup=_disabled_setup, shutdown=_noop_shutdown, now=_NOW)

    assert result.status == 'skipped'
    assert result.reason == 'collector unavailable'
    assert result.span_count == 0
    assert (paths.reports / 'phoenix-sync.json').is_file()


async def test_phoenix_sink_skips_when_no_runs(tmp_path: Path) -> None:
    """Без локальных прогонов sink возвращает skipped(no_runs)."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    result = await sync_runs_to_phoenix(paths, tracer=object(), now=_NOW)
    assert result.status == 'skipped'
    assert result.reason == 'no_runs'


def test_gitignore_excludes_local_bench_home() -> None:
    """Папка `.bench/` не отслеживается Git."""
    gitignore = (Path(__file__).resolve().parents[3] / '.gitignore').read_text(encoding='utf-8')
    assert '.bench/' in gitignore.splitlines()


class _FakePhoenix:
    """Мини-заглушка dataset/experiment API для тестов перегрузки."""

    def __init__(self) -> None:
        self.datasets: dict[str, dict[str, Any]] = {}
        self.examples: dict[str, list[dict[str, Any]]] = {}
        self.experiments: dict[str, dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.evaluations: list[dict[str, Any]] = []
        self._counter = 0

    def find_dataset(self, name: str) -> Any:
        raw = self.datasets.get(name)
        if raw is None:
            return None
        return DatasetInfo(
            id=raw['id'], name=name, description=raw['description'], example_count=len(self.examples[raw['id']])
        )

    def upload_dataset(
        self,
        *,
        name: str,
        description: str,
        action: str,
        inputs: Any,
        outputs: Any,
        metadata: Any,
        example_ids: Any,
    ) -> Any:
        raw = self.datasets.get(name)
        if raw is None:
            self._counter += 1
            raw = {'id': f'ds-{self._counter}', 'description': description}
            self.datasets[name] = raw
        raw['description'] = description
        self.examples[raw['id']] = [
            {'id': example_id, 'input': inp, 'output': out, 'metadata': meta}
            for example_id, inp, out, meta in zip(example_ids, inputs, outputs, metadata, strict=True)
        ]
        return DatasetInfo(id=raw['id'], name=name, description=description, example_count=len(inputs))

    def get_examples(self, dataset_id: str) -> list[dict[str, Any]]:
        return list(self.examples.get(dataset_id, []))

    def list_experiments(self, dataset_id: str) -> list[dict[str, Any]]:
        return [item for item in self.experiments.values() if item.get('dataset_id') == dataset_id]

    def delete_experiment(self, experiment_id: str) -> None:
        self.experiments.pop(experiment_id, None)

    def create_experiment(
        self, *, dataset_id: str, name: str, description: str, metadata: dict[str, Any]
    ) -> dict[str, Any]:
        self._counter += 1
        experiment: dict[str, Any] = {
            'id': f'exp-{self._counter}',
            'dataset_id': dataset_id,
            'name': name,
            'description': description,
            'metadata': metadata,
        }
        self.experiments[experiment['id']] = experiment
        return experiment

    def create_experiment_run(
        self,
        *,
        experiment_id: str,
        dataset_example_id: str,
        output: dict[str, Any],
        start_time: str,
        end_time: str,
        error: str | None = None,
    ) -> str:
        self._counter += 1
        run_id = f'exprun-{self._counter}'
        self.runs.append(
            {
                'id': run_id,
                'experiment_id': experiment_id,
                'dataset_example_id': dataset_example_id,
                'output': output,
                'error': error,
            }
        )
        return run_id

    def upsert_evaluation(self, **kwargs: Any) -> None:
        self.evaluations.append(kwargs)


def test_phoenix_dataset_builders_and_idempotent_sync(tmp_path: Path) -> None:
    """Builder-ы дают стабильные примеры, sync создаёт dataset и обновляет его без копий."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())

    pinch = build_dataset_payload(paths, 'pinchbench')
    assert pinch.name == dataset_name('pinchbench')
    assert len(pinch.inputs) == 3
    assert pinch.inputs[0]['task_id'] == 'task_a' or pinch.inputs[0]['task_id'] == 'task_sanity'
    assert 'prompt' in pinch.inputs[0]
    tau2 = build_dataset_payload(paths, 'tau2')
    assert len(tau2.inputs) == 3
    assert any(item['task_id'] == 'airline:a1' for item in tau2.inputs)
    gaia = build_dataset_payload(paths, 'gaia2')
    assert len(gaia.inputs) == 5
    assert gaia.inputs[0]['config'] == 'adaptability'

    client = _FakePhoenix()
    first = sync_datasets_to_phoenix(paths, client, only=['pinchbench', 'tau2', 'gaia2'], now=_NOW)
    assert [item['status'] for item in first] == ['ok', 'ok', 'ok']
    assert [item['action'] for item in first] == ['create', 'create', 'create']
    assert client.datasets['bench/pinchbench']['id'] == first[0]['dataset_id']
    assert (paths.reports / 'phoenix-datasets.json').is_file()
    second = sync_datasets_to_phoenix(paths, client, only=['pinchbench'], now=_NOW)
    assert second[0]['action'] == 'update'
    assert len(client.datasets) == 3
    assert len(client.examples[first[0]['dataset_id']]) == 3


def test_phoenix_experiment_sync_maps_tasks_and_evaluations_without_prompts(tmp_path: Path) -> None:
    """Прогон пересобирается в experiment с runs и CODE-оценками; prompt/output не отправляются."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())
    client = _FakePhoenix()
    sync_datasets_to_phoenix(paths, client, only=['pinchbench'], now=_NOW)
    source = tmp_path / 'run.jsonl'
    source.write_text(
        '\n'.join(
            json.dumps(row)
            for row in (
                {
                    'task_id': 'task_a',
                    'status': 'passed',
                    'score': 1.0,
                    'category': 'productivity',
                    'error': 'TOP_SECRET_ERROR',
                    'metadata': {'prompt': 'TOP_SECRET_PROMPT', 'output': 'TOP_SECRET_OUTPUT'},
                },
                {'task_id': 'task_b', 'status': 'failed', 'score': 0.5, 'category': 'research'},
                {'task_id': 'unknown-task', 'status': 'passed', 'score': 1.0},
            )
        )
        + '\n',
        encoding='utf-8',
    )
    record = import_run(paths, source, benchmark_id='pinchbench', name='exp-smoke', now=_NOW)

    results = sync_runs_to_experiments(paths, client, now=_NOW)

    assert results[0]['status'] == 'ok'
    assert results[0]['run_id'] == record.run_id
    assert results[0]['runs_created'] == 2
    assert results[0]['unmatched_tasks'] == ['unknown-task']
    assert len(client.experiments) == 1
    assert len(client.runs) == 2
    assert len(client.evaluations) == 4
    serialized = str(client.runs) + str(client.evaluations)
    assert 'TOP_SECRET' not in serialized
    assert client.runs[0]['output']['error_present'] is True
    # Повторная перегрузка заменяет эксперимент тем же именем, а не плодит копии.
    sync_runs_to_experiments(paths, client, now=_NOW)
    assert len(client.experiments) == 1
    assert (paths.reports / 'phoenix-experiments.json').is_file()


def test_native_adapter_runs_command_override_and_writes_canonical_run(tmp_path: Path) -> None:
    """Native-адаптер запускает wrapper, читает канонический JSONL и создаёт recorded run."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())
    script = tmp_path / 'fake_native.py'
    script.write_text(
        'import json, os, pathlib\n'
        'out = pathlib.Path(os.environ["BENCH_OUTPUT_JSONL"])\n'
        'rows = [\n'
        '  {"task_id": "task_a", "status": "passed", "score": 1.0, "category": "productivity", "latency_ms": 12},\n'
        '  {"task_id": "task_b", "status": "failed", "score": 0.25, "category": "research", "error": "nope"},\n'
        ']\n'
        'out.write_text("\\n".join(json.dumps(row) for row in rows) + "\\n", encoding="utf-8")\n'
        'print("BENCH_RUN_DIR=" + os.environ["BENCH_RUN_DIR"])\n',
        encoding='utf-8',
    )
    options = NativeRunOptions(
        benchmark_id='pinchbench',
        dataset_name='bench/pinchbench',
        dataset_id='ds-1',
        model='test-model',
        command_override=f'"{sys.executable}" "{script}"',
    )

    record = run_native_benchmark(paths, options, now=_NOW)

    assert record.manifest['status'] == 'recorded', record.manifest.get('error')
    assert record.manifest['adapter'] == 'PinchBench'
    assert record.manifest['dataset_id'] == 'ds-1'
    assert record.manifest['trial_count'] == 2
    assert [trial['status'] for trial in record.trials] == ['passed', 'failed']
    assert record.manifest['command_kind'] == 'override'
    assert (paths.run_dir(record.run_id) / 'native.log').is_file()


def test_native_adapter_reports_unavailable_runtime_as_error_run(tmp_path: Path) -> None:
    """Без официального CLI/команды создаётся error-run с подсказкой, без synthetic trials."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())
    options = NativeRunOptions(benchmark_id='gaia2', dataset_name='bench/gaia2')

    record = run_native_benchmark(paths, options, now=_NOW)

    assert record.manifest['status'] == 'error'
    assert 'gaia2-runner' in str(record.manifest.get('error'))
    assert record.trials == ()
    assert benchmark_id_from_dataset_name('bench/tau2') == 'tau2'


def test_analyst_answers_and_sanitizes_html_visualization(tmp_path: Path) -> None:
    """Аналитик отвечает по контексту; HTML-визуализация очищается от script/событий/внешних URL."""
    paths = BenchPaths.resolve(tmp_path / 'bench')
    _pull(paths, _FakeFetcher())
    source = tmp_path / 'run.jsonl'
    source.write_text(json.dumps({'task_id': 'task_a', 'status': 'passed', 'score': 1.0}) + '\n', encoding='utf-8')
    record = import_run(paths, source, benchmark_id='pinchbench', name='analyst-smoke', now=_NOW)
    context = build_run_context(paths, record.run_id)

    class _FakeModel:
        def __init__(self, answer: str) -> None:
            self.answer = answer
            self.calls: list[Any] = []

        def invoke(self, messages: Any) -> AIMessage:
            self.calls.append(messages)
            return AIMessage(content=self.answer)

    answered = ask_analyst('Почему упал прогон?', context, model=_FakeModel('Pass rate 100%, ошибок нет.'))
    assert answered['text'] == 'Pass rate 100%, ошибок нет.'
    assert answered['html'] == ''

    malicious = _FakeModel(
        '```html\n<!doctype html><html><head><script>alert(1)</script></head>'
        '<body><div onclick="evil()">ok</div><img src="https://evil.example/x.png"></body></html>\n```'
    )
    visual = ask_analyst('Сделай HTML-визуализацию прогона', context, model=malicious)
    html = visual['html']
    assert html
    assert '<script' not in html.lower()
    assert 'onclick' not in html.lower()
    assert 'https://evil.example' not in html
    assert 'Content-Security-Policy' in html
    assert '<!doctype html>' in html.lower()

    fragment = sanitize_bench_html('<div><h1>Chart</h1><a href="javascript:alert(1)">x</a></div>')
    assert '<html' in fragment.lower()
    assert 'javascript:' not in fragment.lower()

    tricky = sanitize_bench_html('<body><script src="a>b"></script><p>ok</p></body>')
    assert '<script' not in tricky.lower()
    assert 'a>b' not in tricky
    assert '<p>ok</p>' in tricky


def test_analyst_uses_configured_provider_and_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Аналитик читает BENCH_ANALYST_PROVIDER/MODEL и передаёт их в get_chat_model."""
    calls: dict[str, Any] = {}

    class _FakeModel:
        def invoke(self, messages: Any) -> AIMessage:
            calls['message_count'] = len(messages)
            return AIMessage(content='готово')

    def _fake_get_chat_model(provider: str | None = None, **kwargs: Any) -> _FakeModel:
        calls['provider'] = provider
        calls['kwargs'] = kwargs
        return _FakeModel()

    monkeypatch.setenv('BENCH_ANALYST_PROVIDER', 'server')
    monkeypatch.setenv('BENCH_ANALYST_MODEL', 'model-x')
    monkeypatch.setattr(models_module, 'get_chat_model', _fake_get_chat_model)

    result = ask_analyst('Кратко по прогону?', '{}')

    assert result == {'text': 'готово', 'html': ''}
    assert calls['provider'] == 'server'
    assert calls['kwargs'] == {'model': 'model-x'}
    assert calls['message_count'] == 2


def test_pinchbench_wrapper_selects_tasks_and_prepares_workspace(tmp_path: Path) -> None:
    """Wrapper PinchBench валидирует task_ids, копирует inline-fixture и пишет transcript."""
    tasks = [
        SimpleNamespace(task_id='task_sanity', category='productivity'),
        SimpleNamespace(
            task_id='task_files',
            category='skills',
            workspace_files=[{'path': 'input.txt', 'content': 'fixture'}],
        ),
    ]
    selected = _select_tasks(
        tasks,
        ['task_sanity'],
        task_ids=_split_task_ids('task_files, task_sanity'),
        limit=None,
    )
    assert [task.task_id for task in selected] == ['task_files', 'task_sanity']
    assert [task.task_id for task in _select_tasks(tasks, ['task_files'], task_ids=[], limit=1)] == ['task_files']
    with pytest.raises(ValueError, match='неизвестные task_id'):
        _select_tasks(tasks, [], task_ids=['missing'], limit=None)

    workspace = tmp_path / 'workspace'
    _prepare_workspace(tmp_path, workspace, selected[0])
    assert (workspace / 'input.txt').read_text(encoding='utf-8') == 'fixture'

    traversal = SimpleNamespace(workspace_files=[{'path': '../escape.txt', 'content': 'x'}])
    with pytest.raises(ValueError, match='вне workspace'):
        _prepare_workspace(tmp_path, workspace, traversal)
    assert not (tmp_path / 'escape.txt').exists()

    transcript, usage = _transcript_from_messages([HumanMessage(content='запрос'), AIMessage(content='ответ')])
    assert [entry['message']['role'] for entry in transcript] == ['user', 'assistant']
    assert transcript[1]['message']['content'][0]['text'] == 'ответ'
    assert usage['request_count'] == 1


def test_pinchbench_wrapper_v2_tool_stats_cost_and_timeout() -> None:
    """v2 считает tool errors/токены, стоимость по ценам и учитывает task timeout."""
    messages = [
        AIMessage(
            content='',
            tool_calls=[{'name': 'inspect_dataset', 'args': {'path': 'iris.csv'}, 'id': 'c1', 'type': 'tool_call'}],
            usage_metadata={'input_tokens': 100, 'output_tokens': 10, 'total_tokens': 110},
        ),
        ToolMessage(content='error', tool_call_id='c1', name='inspect_dataset', status='error'),
        AIMessage(
            content='готово',
            usage_metadata={'input_tokens': 50, 'output_tokens': 5, 'total_tokens': 55},
        ),
    ]
    stats = pinch_wrapper._collect_tool_stats(messages)
    transcript, usage = pinch_wrapper._transcript_from_messages(messages)

    assert stats == {'inspect_dataset': {'calls': 1, 'errors': 1}}
    assert usage == {'input_tokens': 150, 'output_tokens': 15, 'total_tokens': 165, 'request_count': 2}
    assert [entry['message']['role'] for entry in transcript] == ['assistant', 'toolResult', 'assistant']
    assert transcript[0]['message']['content'] == [
        {'type': 'toolCall', 'name': 'inspect_dataset', 'arguments': {'path': 'iris.csv'}, 'id': 'c1'}
    ]
    assert transcript[1]['message'] == {
        'role': 'toolResult',
        'content': [{'type': 'text', 'text': 'error'}],
        'toolCallId': 'c1',
        'toolName': 'inspect_dataset',
    }
    assert (
        pinch_wrapper._compute_cost(
            input_tokens=1_000_000,
            output_tokens=500_000,
            price_input_per_1m=2.0,
            price_output_per_1m=8.0,
        )
        == 6.0
    )
    assert (
        pinch_wrapper._compute_cost(
            input_tokens=1,
            output_tokens=1,
            price_input_per_1m=None,
            price_output_per_1m=None,
        )
        is None
    )

    task = SimpleNamespace(timeout_seconds=40)
    assert pinch_wrapper._task_timeout(task, pinch_wrapper.WrapperOptions(timeout_multiplier=1.5)) == 60.0
    assert pinch_wrapper._task_timeout(task, pinch_wrapper.WrapperOptions(task_timeout_sec=7.0)) == 7.0


def test_pinchbench_wrapper_v2_hybrid_grader_failure_and_row_metadata() -> None:
    """Ошибка LLM-судьи даёт status=error, а не passed; старый call_judge_api восстановлен."""
    original = object()

    class _FakeGrading:
        call_judge_api = original

        def __init__(self) -> None:
            self.seen_judge: Any = None

        def grade_task(self, **kwargs: Any) -> Any:
            del kwargs
            self.seen_judge = self.call_judge_api
            return SimpleNamespace(score=0.9, breakdown={'a': 0.9}, notes='LLM judge failed: timeout')

    fake = _FakeGrading()
    task = SimpleNamespace(task_id='t_hybrid', category='research', grading_type='hybrid')
    options = pinch_wrapper.WrapperOptions(provider='server', model='m', judge_provider='server', judge_model='j')

    grade, grading_error = pinch_wrapper._grade_task(
        task=task,
        payload_dir=Path(),
        workspace=Path(),
        transcript=[],
        lib_grading=fake,
        options=options,
    )
    row = pinch_wrapper._build_row(
        task=task,
        grade=grade,
        status='error' if grading_error else 'passed',
        latency_ms=12.5,
        error=grading_error,
        usage={'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12, 'request_count': 1},
        tool_stats={'query_dataset': {'calls': 1, 'errors': 0}},
        cost_usd=0.01,
        details={'workspace_mode': 'sandbox', 'judge_model': 'server:j'},
    )

    assert callable(fake.seen_judge)
    assert fake.seen_judge is not original
    assert fake.call_judge_api is original
    assert 'LLM judge failed' in grading_error
    assert row['status'] == 'error'
    assert row['passed'] is False
    assert row['metadata']['wrapper_version'] == '2'
    assert row['metadata']['tool_calls'] == {'query_dataset': {'calls': 1, 'errors': 0}}
    assert row['metadata']['workspace_mode'] == 'sandbox'
    assert row['metadata']['judge_model'] == 'server:j'
    assert row['cost_usd'] == 0.01


def test_pinchbench_wrapper_v2_local_task_uses_middleware_state_and_grades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local-ветка v2: handle.ainvoke, tool-статистика, usage и official grader без сети."""

    class _FakeHandle:
        async def ainvoke(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            assert prompt == 'сделай файл'
            assert kwargs['thread_id'].startswith('run1-t_local')
            return {
                'messages': [
                    AIMessage(
                        content='',
                        tool_calls=[{'name': 'write_file', 'args': {}, 'id': 'c1', 'type': 'tool_call'}],
                        usage_metadata={'input_tokens': 100, 'output_tokens': 10, 'total_tokens': 110},
                    ),
                    ToolMessage(content='ok', tool_call_id='c1', name='write_file', status='success'),
                    AIMessage(
                        content='готово',
                        usage_metadata={'input_tokens': 20, 'output_tokens': 5, 'total_tokens': 25},
                    ),
                ]
            }

    async def _fake_build(**kwargs: Any) -> _FakeHandle:
        assert kwargs['workspace_mode'] == 'local'
        assert kwargs['tools'] == ('web-sentinel',)
        return _FakeHandle()

    class _FakeGrading:
        def grade_task(self, **kwargs: Any) -> Any:
            assert kwargs['execution_result']['transcript']
            assert kwargs['execution_result']['workspace'].endswith('t_local')
            return SimpleNamespace(score=1.0, breakdown={'file_created': 1.0}, notes='')

    monkeypatch.setattr(pinch_wrapper, '_build_task_handle', _fake_build)
    task = SimpleNamespace(
        task_id='t_local',
        category='skills',
        grading_type='automated',
        prompt='сделай файл',
        timeout_seconds=30,
        workspace_files=[],
    )

    row, details = asyncio.run(
        pinch_wrapper._run_task(
            task=task,
            payload_dir=tmp_path,
            workspace_root=tmp_path / 'workspaces',
            options=pinch_wrapper.WrapperOptions(workspace_mode='local', provider='p', model='m'),
            lib_grading=_FakeGrading(),
            run_id='run1',
            sandbox_runtime=None,
            sandbox_config=None,
            model_factory=object,
            web_tools=('web-sentinel',),
        )
    )

    assert row['status'] == 'passed'
    assert row['passed'] is True
    assert row['score'] == 1.0
    assert row['metadata']['tool_calls'] == {'write_file': {'calls': 1, 'errors': 0}}
    assert row['metadata']['input_tokens'] == 120
    assert row['metadata']['request_count'] == 2
    assert details['workspace_mode'] == 'local'
    assert details['usage']['total_tokens'] == 135


def test_pinchbench_wrapper_v2_setup_error_writes_error_trials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступный sandbox даёт error-trials с причиной, а не пустой JSONL."""

    def _resolve_with_error(_options: Any) -> tuple[str, None, None, str]:
        return 'sandbox', None, None, 'sandbox недоступен: image missing'

    monkeypatch.setattr(pinch_wrapper, '_resolve_workspace_mode', _resolve_with_error)
    tasks = [
        SimpleNamespace(task_id='t1', category='cat', grading_type='automated'),
        SimpleNamespace(task_id='t2', category='cat', grading_type='hybrid'),
    ]
    output = tmp_path / 'out.jsonl'
    details_dir = tmp_path / 'details'

    code = asyncio.run(
        pinch_wrapper._run_selected(
            selected=tasks,
            payload_dir=tmp_path,
            workspace_root=tmp_path / 'workspaces',
            details_dir=details_dir,
            output_path=output,
            options=pinch_wrapper.WrapperOptions(workspace_mode='sandbox'),
            lib_grading=object(),
            run_id='run1',
        )
    )

    rows = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert code == 0
    assert [row['task_id'] for row in rows] == ['t1', 't2']
    assert all(row['status'] == 'error' for row in rows)
    assert all('image missing' in row['error'] for row in rows)
    assert (details_dir / 't1.json').is_file()


def test_pinchbench_wrapper_v2_prompt_delegates_docs_and_web() -> None:
    """Системный промпт wrapper-а называет async-воркеров и generic web-инструменты."""
    prompt = pinch_wrapper._system_prompt(
        workspace_mode='sandbox',
        workspace_dir='/workspace',
        has_workers=True,
        has_web=True,
    )
    no_web = pinch_wrapper._system_prompt(
        workspace_mode='local',
        workspace_dir='/',
        has_workers=False,
        has_web=False,
    )

    assert 'start_async_task' in prompt
    for agent_type in ('data_analyst', 'code_worker', 'doc_analyst', 'integration_worker'):
        assert agent_type in prompt
    assert 'task_doc_analyst' not in prompt
    assert 'task_data_analyst' not in prompt
    assert 'task_code_worker' not in prompt
    assert 'task_integration_worker' not in prompt
    assert 'web_search' in prompt
    assert 'fetch_page' in prompt
    assert '/workspace' in prompt
    assert 'data_analyst' not in no_web
    assert 'web_search' not in no_web


def test_pinchbench_wrapper_v2_runs_frontmatter_sessions_and_resets_thread() -> None:
    """Multi-session задача выполняет sessions по порядку; new_session меняет thread_id."""

    class _SessionHandle:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []
            self.threads: dict[str, list[Any]] = {}

        async def ainvoke(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            thread_id = str(kwargs['thread_id'])
            self.calls.append((prompt, thread_id))
            messages = self.threads.setdefault(thread_id, [])
            messages.extend([HumanMessage(content=prompt), AIMessage(content=f'answer:{prompt}')])
            return {'messages': list(messages)}

    handle = _SessionHandle()
    task = SimpleNamespace(
        task_id='task_second_brain',
        prompt='fallback prompt',
        frontmatter={
            'multi_session': True,
            'sessions': [
                {'id': 'store', 'prompt': 'remember rust'},
                {'id': 'conversation', 'prompt': 'what language?'},
                {'id': 'new_session', 'new_session': True, 'prompt': 'recall all'},
            ],
        },
    )

    messages = asyncio.run(
        pinch_wrapper._invoke_task_sessions(
            handle,
            task,
            conversation_id='conv-1',
            run_id='run-1',
            timeout_sec=30,
        )
    )

    assert [prompt for prompt, _ in handle.calls] == ['remember rust', 'what language?', 'recall all']
    assert handle.calls[0][1] == handle.calls[1][1] == 'conv-1'
    assert handle.calls[2][1] != 'conv-1'
    assert len(messages) == 6
    assert [getattr(message, 'content', '') for message in messages].count('answer:remember rust') == 1
