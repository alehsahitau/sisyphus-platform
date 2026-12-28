"""Надёжная синхронизация detailed-репозитория в SHA-256 push-зеркало.

Переносит коммиты снимками деревьев (архив -> зеркало -> commit), проверяет
совпадение fingerprint исходного и зеркального деревьев и пушит только fast-forward
после повторной сверки remote SHA; частичный push исключён.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from devtools.sync import integrity
from devtools.sync.errors import GitError, SyncConfigError, SyncError
from devtools.sync.gitutil import (
    commit_info,
    commit_snapshot,
    diff_check,
    fetch_remote_branch,
    git_output,
    is_ancestor,
    is_git_repo,
    list_commit_shas,
    ls_remote_head,
    object_exists,
    replace_tree_from_archive,
    reset_mirror_to,
    rev_parse,
    sync_index_modes,
    tree_fingerprint,
    tree_modes,
    working_tree_state,
)

if TYPE_CHECKING:
    from pathlib import Path

    from devtools.sync.rules import SyncRules
    from devtools.sync.state import SyncState

__all__ = ['MirrorResult', 'run_mirror']


@dataclass(frozen=True, slots=True)
class MirrorResult:
    """Итог синхронизации push-зеркала."""

    platform_repo: str
    mirror_repo: str
    remote_url: str
    branch: str
    base: str
    platform_head: str
    commits: tuple[str, ...]
    mirror_before: str
    mirror_after: str
    remote_before: str | None
    remote_after: str | None
    pushed: bool
    dry_run: bool
    verified: bool
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """JSON-представление результата."""
        return {
            'platform_repo': self.platform_repo,
            'mirror_repo': self.mirror_repo,
            'remote_url': self.remote_url,
            'branch': self.branch,
            'base': self.base,
            'platform_head': self.platform_head,
            'commits': list(self.commits),
            'mirror_before': self.mirror_before,
            'mirror_after': self.mirror_after,
            'remote_before': self.remote_before,
            'remote_after': self.remote_after,
            'pushed': self.pushed,
            'dry_run': self.dry_run,
            'verified': self.verified,
            'notes': list(self.notes),
        }

    def render(self) -> str:
        """Человекочитаемый отчёт."""
        head = 'DRY-RUN' if self.dry_run else ('PUSHED' if self.pushed else 'LOCAL-ONLY')
        lines = [
            f'[{head}] mirror sync {self.branch}',
            f'base={self.base[:12]} platform_head={self.platform_head[:12]} commits={len(self.commits)}',
            f'mirror: {self.mirror_before[:12]} -> {self.mirror_after[:12]}',
            f'remote: {self.remote_before or "—"} -> {self.remote_after or "—"}',
            f'verified={self.verified}',
        ]
        if self.notes:
            lines.extend(f'- {note}' for note in self.notes)
        return '\n'.join(lines)


def _ensure_clean(repo: Path, *, label: str, allow_dirty: bool, notes: list[str]) -> None:
    state = working_tree_state(repo)
    if state.eol_only:
        notes.append(f'{label}: CRLF-шум в {len(state.eol_only)} файлах проигнорирован')
    if (state.substantive or state.untracked) and not allow_dirty:
        dirty = list(state.substantive) + list(state.untracked)
        preview = ', '.join(dirty[:5])
        raise SyncConfigError(
            f'{label}: рабочее дерево не чистое ({len(dirty)} путей: {preview}); сделай коммит или --allow-dirty'
        )


def run_mirror(  # noqa: C901, PLR0912, PLR0913, PLR0915 - пошаговый протокол mirror
    rules: SyncRules,
    state: SyncState,
    *,
    platform_repo: Path | None = None,
    mirror_repo: Path | None = None,
    remote_url: str | None = None,
    branch: str | None = None,
    base: str | None = None,
    dry_run: bool = False,
    no_push: bool = False,
    no_remote: bool = False,
    allow_dirty: bool = False,
) -> MirrorResult:
    """Синхронизировать коммиты detailed-репозитория в push-зеркало."""
    platform = (platform_repo or rules.repo_root).resolve()
    mirror = (mirror_repo or rules.mirror_repo_path).resolve()
    url = remote_url or rules.platform_remote_url
    branch_name = branch or rules.platform_branch
    base_ref = base or state.platform_synced_commit
    notes: list[str] = []

    if not is_git_repo(platform):
        raise SyncConfigError(f'Не git-репозиторий платформы: {platform}')
    if not is_git_repo(mirror):
        raise SyncConfigError(f'Не git-репозиторий зеркала: {mirror}')
    _ensure_clean(platform, label='platform', allow_dirty=allow_dirty, notes=notes)
    _ensure_clean(mirror, label='mirror', allow_dirty=dry_run, notes=notes)

    platform_head = rev_parse(platform, 'HEAD')
    if not object_exists(platform, base_ref):
        raise SyncConfigError(f'Нет базового коммита {base_ref} в {platform}')
    base_sha = rev_parse(platform, base_ref)
    commits = list_commit_shas(platform, base_sha, platform_head)
    mirror_head = rev_parse(mirror, 'HEAD')
    remote_before: str | None

    if no_remote:
        remote_before = mirror_head
        remote_tip = mirror_head
        notes.append('--no-remote: remote не опрашивается, push отключён')
    else:
        remote_before = ls_remote_head(url, branch_name)
        if remote_before is None:
            raise SyncConfigError(f'Ветка {branch_name} не найдена на remote {url}')
        remote_tip = remote_before
        if remote_tip != mirror_head:
            if dry_run:
                if not object_exists(mirror, remote_tip):
                    raise SyncConfigError(
                        f'Remote tip {remote_tip[:12]} отсутствует в зеркале; выполни fetch без --dry-run'
                    )
            elif not object_exists(mirror, remote_tip):
                remote_ref = f'refs/remotes/sync-mirror/{branch_name}'
                fetch_remote_branch(mirror, url, branch_name, remote_ref)
                remote_tip = rev_parse(mirror, remote_ref)
            if remote_tip != mirror_head:
                if is_ancestor(mirror, mirror_head, remote_tip):
                    notes.append(
                        f'зеркало отстало от remote на {remote_before[:12]} -> {remote_tip[:12]}; fast-forward'
                    )
                    if not dry_run:
                        reset_mirror_to(mirror, remote_tip)
                        mirror_head = remote_tip
                elif is_ancestor(mirror, remote_tip, mirror_head):
                    # Прошлый push не завершился: зеркало — производное от платформы,
                    # поэтому откатываем его к remote и повторяем синхронизацию.
                    notes.append(
                        f'зеркало впереди remote на {mirror_head[:12]} (remote {remote_tip[:12]}); откат к remote для повтора'
                    )
                    if not dry_run:
                        reset_mirror_to(mirror, remote_tip)
                        mirror_head = remote_tip
                else:
                    raise SyncConfigError(
                        f'Истории зеркала и remote разошлись ({mirror_head[:12]} vs {remote_tip[:12]}); нужна ручная сверка'
                    )

    mirror_tree_ref = remote_tip if not no_remote else mirror_head
    base_fp = tree_fingerprint(platform, base_sha)
    mirror_base_fp = tree_fingerprint(mirror, mirror_tree_ref)
    if base_fp.digest != mirror_base_fp.digest:
        differing = base_fp.difference(mirror_base_fp)
        preview = ', '.join(differing[:8])
        raise SyncConfigError(
            f'Дерево зеркала ({mirror_tree_ref[:12]}) не совпадает с base платформы ({base_sha[:12]}): {preview}'
        )

    preflight: list[str] = []
    for match in integrity.scan_diff(platform, base_sha, platform_head):
        preflight.append(f'{match.path}:{match.line}: токен похож на секрет ({match.kind})')
    for path, line in integrity.find_added_crlf(platform, base_sha, platform_head):
        preflight.append(f'{path}:{line}: добавленная строка с CRLF')
    preflight.extend(diff_check(platform, base_sha, platform_head))
    if preflight:
        preview_limit = 5
        preview = '; '.join(preflight[:preview_limit])
        more = f' (+{len(preflight) - preview_limit})' if len(preflight) > preview_limit else ''
        raise SyncConfigError(f'Предпуш-проверка не прошла до записи зеркала: {preview}{more}')

    if dry_run:
        return MirrorResult(
            platform_repo=str(platform),
            mirror_repo=str(mirror),
            remote_url=url,
            branch=branch_name,
            base=base_sha,
            platform_head=platform_head,
            commits=commits,
            mirror_before=rev_parse(mirror, 'HEAD'),
            mirror_after=rev_parse(mirror, 'HEAD'),
            remote_before=remote_before,
            remote_after=remote_before,
            pushed=False,
            dry_run=True,
            verified=True,
            notes=tuple(notes),
        )

    if not commits:
        return MirrorResult(
            platform_repo=str(platform),
            mirror_repo=str(mirror),
            remote_url=url,
            branch=branch_name,
            base=base_sha,
            platform_head=platform_head,
            commits=(),
            mirror_before=mirror_head,
            mirror_after=rev_parse(mirror, 'HEAD'),
            remote_before=remote_before,
            remote_after=remote_before,
            pushed=False,
            dry_run=False,
            verified=True,
            notes=(*notes, 'новых коммитов после base нет'),
        )

    rollback_head = mirror_head
    pushed = False
    remote_after: str | None = remote_before
    try:
        for sha in commits:
            replace_tree_from_archive(platform, sha, mirror)
            git_output(mirror, ['read-tree', '--empty'])
            git_output(mirror, ['-c', 'core.autocrlf=false', 'add', '-A', '-f'], timeout=300.0)
            sync_index_modes(mirror, tree_modes(platform, sha))
            info = commit_info(platform, sha)
            new_sha = commit_snapshot(
                mirror,
                info,
                name=rules.mirror_commit_name,
                email=rules.mirror_commit_email,
            )
            notes.append(f'commit {sha[:12]} -> {new_sha[:12]}')

        mirror_after = rev_parse(mirror, 'HEAD')
        platform_fp = tree_fingerprint(platform, platform_head)
        mirror_fp = tree_fingerprint(mirror, mirror_after)
        if platform_fp.digest != mirror_fp.digest:
            differing = platform_fp.difference(mirror_fp)
            preview = ', '.join(differing[:8])
            raise SyncError(f'Дерево зеркала не совпало с platform HEAD после переноса: {preview}')
        notes.append(f'tree parity verified: {len(platform_fp.entries)} файлов')

        if not no_push and not no_remote:
            current_remote = ls_remote_head(url, branch_name)
            if current_remote != remote_before:
                raise SyncError(
                    f'Remote изменился во время синхронизации ({remote_before} -> {current_remote}); push отменён'
                )
            try:
                git_output(
                    mirror,
                    ['push', '--porcelain', url, f'HEAD:refs/heads/{branch_name}'],
                    network=True,
                    timeout=600.0,
                )
            except GitError as exc:
                raise SyncError(f'git push не выполнен: {exc}') from exc
            remote_after = ls_remote_head(url, branch_name)
            if remote_after != mirror_after:
                raise SyncError(f'После push remote не совпадает с зеркалом: {remote_after} != {mirror_after}')
            pushed = True
        elif no_remote:
            remote_after = remote_before
    except (GitError, SyncError) as exc:
        # Неудачный commit/push не должен оставлять зеркало впереди remote:
        # откат делает повторный запуск безопасным без ручного reset --hard.
        with contextlib.suppress(Exception):
            reset_mirror_to(mirror, rollback_head)
        raise SyncError(f'{exc}; зеркало откатано к {rollback_head[:12]}') from exc

    return MirrorResult(
        platform_repo=str(platform),
        mirror_repo=str(mirror),
        remote_url=url,
        branch=branch_name,
        base=base_sha,
        platform_head=platform_head,
        commits=commits,
        mirror_before=mirror_head,
        mirror_after=mirror_after,
        remote_before=remote_before,
        remote_after=remote_after,
        pushed=pushed,
        dry_run=False,
        verified=True,
        notes=tuple(notes),
    )
