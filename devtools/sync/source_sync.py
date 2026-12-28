"""Команды состояния, планирования, снимков и проверки синка Sisyphus."""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from devtools.sync import domain_trace, gates, integrity
from devtools.sync.errors import GitError, SyncConfigError
from devtools.sync.gitutil import (
    diff_check,
    diff_name_only,
    diff_name_status,
    git_archive_bytes,
    git_diff_bytes,
    git_output,
    log_subjects,
    ls_remote_head,
    object_exists,
    rev_parse,
    working_tree_state,
)
from devtools.sync.models import Finding
from devtools.sync.state import SyncState, state_summary

if TYPE_CHECKING:
    from collections.abc import Sequence

    from devtools.sync.rules import SyncRules

__all__ = [
    'collect_late_commits',
    'collect_plan',
    'collect_status',
    'render_late_commits',
    'render_plan_markdown',
    'render_status',
    'snapshot_refs',
    'verify_sync',
]


def _source_repo(rules: SyncRules, override: Path | None) -> Path:
    return (override or rules.source_repo_path).resolve()


def _pending_commits(repo: Path, base: str, current: str, *, label: str) -> tuple[list[str], list[str]]:
    if base == current:
        return [], []
    if not object_exists(repo, base):
        return [], [f'{label}: базовый объект {base[:12]} отсутствует локально']
    if not object_exists(repo, current):
        return [f'{base[:12]}..{current[:12]} (объект текущего ref не загружен локально)'], []
    return list(log_subjects(repo, base, current)), []


def collect_status(
    rules: SyncRules,
    state: SyncState,
    *,
    source_repo: Path | None = None,
    no_remote: bool = False,
) -> dict[str, object]:
    """Собрать состояние источника относительно sync_state."""
    repo = _source_repo(rules, source_repo)
    if not repo.is_dir():
        raise SyncConfigError(f'Не найден исходный репозиторий: {repo}')
    head = rev_parse(repo, 'HEAD')
    branch = git_output(repo, ['branch', '--show-current']).strip()
    tree = working_tree_state(repo)
    warnings: list[str] = []
    blockers: list[str] = []
    if branch != rules.source_branch:
        warnings.append(f'ветка источника {branch!r} не совпадает с rules.source.branch={rules.source_branch!r}')
    if tree.eol_only:
        warnings.append(f'CRLF-шум в {len(tree.eol_only)} файлах источника (игнорируется)')
    if tree.substantive or tree.untracked:
        blockers.append('у источника есть незакоммиченные содержательные изменения/untracked')
    local_commits, local_errors = _pending_commits(repo, state.source_local_commit, head, label='source-local')
    blockers.extend(local_errors)
    remote_head: str | None = None
    remote_commits: list[str] = []
    if not no_remote:
        try:
            remote_head = ls_remote_head(rules.source_origin_url, rules.source_branch)
        except GitError as exc:
            warnings.append(f'remote источника недоступен: {type(exc).__name__}')
        if remote_head is not None and remote_head != state.source_remote_commit:
            commits, errors = _pending_commits(
                repo,
                state.source_remote_commit,
                remote_head,
                label='source-remote',
            )
            remote_commits = commits
            blockers.extend(errors)
    pending = bool(local_commits or remote_commits)
    return {
        'source_repo': str(repo),
        'source_branch': branch,
        'source_branch_expected': rules.source_branch,
        'source_head': head,
        'source_remote_head': remote_head,
        'worktree': {
            'clean': tree.clean,
            'substantive': list(tree.substantive),
            'eol_only': list(tree.eol_only),
            'untracked': list(tree.untracked),
        },
        'recorded': asdict(state),
        'pending': {
            'local_commits': local_commits,
            'remote_commits': remote_commits,
            'has_changes': pending,
        },
        'warnings': warnings,
        'blockers': blockers,
        'needs_sync': pending,
    }


def render_status(report: dict[str, object]) -> str:
    """Человекочитаемый статус."""
    worktree = cast('dict[str, Any]', report.get('worktree', {}))
    pending = cast('dict[str, Any]', report.get('pending', {}))
    recorded = cast('dict[str, Any]', report.get('recorded', {}))
    lines = [
        f'Source: {report["source_repo"]}',
        f'  branch: {report["source_branch"]} (ожидается {report["source_branch_expected"]})',
        f'  head: {str(report["source_head"])[:12]}  remote: {str(report["source_remote_head"] or "—")[:12]}',
        (
            f'  worktree clean={worktree["clean"]} substantive={len(worktree["substantive"])} '
            f'eol_only={len(worktree["eol_only"])} untracked={len(worktree["untracked"])}'
        ),
        f'  записано: local={str(recorded["source_local_commit"])[:12]} remote={str(recorded["source_remote_commit"])[:12]}',
        f'  новые коммиты: local={len(pending["local_commits"])} remote={len(pending["remote_commits"])}',
    ]
    for label, key in (('local', 'local_commits'), ('remote', 'remote_commits')):
        items = pending.get(key)
        if isinstance(items, list):
            lines.extend(f'    [{label}] {item}' for item in items)
    warnings = report.get('warnings')
    if isinstance(warnings, list):
        lines.extend(f'  warning: {item}' for item in warnings)
    blockers = report.get('blockers')
    if isinstance(blockers, list):
        lines.extend(f'  blocker: {item}' for item in blockers)
    return '\n'.join(lines)


def _line_delta(
    repo: Path,
    base: str,
    current: str,
    *,
    label: str,
) -> tuple[list[str], set[str], set[str], dict[str, set[str]], list[str]]:
    blockers: list[str] = []
    if base == current:
        return [], set(), set(), {}, blockers
    if not object_exists(repo, base):
        blockers.append(f'{label}: базовый объект {base[:12]} отсутствует локально')
        return [], set(), set(), {}, blockers
    if not object_exists(repo, current):
        blockers.append(f'{label}: объект {current[:12]} отсутствует локально')
        return [], set(), set(), {}, blockers
    commits = list(log_subjects(repo, base, current))
    normal = set(diff_name_only(repo, base, current))
    no_eol = set(diff_name_only(repo, base, current, ignore_eol=True))
    eol_noise = normal - no_eol
    statuses_raw = diff_name_status(repo, base, current)
    status_map: dict[str, set[str]] = {}
    for path, status in statuses_raw.items():
        if path in no_eol:
            status_map.setdefault(path, set()).add(status)
    return commits, no_eol, eol_noise, status_map, blockers


def collect_late_commits(
    rules: SyncRules,
    state: SyncState,
    *,
    source_repo: Path | None = None,
    refs: Sequence[str] = (),
) -> dict[str, object]:
    """Найти коммиты в ветках источника, ещё не вошедшие в синхронизированный срез.

    `git cherry` отсекает patch-эквиваленты уже перенесённых коммитов, поэтому
    после rebase/переноса остаются только действительно новые изменения.
    """
    repo = _source_repo(rules, source_repo)
    if not repo.is_dir():
        raise SyncConfigError(f'Не найден исходный репозиторий: {repo}')
    synced = state.source_local_commit
    if not object_exists(repo, synced):
        raise SyncConfigError(f'Синхронизированный коммит {synced[:12]} отсутствует в источнике')
    targets = tuple(refs) if refs else (rules.source_branch, *rules.source_watch_branches)
    branches: list[dict[str, object]] = []
    warnings: list[str] = []
    total = 0
    for ref in dict.fromkeys(targets):
        try:
            tip = rev_parse(repo, ref)
        except GitError:
            warnings.append(f'{ref}: ref не найден в источнике')
            continue
        cherry = git_output(repo, ['cherry', synced, tip])
        shas = [line.removeprefix('+ ').strip() for line in cherry.splitlines() if line.startswith('+ ')]
        commits: list[dict[str, object]] = []
        for sha in shas:
            raw = git_output(repo, ['show', '-s', '--format=%H%x00%aI%x00%s', sha]).rstrip('\n')
            try:
                commit_sha, commit_date, subject = raw.split('\x00', 2)
            except ValueError:
                continue
            files = git_output(repo, ['diff-tree', '--no-commit-id', '--name-only', '-r', sha]).splitlines()
            commits.append(
                {
                    'sha': commit_sha,
                    'date': commit_date,
                    'subject': subject,
                    'files': len(files),
                    'paths_preview': [item for item in files[:8] if item],
                }
            )
        branches.append({'ref': ref, 'tip': tip, 'commits': commits})
        total += len(commits)
    return {
        'source_repo': str(repo),
        'synced_source_commit': synced,
        'branches': branches,
        'commits_total': total,
        'late_commits': total > 0,
        'warnings': warnings,
    }


def render_late_commits(report: dict[str, object]) -> str:
    """Человекочитаемый отчёт о поздних коммитах веток источника."""
    header = (
        f'late-commits: source={report["source_repo"]} '
        f'synced={str(report["synced_source_commit"])[:12]} '
        f'new={report["commits_total"]}'
    )
    lines = [header]
    branches = report.get('branches')
    if isinstance(branches, list):
        for branch in branches:
            if not isinstance(branch, dict):
                continue
            commits = branch.get('commits')
            count = len(commits) if isinstance(commits, list) else 0
            lines.append(f'## {branch["ref"]} @ {str(branch["tip"])[:12]} ({count})')
            if not isinstance(commits, list):
                continue
            for item in commits:
                if isinstance(item, dict):
                    lines.append(f'- {str(item["sha"])[:12]} {item["subject"]} ({item["date"]}, files={item["files"]})')
    warnings = report.get('warnings')
    if isinstance(warnings, list):
        lines.extend(f'[warn] {item}' for item in warnings)
    return '\n'.join(lines)


def collect_plan(  # noqa: C901, PLR0913, PLR0915 - линейное планирование по двум refs
    rules: SyncRules,
    state: SyncState,
    *,
    platform_root: Path | None = None,
    source_repo: Path | None = None,
    local_ref: str = 'HEAD',
    remote_ref: str | None = None,
    base_local: str | None = None,
    base_remote: str | None = None,
    no_remote: bool = False,
) -> dict[str, object]:
    """Спланировать перенос изменений источника относительно state."""
    platform = (platform_root or rules.repo_root).resolve()
    repo = _source_repo(rules, source_repo)
    if not repo.is_dir():
        raise SyncConfigError(f'Не найден исходный репозиторий: {repo}')
    local_current = rev_parse(repo, local_ref)
    local_base = base_local or state.source_local_commit
    remote_base = base_remote or state.source_remote_commit
    remote_current: str | None = None
    remote_note = ''
    blockers: list[str] = []
    warnings: list[str] = []

    if remote_ref is not None:
        try:
            remote_current = rev_parse(repo, remote_ref)
        except GitError as exc:
            blockers.append(f'remote-ref {remote_ref!r} не найден в локальном источнике: {type(exc).__name__}')
    elif not no_remote:
        try:
            remote_current = ls_remote_head(rules.source_origin_url, rules.source_branch)
        except GitError as exc:
            warnings.append(f'remote источника недоступен: {type(exc).__name__}')
    if remote_current is None and remote_ref is None:
        remote_current = remote_base
        remote_note = 'remote не изменён или недоступен; взята записанная remote-отсечка'

    local_commits, local_files, local_eol, local_statuses, local_blockers = _line_delta(
        repo, local_base, local_current, label='source-local'
    )
    blockers.extend(local_blockers)
    remote_commits: list[str] = []
    remote_files: set[str] = set()
    remote_eol: set[str] = set()
    remote_statuses: dict[str, set[str]] = {}
    if remote_current is not None and remote_current != remote_base:
        remote_commits, remote_files, remote_eol, remote_statuses, remote_blockers = _line_delta(
            repo, remote_base, remote_current, label='source-remote'
        )
        blockers.extend(remote_blockers)

    files = local_files | remote_files
    eol_noise = sorted(local_eol | remote_eol)
    merged_statuses: dict[str, set[str]] = {}
    for path in files:
        merged_statuses[path] = set(local_statuses.get(path, set())) | set(remote_statuses.get(path, set()))

    entries: list[dict[str, object]] = []
    counts = {'port': 0, 'new': 0, 'delete': 0, 'excluded': 0}
    by_cluster: dict[str, int] = {}
    for path in sorted(files):
        excluded = rules.excluded_for(path)
        if excluded is not None:
            category = 'excluded'
            entry: dict[str, object] = {
                'path': path,
                'category': category,
                'reason': f'{excluded.pattern}: {excluded.reason}',
                'statuses': sorted(merged_statuses.get(path, set())),
            }
            entries.append(entry)
            counts['excluded'] = counts.get('excluded', 0) + 1
            continue
        statuses = merged_statuses.get(path, set())
        platform_path_exists = (platform / path).exists()
        if statuses and all(status.startswith('D') for status in statuses):
            category = 'delete'
        else:
            category = 'port' if platform_path_exists else 'new'
        cluster = rules.cluster_for(path) or rules.default_cluster_rule()
        notes = rules.adaptation_notes_for(path)
        entry: dict[str, object] = {
            'path': path,
            'category': category,
            'cluster': cluster.key,
            'statuses': sorted(statuses),
            'notes': list(notes),
        }
        entries.append(entry)
        counts[category] = counts.get(category, 0) + 1
        by_cluster[cluster.key] = by_cluster.get(cluster.key, 0) + 1

    return {
        'source_repo': str(repo),
        'platform_repo': str(platform),
        'state': asdict(state),
        'local': {
            'base': local_base,
            'current': local_current,
            'commits': local_commits,
            'files': len(local_files),
        },
        'remote': {
            'base': remote_base,
            'current': remote_current,
            'commits': remote_commits,
            'files': len(remote_files),
            'note': remote_note,
        },
        'eol_noise': eol_noise,
        'entries': entries,
        'counts': counts,
        'by_cluster': by_cluster,
        'warnings': warnings,
        'blockers': blockers,
    }


def render_plan_markdown(plan: dict[str, object]) -> str:
    """Markdown-представление плана синка."""
    local = cast('dict[str, Any]', plan.get('local', {}))
    remote = cast('dict[str, Any]', plan.get('remote', {}))
    counts = cast('dict[str, Any]', plan.get('counts', {}))
    by_cluster = cast('dict[str, Any]', plan.get('by_cluster', {}))
    entries = cast('list[Any]', plan.get('entries', []))
    eol_noise = cast('list[Any]', plan.get('eol_noise', []))
    lines = [
        f'# План синка: {Path(str(plan["source_repo"])).name} -> {Path(str(plan["platform_repo"])).name}',
        '',
        f'- local: `{str(local["base"])[:12]}..{str(local["current"])[:12]}` коммитов {len(local["commits"])}',
        f'- remote: `{str(remote["base"])[:12]}..{str(remote["current"])[:12]}` коммитов {len(remote["commits"])}',
        (
            f'- файлов к переносу: {counts.get("port", 0) + counts.get("new", 0) + counts.get("delete", 0)} '
            f'(port={counts.get("port", 0)}, new={counts.get("new", 0)}, delete={counts.get("delete", 0)}), '
            f'excluded={counts.get("excluded", 0)}, eol_noise={len(eol_noise)}'
        ),
        f'- кластеры: {", ".join(f"{key}={value}" for key, value in sorted(by_cluster.items())) or "—"}',
    ]
    blockers = cast('list[Any]', plan.get('blockers', []))
    if blockers:
        lines.extend(('', '## Блокеры', *[f'- {item}' for item in blockers]))
    warnings = cast('list[Any]', plan.get('warnings', []))
    if warnings:
        lines.extend(('', '## Предупреждения', *[f'- {item}' for item in warnings]))
    if entries:
        lines.extend(('', '## Файлы'))
        for item in entries:
            if not isinstance(item, dict):
                continue
            details: list[str] = []
            if 'cluster' in item:
                details.append(f'cluster={item["cluster"]}')
            if item.get('reason'):
                details.append(str(item['reason']))
            if item.get('notes'):
                raw_notes = item['notes']
                if isinstance(raw_notes, list):
                    details.extend(str(note) for note in raw_notes)
            suffix = f' — {"; ".join(details)}' if details else ''
            lines.append(f'- `{item["path"]}` [{item["category"]}]{suffix}')
    return '\n'.join(lines)


def _extract_archive(repo: Path, ref: str, target: Path) -> None:
    data = git_archive_bytes(repo, ref)
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
        archive.extractall(path=target, filter='data')


def snapshot_refs(
    rules: SyncRules,
    state: SyncState,
    *,
    out_dir: Path,
    refs: Sequence[str] | None = None,
    source_repo: Path | None = None,
    base: str | None = None,
) -> Path:
    """Создать read-only снимки refs, diff-файлы и manifest вне репозитория."""
    platform = rules.repo_root
    out = out_dir.expanduser().resolve()
    if out == platform or platform in out.parents:
        raise SyncConfigError(f'Каталог снимков не должен находиться внутри репозитория: {out}')
    repo = _source_repo(rules, source_repo)
    if not repo.is_dir():
        raise SyncConfigError(f'Не найден исходный репозиторий: {repo}')
    if out.exists() and any(out.iterdir()):
        raise SyncConfigError(f'Каталог снимков уже не пуст: {out}')
    out.mkdir(parents=True, exist_ok=True)
    selected = list(refs) if refs else [state.source_local_commit, state.source_remote_commit]
    base_ref = base or state.source_common_base_commit
    manifest: dict[str, object] = {
        'source_repo': str(repo),
        'base': base_ref,
        'created_at': datetime.now(UTC).isoformat(),
        'snapshots': [],
    }
    snapshots: list[dict[str, object]] = []
    for raw_ref in dict.fromkeys(selected):
        sha = rev_parse(repo, raw_ref)
        short = sha[:8]
        target = out / f'src-{short}'
        _extract_archive(repo, sha, target)
        diff_path = out / f'diff-{short}.patch'
        if object_exists(repo, base_ref):
            diff_path.write_bytes(git_diff_bytes(repo, base_ref, sha))
        stat = log_subjects(repo, base_ref, sha) if object_exists(repo, base_ref) else ()
        (out / f'stat-{short}.txt').write_text('\n'.join(stat) + ('\n' if stat else ''), encoding='utf-8', newline='\n')
        info: dict[str, object] = {
            'ref': raw_ref,
            'sha': sha,
            'snapshot': str(target),
            'diff': str(diff_path),
            'commits': list(stat),
        }
        snapshots.append(info)
    manifest['snapshots'] = snapshots
    (out / 'manifest.json').write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n'
    )
    return out


def verify_sync(
    rules: SyncRules,
    state: SyncState,
    *,
    platform_root: Path | None = None,
    base: str | None = None,
    rev: str = 'HEAD',
) -> dict[str, object]:
    """Проверить чистоту дерева, diff-check, лексику и предложить гейты."""
    repo = (platform_root or rules.repo_root).resolve()
    base_ref = base or state.platform_previous_commit
    if not object_exists(repo, base_ref):
        raise SyncConfigError(f'Нет базового коммита {base_ref} в {repo}')
    rev_sha = rev_parse(repo, rev)
    tree = working_tree_state(repo)
    findings: list[Finding] = []
    if tree.substantive:
        findings.append(
            Finding(
                rule='dirty-worktree',
                path='.',
                message=f'незакоммиченные изменения ({len(tree.substantive)}): {", ".join(tree.substantive[:5])}',
            )
        )
    if tree.untracked:
        findings.append(
            Finding(
                rule='untracked-files',
                path='.',
                message=f'untracked-файлы ({len(tree.untracked)}): {", ".join(tree.untracked[:5])}',
            )
        )
    if tree.eol_only:
        findings.append(
            Finding(
                rule='eol-noise',
                path='.',
                message=f'CRLF-шум в {len(tree.eol_only)} файлах',
                severity='warning',
            )
        )
    for line in diff_check(repo, base_ref, rev_sha):
        findings.append(Finding(rule='diff-check', path='.', message=line))
    for match in integrity.scan_diff(repo, base_ref, rev_sha):
        findings.append(
            Finding(
                rule='secret-token',
                path=match.path,
                line=match.line,
                message=f'добавленная строка похожа на секрет ({match.kind}); собери тестовый токен конкатенацией',
            )
        )
    for path, line in integrity.find_added_crlf(repo, base_ref, rev_sha):
        findings.append(
            Finding(
                rule='crlf',
                path=path,
                line=line,
                message='добавленная строка заканчивается CRLF; сохраняй файлы с LF',
            )
        )
    findings.extend(domain_trace.scan_diff(repo, base_ref, rules, rev=rev_sha))
    changed = diff_name_only(repo, base_ref, rev_sha)
    tags = gates.classify_paths(changed, rules)
    plan = gates.plan_for_paths(changed, rules, base_label=f'{base_ref[:12]}..{rev_sha[:12]}')
    return {
        'base': base_ref,
        'rev': rev_sha,
        'current_head': rev_sha,
        'state': asdict(state),
        'state_summary': state_summary(state),
        'changed_paths': len(changed),
        'tags': list(tags),
        'findings': [item.as_dict() for item in findings],
        'errors': sum(1 for item in findings if item.is_error),
        'warnings': sum(1 for item in findings if not item.is_error),
        'gates': plan.as_dict(),
    }
