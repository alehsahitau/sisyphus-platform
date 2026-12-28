"""Надёжная синхронизация detailed-репозитория в SHA-256 push-зеркало."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

import pytest
from devtools.sync.errors import SyncConfigError, SyncError
from devtools.sync.gitutil import (
    commit_info,
    find_git,
    ls_remote_head,
    tree_fingerprint,
    tree_modes,
    working_tree_state,
)
from devtools.sync.mirror import run_mirror

from tests.unit.devtools.sync_support import commit_files, git, init_repo, load_real_rules, make_state

if TYPE_CHECKING:
    from pathlib import Path

    from devtools.sync.rules import SyncRules

_FIXED_ENV = {
    'GIT_AUTHOR_DATE': '2026-12-20T10:00:00+00:00',
    'GIT_COMMITTER_DATE': '2026-12-20T10:00:00+00:00',
}
_BINARY = b'\x00\x01\r\n\xff\x00binary\n'


def _bare_sha256(path: Path, branch: str = 'main') -> Path:
    path.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(  # noqa: S603 - фиксированный argv git
        [find_git(), 'init', '--bare', '--object-format=sha256', '-b', branch, str(path)],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )
    if completed.returncode != 0:
        pytest.skip(f'git не поддерживает SHA-256 репозитории: {completed.stderr.strip()}')
    return path


def _mirror_env(tmp_path: Path) -> tuple[SyncRules, Path, Path, Path, str, str, str, str]:
    rules = load_real_rules()
    platform = init_repo(tmp_path / 'platform')
    base_files = {
        'src/app.py': 'value = 1\n',
        'docs/guide.md': 'guide\n',
        'scripts/run.sh': '#!/bin/sh\necho ok\n',
    }
    base = commit_files(platform, base_files, 'base', executable=['scripts/run.sh'], env=_FIXED_ENV)
    first = commit_files(
        platform,
        {
            'src/app.py': 'value = 2\n',
            'assets/blob.bin': _BINARY,
        },
        'feat: first',
        env=_FIXED_ENV,
    )
    second_message = 'feat: second\n\nbody detail'
    second = commit_files(
        platform,
        {
            'docs/guide.md': None,
            'scripts/run.sh': '#!/bin/sh\necho v2\n',
        },
        second_message,
        executable=['scripts/run.sh'],
        env=_FIXED_ENV,
    )
    try:
        mirror = init_repo(tmp_path / 'mirror', object_format='sha256')
    except AssertionError as exc:
        pytest.skip(str(exc))
    mirror_base = commit_files(mirror, base_files, 'base', executable=['scripts/run.sh'], env=_FIXED_ENV)
    remote = _bare_sha256(tmp_path / 'remote.git')
    git(mirror, 'push', '--quiet', remote.as_uri(), 'HEAD:refs/heads/main')
    assert tree_fingerprint(platform, base).digest == tree_fingerprint(mirror, mirror_base).digest
    return rules, platform, mirror, remote, base, mirror_base, first, second


def test_run_mirror_transfers_snapshots_preserves_tree_and_pushes(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, first, second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )

    result = run_mirror(
        rules,
        state,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
    )

    assert result.base == base
    assert result.platform_head == second
    assert result.commits == (first, second)
    assert result.mirror_before == mirror_base
    assert result.remote_before == mirror_base
    assert len(result.mirror_after) == 64
    assert result.remote_after == result.mirror_after
    assert result.pushed is True
    assert result.verified is True
    assert result.dry_run is False
    assert ls_remote_head(remote.as_uri(), 'main') == result.mirror_after
    assert git(mirror, 'rev-parse', 'HEAD').strip() == result.mirror_after

    platform_fp = tree_fingerprint(platform, second)
    mirror_fp = tree_fingerprint(mirror, result.mirror_after)
    assert platform_fp.digest == mirror_fp.digest
    assert platform_fp.entries == mirror_fp.entries
    modes = tree_modes(mirror, result.mirror_after)
    assert modes['scripts/run.sh'] == '100755'
    assert modes['assets/blob.bin'] == '100644'
    assert 'docs/guide.md' not in modes
    assert (mirror / 'assets' / 'blob.bin').read_bytes() == _BINARY
    assert working_tree_state(mirror).substantive == ()
    assert working_tree_state(mirror).untracked == ()

    platform_info = commit_info(platform, second)
    mirror_info = commit_info(mirror, result.mirror_after)
    assert mirror_info.message == platform_info.message
    assert mirror_info.author_name == platform_info.author_name
    assert mirror_info.author_date == platform_info.author_date
    assert mirror_info.committer_name == rules.mirror_commit_name
    assert mirror_info.committer_email == rules.mirror_commit_email

    recorded = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=second,
        platform_mirror=result.mirror_after,
    )
    repeat = run_mirror(
        rules,
        recorded,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
    )
    assert repeat.commits == ()
    assert repeat.pushed is False
    assert repeat.verified is True
    assert repeat.mirror_before == result.mirror_after
    assert repeat.mirror_after == result.mirror_after
    assert repeat.remote_after == result.mirror_after
    assert any('новых коммитов' in note for note in repeat.notes)


def test_run_mirror_dry_run_and_no_push_leave_remote_intact(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, first, second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )

    dry = run_mirror(
        rules,
        state,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
        dry_run=True,
    )
    assert dry.dry_run is True
    assert dry.pushed is False
    assert dry.verified is True
    assert dry.commits == (first, second)
    assert dry.mirror_after == mirror_base
    assert dry.remote_after == mirror_base
    assert git(mirror, 'rev-parse', 'HEAD').strip() == mirror_base
    assert ls_remote_head(remote.as_uri(), 'main') == mirror_base

    local = run_mirror(
        rules,
        state,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
        no_push=True,
    )
    assert local.pushed is False
    assert local.verified is True
    assert local.mirror_after != mirror_base
    assert len(local.mirror_after) == 64
    assert local.remote_after == mirror_base
    assert ls_remote_head(remote.as_uri(), 'main') == mirror_base
    assert tree_fingerprint(mirror, local.mirror_after).digest == tree_fingerprint(platform, second).digest


def test_run_mirror_guards_dirty_trees_and_base_mismatch(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, _first, _second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )

    (platform / 'untracked.txt').write_text('dirty\n', encoding='utf-8')
    with pytest.raises(SyncConfigError, match='рабочее дерево не чистое'):
        run_mirror(
            rules,
            state,
            platform_repo=platform,
            mirror_repo=mirror,
            remote_url=remote.as_uri(),
            branch='main',
            no_push=True,
        )
    (platform / 'untracked.txt').unlink()

    (mirror / 'scratch.txt').write_text('dirty\n', encoding='utf-8')
    with pytest.raises(SyncConfigError, match='рабочее дерево не чистое'):
        run_mirror(
            rules,
            state,
            platform_repo=platform,
            mirror_repo=mirror,
            remote_url=remote.as_uri(),
            branch='main',
            no_push=True,
        )
    (mirror / 'scratch.txt').unlink()

    commit_files(mirror, {'extra.txt': 'x\n'}, 'extra')
    with pytest.raises(SyncConfigError, match='не совпадает с base'):
        run_mirror(
            rules,
            state,
            platform_repo=platform,
            mirror_repo=mirror,
            remote_url=remote.as_uri(),
            branch='main',
            no_remote=True,
        )


def test_run_mirror_ignores_crlf_noise_and_allows_dirty_when_requested(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, _first, _second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )
    (platform / 'src' / 'app.py').write_bytes(b'value = 2\r\n')
    (platform / 'notes.txt').write_text('untracked\n', encoding='utf-8')

    result = run_mirror(
        rules,
        state,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
        dry_run=True,
        allow_dirty=True,
    )

    assert result.verified is True
    assert any('CRLF-шум' in note for note in result.notes)


def test_run_mirror_preflight_rejects_secret_and_crlf_before_writing(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, _first, _second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )
    token = 'xoxb-' + '123456789012-' + 'abcdefghijklmnop'
    commit_files(platform, {'tests/test_leak.py': f'TOKEN = "{token}"\n'}, 'feat: leak')
    with pytest.raises(SyncConfigError, match='секрет'):
        run_mirror(
            rules,
            state,
            platform_repo=platform,
            mirror_repo=mirror,
            remote_url=remote.as_uri(),
            branch='main',
        )
    assert git(mirror, 'rev-parse', 'HEAD').strip() == mirror_base
    assert ls_remote_head(remote.as_uri(), 'main') == mirror_base

    commit_files(platform, {'tests/test_leak.py': None, 'docs/crlf.md': b'line\r\n'}, 'docs: crlf')
    with pytest.raises(SyncConfigError, match='CRLF'):
        run_mirror(
            rules,
            state,
            platform_repo=platform,
            mirror_repo=mirror,
            remote_url=remote.as_uri(),
            branch='main',
        )
    assert git(mirror, 'rev-parse', 'HEAD').strip() == mirror_base


def test_run_mirror_rolls_back_failed_push_and_retries(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, _first, _second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )
    hook = remote / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
    hook.chmod(0o755)

    with pytest.raises(SyncError, match='откатано'):
        run_mirror(
            rules,
            state,
            platform_repo=platform,
            mirror_repo=mirror,
            remote_url=remote.as_uri(),
            branch='main',
        )
    assert git(mirror, 'rev-parse', 'HEAD').strip() == mirror_base
    assert ls_remote_head(remote.as_uri(), 'main') == mirror_base
    assert working_tree_state(mirror).clean

    hook.unlink()
    retry = run_mirror(
        rules,
        state,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
    )
    assert retry.pushed is True
    assert retry.remote_after == retry.mirror_after
    assert tree_fingerprint(platform, retry.platform_head).digest == tree_fingerprint(mirror, retry.mirror_after).digest


def test_run_mirror_realigns_stale_ahead_mirror_to_remote(tmp_path: Path) -> None:
    rules, platform, mirror, remote, base, mirror_base, _first, _second = _mirror_env(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
        platform_mirror=mirror_base,
    )
    commit_files(mirror, {'stale.txt': 'from failed push\n'}, 'stale snapshot')
    assert git(mirror, 'rev-parse', 'HEAD').strip() != mirror_base

    result = run_mirror(
        rules,
        state,
        platform_repo=platform,
        mirror_repo=mirror,
        remote_url=remote.as_uri(),
        branch='main',
    )

    assert result.pushed is True
    assert any('откат к remote' in note or 'fast-forward' in note for note in result.notes)
    assert result.remote_after == result.mirror_after
    assert (
        tree_fingerprint(platform, result.platform_head).digest == tree_fingerprint(mirror, result.mirror_after).digest
    )
