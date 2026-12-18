"""CLI локального benchmark-контура: `python -m devtools.bench <команда>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from devtools.bench.fetchers import HttpFetcher
from devtools.bench.native import NativeRunOptions, run_native_benchmark
from devtools.bench.paths import BenchPaths
from devtools.bench.phoenix_api import PhoenixRestClient
from devtools.bench.phoenix_datasets import sync_datasets_to_phoenix, sync_runs_to_experiments
from devtools.bench.phoenix_sink import sync_runs_to_phoenix
from devtools.bench.report import build_report
from devtools.bench.runs import BenchRunError, import_run
from devtools.bench.sources import pull_benchmarks, write_catalog

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['main']


def _parse_only(value: str | None) -> list[str] | None:
    if not value:
        return None
    items = [item.strip() for item in value.split(',') if item.strip()]
    return items or None


def _cmd_pull(paths: BenchPaths, args: argparse.Namespace) -> int:
    with HttpFetcher() as fetcher:
        manifests = pull_benchmarks(
            paths,
            ids=_parse_only(args.only),
            force=bool(args.force),
            fetcher=fetcher,
        )
    has_errors = False
    for item in manifests:
        status = str(item.get('status') or 'unknown')
        if status == 'error':
            has_errors = True
        count = item.get('task_count')
        print(f'{item.get("id")}: {status} tasks={count if count is not None else "n/a"} version={item.get("version")}')
        if item.get('reason'):
            print(f'  {item["reason"]}')
    artifacts = build_report(paths)
    print(f'UI: {artifacts.ui}')
    print(f'Report: {artifacts.markdown}')
    print(f'Statistics: {artifacts.statistics}')
    return 1 if has_errors else 0


def _cmd_catalog(paths: BenchPaths, _args: argparse.Namespace) -> int:
    paths.ensure()
    manifests = write_catalog(paths)
    print(json.dumps({'benchmarks': manifests}, ensure_ascii=False, indent=2))
    return 0


def _cmd_import_run(paths: BenchPaths, args: argparse.Namespace) -> int:
    try:
        record = import_run(
            paths,
            Path(args.file),
            benchmark_id=args.benchmark,
            name=args.name,
            agent=args.agent,
            model=args.model,
            harness=args.harness,
            version=args.version,
            notes=args.notes,
        )
    except BenchRunError as exc:
        print(f'[bench] импорт отклонён: {exc}', file=sys.stderr)
        return 2
    artifacts = build_report(paths)
    print(f'Run: {record.run_id} (trials={len(record.trials)})')
    print(f'UI: {artifacts.ui}')
    print(f'Report: {artifacts.markdown}')
    print(f'Statistics: {artifacts.statistics}')
    return 0


def _cmd_report(paths: BenchPaths, _args: argparse.Namespace) -> int:
    artifacts = build_report(paths)
    print(f'UI: {artifacts.ui}')
    print(f'Report: {artifacts.markdown}')
    print(f'Statistics: {artifacts.statistics}')
    return 0


def _cmd_phoenix_sync(paths: BenchPaths, args: argparse.Namespace) -> int:
    result = asyncio.run(sync_runs_to_phoenix(paths, run_ids=args.run or None))
    print(
        f'phoenix-sync: {result.status} spans={result.span_count} trials={result.trial_count} project={result.project or "—"}'
    )
    if result.reason:
        print(f'  reason: {result.reason}')
    return 2 if result.status == 'failed' else 0


def _cmd_run(paths: BenchPaths, args: argparse.Namespace) -> int:
    options = NativeRunOptions(
        benchmark_id=args.benchmark,
        dataset_name=args.dataset_name or '',
        dataset_id=args.dataset_id or '',
        model=args.model or '',
        provider=args.provider or '',
        agent=args.agent or 'sisyphus',
        harness=args.harness or 'deepagents',
        command_override=args.command or '',
        task_ids=tuple(item.strip() for item in (args.task_ids or '').split(',') if item.strip()),
        limit=args.limit,
        timeout_sec=args.timeout,
    )
    record = run_native_benchmark(paths, options)
    artifacts = build_report(paths)
    print(f'Run: {record.run_id} status={record.manifest.get("status")} trials={len(record.trials)}')
    if record.manifest.get('error'):
        print(f'  error: {record.manifest["error"]}')
    print(f'UI: {artifacts.ui}')
    return 0 if record.manifest.get('status') == 'recorded' else 2


def _cmd_phoenix_datasets(paths: BenchPaths, args: argparse.Namespace) -> int:
    with PhoenixRestClient.from_config() as client:
        results = sync_datasets_to_phoenix(
            paths,
            client,
            only=[item.strip() for item in args.only.split(',') if item.strip()] if args.only else None,
        )
    has_errors = False
    for item in results:
        status = str(item.get('status') or 'unknown')
        has_errors = has_errors or status != 'ok'
        if status == 'ok':
            print(
                f'{item.get("benchmark_id")}: {item.get("action")} dataset={item.get("dataset_id")} examples={item.get("example_count")}'
            )
        else:
            print(f'{item.get("benchmark_id")}: error {item.get("reason")}')
    return 1 if has_errors else 0


def _cmd_phoenix_experiments(paths: BenchPaths, args: argparse.Namespace) -> int:
    with PhoenixRestClient.from_config() as client:
        results = sync_runs_to_experiments(paths, client, run_ids=args.run or None)
    has_errors = False
    for item in results:
        status = str(item.get('status') or 'unknown')
        has_errors = has_errors or status != 'ok'
        if status == 'ok':
            print(
                f'run={item.get("run_id")} experiment={item.get("experiment_id")} '
                f'runs={item.get("runs_created")} unmatched={len(item.get("unmatched_tasks") or [])}'
            )
        else:
            print(f'run={item.get("run_id")} error {item.get("reason")}')
    return 1 if has_errors else 0


def _cmd_phoenix_import(paths: BenchPaths, args: argparse.Namespace) -> int:
    with PhoenixRestClient.from_config() as client:
        datasets = sync_datasets_to_phoenix(paths, client)
        experiments = sync_runs_to_experiments(paths, client, run_ids=args.run or None)
    code = 0
    for item in datasets:
        if item.get('status') == 'ok':
            print(f'{item.get("benchmark_id")}: dataset {item.get("dataset_id")} examples={item.get("example_count")}')
        else:
            code = 1
            print(f'{item.get("benchmark_id")}: dataset error {item.get("reason")}')
    for item in experiments:
        if item.get('status') == 'ok':
            print(f'{item.get("run_id")}: experiment {item.get("experiment_id")} runs={item.get("runs_created")}')
        else:
            code = 1
            print(f'{item.get("run_id")}: experiment error {item.get("reason")}')
    return code


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m devtools.bench',
        description='Локальный benchmark-контур: datasets, runs, отчёты, dev-UI и Phoenix OTLP-sink.',
    )
    parser.add_argument(
        '--home', type=Path, default=None, help='каталог локального хранилища (по умолчанию .bench в корне репо)'
    )
    sub = parser.add_subparsers(dest='command', required=True)

    pull = sub.add_parser('pull', help='скачать GAIA2, PinchBench, tau2; Hermes Bench остаётся blocked')
    pull.add_argument('--only', default=None, help='список id через запятую: gaia2,pinchbench,tau2,hermes_bench')
    pull.add_argument('--force', action='store_true', help='перекачать уже существующие наборы')
    pull.set_defaults(handler=_cmd_pull)

    catalog = sub.add_parser('catalog', help='показать манифесты локальных наборов')
    catalog.set_defaults(handler=_cmd_catalog)

    import_cmd = sub.add_parser('import-run', help='импортировать результаты прогона из JSON/JSONL')
    import_cmd.add_argument('file', help='JSON-объект с trials или JSONL')
    import_cmd.add_argument('--benchmark', default=None, help='id набора (по умолчанию из файла или custom)')
    import_cmd.add_argument('--name', default=None, help='человекочитаемое имя прогона')
    import_cmd.add_argument('--agent', default='')
    import_cmd.add_argument('--model', default='')
    import_cmd.add_argument('--harness', default='')
    import_cmd.add_argument('--version', default='')
    import_cmd.add_argument('--notes', default='')
    import_cmd.set_defaults(handler=_cmd_import_run)

    run = sub.add_parser('run', help='запустить native-адаптер бенчмарка')
    run.add_argument('benchmark', help='gaia2 | pinchbench | tau2')
    run.add_argument('--dataset-name', default='')
    run.add_argument('--dataset-id', default='')
    run.add_argument('--model', default='')
    run.add_argument('--provider', default='')
    run.add_argument('--agent', default='sisyphus')
    run.add_argument('--harness', default='deepagents')
    run.add_argument('--command', default='', help='wrapper-команда, пишущая канонический JSONL в {output}')
    run.add_argument('--task-ids', default='')
    run.add_argument('--limit', type=int, default=None)
    run.add_argument('--timeout', type=int, default=3600)
    run.set_defaults(handler=_cmd_run)

    pdatasets = sub.add_parser('phoenix-datasets', help='перегрузить локальные наборы в Phoenix datasets')
    pdatasets.add_argument('--only', default=None, help='gaia2,pinchbench,tau2')
    pdatasets.set_defaults(handler=_cmd_phoenix_datasets)

    pexperiments = sub.add_parser('phoenix-experiments', help='пересобрать Phoenix experiments для локальных прогонов')
    pexperiments.add_argument('--run', action='append', default=None)
    pexperiments.set_defaults(handler=_cmd_phoenix_experiments)

    pimport = sub.add_parser('phoenix-import', help='datasets + experiments из локальной папки в Phoenix')
    pimport.add_argument('--run', action='append', default=None)
    pimport.set_defaults(handler=_cmd_phoenix_import)

    report = sub.add_parser('report', help='пересобрать статистику, Markdown-отчёт и статический dev-UI')
    report.set_defaults(handler=_cmd_report)

    ui = sub.add_parser('ui', help='алиас report: статический dev-UI в .bench/reports/index.html')
    ui.set_defaults(handler=_cmd_report)

    sync = sub.add_parser('phoenix-sync', help='отправить локальные прогоны в Phoenix через OTLP')
    sync.add_argument('--run', action='append', default=None, help='id прогона (можно повторять); без флага — все')
    sync.set_defaults(handler=_cmd_phoenix_sync)
    return parser


def _dispatch(paths: BenchPaths, args: argparse.Namespace) -> int:
    handler: Any = args.handler
    return int(handler(paths, args))


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    paths = BenchPaths.resolve(args.home)
    try:
        return _dispatch(paths, args)
    except (ValueError, OSError) as exc:
        print(f'[bench] ошибка: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
