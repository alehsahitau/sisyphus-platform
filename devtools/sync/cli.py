"""CLI `python -m devtools.sync <команда>` для синка Sisyphus."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from devtools.sync import briefs, db_check, domain_trace, gates, source_sync
from devtools.sync.errors import SyncConfigError, SyncError
from devtools.sync.mirror import run_mirror
from devtools.sync.rules import SyncRules, load_rules
from devtools.sync.state import SyncState, load_state, save_state, state_summary, state_with_date

if TYPE_CHECKING:
    from collections.abc import Sequence

_DEFAULT_ROOT = Path(__file__).resolve().parents[2]


def _common_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument('--rules', help='путь к sync_rules.toml (по умолчанию devtools/sync/sync_rules.toml)')
    parent.add_argument('--state', help='путь к sync_state.toml (по умолчанию из правил)')
    return parent


def _load_context(args: argparse.Namespace, root: Path) -> tuple[SyncRules, SyncState, Path]:
    rules_raw = args.rules or str(root / 'devtools' / 'sync' / 'sync_rules.toml')
    rules_path = Path(rules_raw)
    if not rules_path.is_absolute():
        rules_path = (Path.cwd() / rules_path).resolve()
    rules = load_rules(root, rules_path)
    state_raw = args.state or str(rules.state_path)
    state_path = Path(state_raw)
    if not state_path.is_absolute():
        state_path = (root / state_path).resolve()
    state = load_state(state_path)
    return rules, state, state_path


def _write_json(data: object, out: str | None) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    if out:
        Path(out).write_text(payload, encoding='utf-8', newline='\n')
    else:
        print(payload, end='')


def _cmd_status(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    report = source_sync.collect_status(
        rules,
        state,
        source_repo=Path(args.source_repo) if args.source_repo else None,
        no_remote=args.no_remote,
    )
    if args.json:
        _write_json(report, args.out)
    else:
        text = source_sync.render_status(report)
        if args.out:
            Path(args.out).write_text(text + '\n', encoding='utf-8', newline='\n')
        else:
            print(text)
    if args.check:
        worktree = report.get('worktree')
        if not isinstance(worktree, dict):
            raise SyncError('status: в отчёте отсутствует worktree')
        if (
            report.get('needs_sync')
            or worktree.get('substantive')
            or worktree.get('untracked')
            or report.get('blockers')
        ):
            return 1
    return 0


def _cmd_plan(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    plan = source_sync.collect_plan(
        rules,
        state,
        platform_root=Path(args.platform_repo) if args.platform_repo else root,
        source_repo=Path(args.source_repo) if args.source_repo else None,
        local_ref=args.local_ref,
        remote_ref=args.remote_ref,
        base_local=args.base_local,
        base_remote=args.base_remote,
        no_remote=args.no_remote,
    )
    if args.briefs_dir:
        briefs.render_briefs(rules, state, Path(args.briefs_dir))
    if args.json:
        _write_json(plan, args.out)
    else:
        text = source_sync.render_plan_markdown(plan)
        if args.out:
            Path(args.out).write_text(text + '\n', encoding='utf-8', newline='\n')
        else:
            print(text)
    blockers = plan.get('blockers')
    return 1 if isinstance(blockers, list) and blockers else 0


def _cmd_snapshot(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    out = source_sync.snapshot_refs(
        rules,
        state,
        out_dir=Path(args.out),
        refs=args.ref or None,
        source_repo=Path(args.source_repo) if args.source_repo else None,
        base=args.base,
    )
    if args.briefs:
        briefs.render_briefs(rules, state, out / 'briefs')
    print(f'снимки готовы: {out}')
    return 0


def _cmd_briefs(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    written = briefs.render_briefs(rules, state, Path(args.out))
    print(f'брифы готовы: {Path(args.out).resolve()} ({len(written)} файлов)')
    return 0


def _cmd_late_commits(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    report = source_sync.collect_late_commits(
        rules,
        state,
        source_repo=Path(args.source_repo) if args.source_repo else None,
        refs=tuple(args.ref or ()),
    )
    if args.json:
        _write_json(report, args.out)
    else:
        text = source_sync.render_late_commits(report)
        if args.out:
            Path(args.out).write_text(text + '\n', encoding='utf-8', newline='\n')
        else:
            print(text)
    return 1 if args.check and report.get('late_commits') else 0


def _cmd_verify(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    report = source_sync.verify_sync(
        rules,
        state,
        platform_root=Path(args.platform_repo) if args.platform_repo else root,
        base=args.base,
        rev=args.rev,
    )
    if args.json:
        _write_json(report, args.out)
    else:
        lines = [
            (
                f'verify: {report["base"]}..{report["rev"]} paths={report["changed_paths"]} '
                f'errors={report["errors"]} warnings={report["warnings"]}'
            ),
        ]
        findings = report.get('findings')
        if isinstance(findings, list):
            for item in findings:
                if isinstance(item, dict):
                    loc = f'{item["path"]}:{item["line"]}' if item.get('line') else str(item['path'])
                    lines.append(f'{loc}: [{item["severity"]}:{item["rule"]}] {item["message"]}')
        text = '\n'.join(lines)
        if args.out:
            Path(args.out).write_text(text + '\n', encoding='utf-8', newline='\n')
        else:
            print(text)
    errors = report.get('errors', 0)
    return 1 if isinstance(errors, int) and errors > 0 else 0


def _cmd_record(args: argparse.Namespace, root: Path) -> int:
    _rules, state, state_path = _load_context(args, root)
    updated = state_with_date(
        state,
        source_common_base_commit=args.source_common_base or state.source_common_base_commit,
        source_local_commit=args.source_local or state.source_local_commit,
        source_remote_commit=args.source_remote or state.source_remote_commit,
        platform_previous_commit=args.platform_previous or state.platform_previous_commit,
        platform_synced_commit=args.platform_synced or state.platform_synced_commit,
        platform_mirror_commit=args.mirror_commit or state.platform_mirror_commit,
    )
    if args.date:
        updated = SyncState(
            updated_at=args.date,
            source_common_base_commit=updated.source_common_base_commit,
            source_local_commit=updated.source_local_commit,
            source_remote_commit=updated.source_remote_commit,
            platform_previous_commit=updated.platform_previous_commit,
            platform_synced_commit=updated.platform_synced_commit,
            platform_mirror_commit=updated.platform_mirror_commit,
        )
    save_state(state_path, updated)
    print(state_summary(updated))
    print(f'state записан: {state_path}')
    return 0


def _cmd_mirror(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    result = run_mirror(
        rules,
        state,
        platform_repo=Path(args.platform_repo) if args.platform_repo else root,
        mirror_repo=Path(args.mirror_repo) if args.mirror_repo else None,
        remote_url=args.remote_url,
        branch=args.branch,
        base=args.base,
        dry_run=args.dry_run,
        no_push=args.no_push,
        no_remote=args.no_remote,
        allow_dirty=args.allow_dirty,
    )
    if args.json:
        _write_json(result.as_dict(), None)
    else:
        print(result.render())
    return 0


def _cmd_domain_trace(args: argparse.Namespace, root: Path) -> int:
    forwarded: list[str] = []
    if args.rules:
        forwarded.extend(('--rules', args.rules))
    if args.check:
        forwarded.append('--check')
    if args.base:
        forwarded.extend(('--base', args.base))
    if args.rev:
        forwarded.extend(('--rev', args.rev))
    if args.json:
        forwarded.append('--json')
    return domain_trace.main(forwarded, repo_root=root)


def _cmd_db_check(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    platform_root = Path(args.platform_repo) if args.platform_repo else root
    sources: list[db_check.TextSource] = []
    if args.source_dir:
        for raw in args.source_dir:
            path = Path(raw)
            if not path.is_dir():
                raise SyncConfigError(f'Не найден каталог снимка: {path}')
            sources.append(db_check.DirTextSource(path, label=f'snapshot:{path.name}'))
    if args.ref or not args.source_dir:
        repo = Path(args.source_repo) if args.source_repo else rules.source_repo_path
        refs = list(args.ref) if args.ref else [state.source_local_commit, state.source_remote_commit]
        for ref in dict.fromkeys(refs):
            sources.append(db_check.resolve_git_source(repo, ref))
    report = db_check.check_sources(
        platform_root=platform_root,
        sources=sources,
        is_excluded=rules.excluded_for,
    )
    if args.json:
        _write_json(report.as_dict(), args.out)
    else:
        lines = [
            f'db-check: {", ".join(report.source_labels)}',
            f'stats: {json.dumps(report.stats, ensure_ascii=False)}',
        ]
        lines.extend(item.render() for item in report.findings)
        if report.platform_only_zones:
            lines.append(f'platform-only zones: {", ".join(report.platform_only_zones)}')
        text = '\n'.join(lines)
        if args.out:
            Path(args.out).write_text(text + '\n', encoding='utf-8', newline='\n')
        else:
            print(text)
    if args.check and report.errors:
        return 1
    return 0


def _cmd_gates(args: argparse.Namespace, root: Path) -> int:
    rules, state, _ = _load_context(args, root)
    paths: tuple[str, ...]
    base_label = ''
    if args.paths:
        paths = tuple(args.paths)
    else:
        base_ref = args.base or state.platform_synced_commit
        paths = gates.collect_changed_paths(rules.repo_root, base_ref)
        base_label = base_ref[:12]
    plan = gates.plan_for_paths(paths, rules, base_label=base_label)
    if not args.run:
        if args.json:
            _write_json(plan.as_dict(), args.out)
        else:
            text = plan.render()
            if args.out:
                Path(args.out).write_text(text + '\n', encoding='utf-8', newline='\n')
            else:
                print(text)
        return 0
    results = gates.run_plan(
        plan,
        include_final=bool(args.include_final),
        allow_requires=bool(args.run_requires),
        cwd=root,
    )
    if args.json:
        _write_json({'plan': plan.as_dict(), 'results': [item.as_dict() for item in results]}, args.out)
    else:
        print(plan.render())
        print('\nРезультаты:')
        for item in results:
            suffix = f' ({item.skipped_reason})' if item.skipped_reason else ''
            print(f'- {item.name}: {item.status}{suffix}')
            if item.status in {'failed', 'error'} and item.output_tail:
                print(item.output_tail)
    return 1 if any(item.status in {'failed', 'error'} for item in results) else 0


def _build_parser() -> argparse.ArgumentParser:  # noqa: PLR0915 - линейное описание CLI-команд
    common = _common_parent()
    parser = argparse.ArgumentParser(
        prog='devtools.sync', description='Инструменты синка Sisyphus -> sisyphus-platform'
    )
    sub = parser.add_subparsers(dest='command', required=True)

    status = sub.add_parser('status', parents=[common], help='состояние источника относительно sync_state')
    status.add_argument('--source-repo')
    status.add_argument('--no-remote', action='store_true')
    status.add_argument('--json', action='store_true')
    status.add_argument('--out')
    status.add_argument('--check', action='store_true')
    status.set_defaults(handler=_cmd_status)

    plan = sub.add_parser('plan', parents=[common], help='план переноса: файлы, кластеры, исключения, блокеры')
    plan.add_argument('--source-repo')
    plan.add_argument('--platform-repo')
    plan.add_argument('--local-ref', default='HEAD')
    plan.add_argument('--remote-ref')
    plan.add_argument('--base-local')
    plan.add_argument('--base-remote')
    plan.add_argument('--no-remote', action='store_true')
    plan.add_argument('--briefs-dir')
    plan.add_argument('--json', action='store_true')
    plan.add_argument('--out')
    plan.set_defaults(handler=_cmd_plan)

    snapshot = sub.add_parser(
        'snapshot', parents=[common], help='read-only снимки refs, diff и manifest вне репозитория'
    )
    snapshot.add_argument('--source-repo')
    snapshot.add_argument('--ref', action='append')
    snapshot.add_argument('--base')
    snapshot.add_argument('--out', required=True)
    snapshot.add_argument('--briefs', action='store_true')
    snapshot.set_defaults(handler=_cmd_snapshot)

    briefs_parser = sub.add_parser('briefs', parents=[common], help='сгенерировать брифы worker/reviewer/кластеров')
    briefs_parser.add_argument('--out', required=True)
    briefs_parser.set_defaults(handler=_cmd_briefs)

    late_parser = sub.add_parser(
        'late-commits', parents=[common], help='новые коммиты в ветках источника относительно sync_state'
    )
    late_parser.add_argument('--source-repo')
    late_parser.add_argument('--ref', action='append')
    late_parser.add_argument('--json', action='store_true')
    late_parser.add_argument('--out')
    late_parser.add_argument('--check', action='store_true')
    late_parser.set_defaults(handler=_cmd_late_commits)

    verify = sub.add_parser('verify', parents=[common], help='проверить дерево, diff-check, лексику и гейты')
    verify.add_argument('--platform-repo')
    verify.add_argument('--base')
    verify.add_argument('--rev', default='HEAD')
    verify.add_argument('--json', action='store_true')
    verify.add_argument('--out')
    verify.set_defaults(handler=_cmd_verify)

    record = sub.add_parser('record', parents=[common], help='обновить sync_state после зелёных гейтов и push')
    record.add_argument('--source-common-base')
    record.add_argument('--source-local')
    record.add_argument('--source-remote')
    record.add_argument('--platform-previous')
    record.add_argument('--platform-synced')
    record.add_argument('--mirror-commit')
    record.add_argument('--date')
    record.set_defaults(handler=_cmd_record)

    mirror = sub.add_parser('mirror', parents=[common], help='синхронизировать detailed-репозиторий в push-зеркало')
    mirror.add_argument('--platform-repo')
    mirror.add_argument('--mirror-repo')
    mirror.add_argument('--remote-url')
    mirror.add_argument('--branch')
    mirror.add_argument('--base')
    mirror.add_argument('--dry-run', action='store_true')
    mirror.add_argument('--no-push', action='store_true')
    mirror.add_argument('--no-remote', action='store_true')
    mirror.add_argument('--allow-dirty', action='store_true')
    mirror.add_argument('--json', action='store_true')
    mirror.set_defaults(handler=_cmd_mirror)

    trace = sub.add_parser('domain-trace', parents=[common], help='скан предметной лексики и мёртвых UI-токенов')
    trace.add_argument('--check', action='store_true')
    trace.add_argument('--base')
    trace.add_argument('--rev', default='HEAD')
    trace.add_argument('--json', action='store_true')
    trace.set_defaults(handler=_cmd_domain_trace)

    db_parser = sub.add_parser('db-check', parents=[common], help='сверка SQL источника с каталогом/схемой платформы')
    db_parser.add_argument('--source-repo')
    db_parser.add_argument('--source-dir', action='append')
    db_parser.add_argument('--ref', action='append')
    db_parser.add_argument('--platform-repo')
    db_parser.add_argument('--json', action='store_true')
    db_parser.add_argument('--out')
    db_parser.add_argument('--check', action='store_true')
    db_parser.set_defaults(handler=_cmd_db_check)

    gates_parser = sub.add_parser('gates', parents=[common], help='план затронутых гейтов и опциональный запуск')
    gates_parser.add_argument('--base')
    gates_parser.add_argument('--paths', nargs='+')
    gates_parser.add_argument('--json', action='store_true')
    gates_parser.add_argument('--out')
    gates_parser.add_argument('--run', action='store_true')
    gates_parser.add_argument('--run-requires', action='store_true')
    gates_parser.add_argument('--include-final', action='store_true')
    gates_parser.set_defaults(handler=_cmd_gates)
    return parser


def main(argv: Sequence[str] | None = None, *, repo_root: Path | None = None) -> int:
    """Точка входа CLI; коды 0 — успех, 1 — проверка/синк, 2 — конфигурация."""
    root = (repo_root or _DEFAULT_ROOT).resolve()
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
        handler = args.handler
        return int(handler(args, root))
    except SyncConfigError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 2
    except SyncError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
