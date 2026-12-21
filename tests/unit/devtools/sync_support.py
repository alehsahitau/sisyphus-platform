"""Git- и state-хелперы unit-тестов devtools.sync."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from devtools.sync.gitutil import find_git
from devtools.sync.rules import load_rules
from devtools.sync.state import SyncState

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from devtools.sync.rules import SyncRules

__all__ = ['PLATFORM_ROOT', 'commit_files', 'git', 'init_repo', 'load_real_rules', 'make_state']

PLATFORM_ROOT = Path(__file__).resolve().parents[3]


def load_real_rules() -> SyncRules:
    return load_rules(PLATFORM_ROOT)


def git(
    repo: Path,
    *args: str,
    input_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    command = [find_git(), '-C', str(repo), *args]
    merged = os.environ.copy()
    if env:
        merged.update(env)
    completed = subprocess.run(  # noqa: S603 - фиксированный argv git
        command,
        input=input_text,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=merged,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f'git {args} failed ({completed.returncode}): {completed.stderr}')
    return completed.stdout


def init_repo(path: Path, *, branch: str = 'main', object_format: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    args = ['init']
    if object_format is not None:
        args.append(f'--object-format={object_format}')
    args.extend(['-b', branch, str(path)])
    completed = subprocess.run(  # noqa: S603 - фиксированный argv git
        [find_git(), *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f'git init failed: {completed.stderr}')
    git(path, 'config', 'user.name', 'Test User')
    git(path, 'config', 'user.email', 'test@example.com')
    git(path, 'config', 'core.autocrlf', 'false')
    git(path, 'config', 'core.eol', 'lf')
    return path


def commit_files(
    repo: Path,
    files: Mapping[str, str | bytes | None],
    message: str,
    *,
    executable: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> str:
    for relative, content in files.items():
        target = repo / relative
        if content is None:
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_bytes(content.encode('utf-8'))
    for relative in executable:
        target = repo / relative
        if target.exists():
            target.chmod(0o755)
    git(repo, 'add', '-A')
    if executable:
        git(repo, 'update-index', '--chmod=+x', '--', *executable)
    merged = os.environ.copy()
    if env:
        merged.update(env)
    git(repo, 'commit', '--quiet', '--allow-empty', '-m', message, env=merged)
    return git(repo, 'rev-parse', 'HEAD').strip()


def make_state(
    *,
    source_common_base: str = '0' * 40,
    source_local: str = '0' * 40,
    source_remote: str = '0' * 40,
    platform_previous: str = '0' * 40,
    platform_synced: str = '0' * 40,
    platform_mirror: str = '0' * 64,
    updated_at: str = '2026-12-21',
) -> SyncState:
    return SyncState(
        updated_at=updated_at,
        source_common_base_commit=source_common_base,
        source_local_commit=source_local,
        source_remote_commit=source_remote,
        platform_previous_commit=platform_previous,
        platform_synced_commit=platform_synced,
        platform_mirror_commit=platform_mirror,
    )
