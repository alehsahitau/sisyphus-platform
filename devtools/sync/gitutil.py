"""Git-примитивы devtools.sync без shell: чтение коммитов, архивов и remote."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from devtools.sync.errors import GitError, SyncConfigError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

__all__ = [
    'CommitInfo',
    'TreeFingerprint',
    'WorkingTreeState',
    'commit_info',
    'commit_snapshot',
    'diff_check',
    'diff_name_only',
    'diff_name_status',
    'fetch_remote_branch',
    'find_git',
    'git_archive_bytes',
    'git_diff_bytes',
    'git_output',
    'is_ancestor',
    'is_git_repo',
    'list_commit_shas',
    'log_subjects',
    'ls_remote_head',
    'object_exists',
    'replace_tree_from_archive',
    'reset_mirror_to',
    'rev_parse',
    'sync_index_modes',
    'tree_fingerprint',
    'tree_modes',
    'working_tree_state',
]


_COMMIT_FORMAT_PARTS = 8
_LS_TREE_MIN_PARTS = 3
_NUMSTAT_MIN_FIELDS = 3


@dataclass(frozen=True, slots=True)
class CommitInfo:
    """Метаданные коммита для переноса в push-зеркало."""

    sha: str
    author_name: str
    author_email: str
    author_date: str
    committer_name: str
    committer_email: str
    committer_date: str
    message: str


@dataclass(frozen=True, slots=True)
class WorkingTreeState:
    """Состояние рабочего дерева с отдельным учётом CRLF-шума."""

    substantive: tuple[str, ...]
    eol_only: tuple[str, ...]
    untracked: tuple[str, ...]

    @property
    def clean(self) -> bool:
        """Чистое дерево без содержательных изменений и untracked."""
        return not self.substantive and not self.untracked


@dataclass(frozen=True, slots=True)
class TreeFingerprint:
    """Канонический отпечаток дерева файлов (путь, режим, sha256)."""

    digest: str
    entries: tuple[tuple[str, str, str], ...]

    def difference(self, other: TreeFingerprint) -> tuple[str, ...]:
        """Вернуть пути, отличающиеся между двумя деревьями."""
        own = {path: (mode, sha) for path, mode, sha in self.entries}
        theirs = {path: (mode, sha) for path, mode, sha in other.entries}
        return tuple(sorted(path for path in own.keys() | theirs.keys() if own.get(path) != theirs.get(path)))


def find_git(*, network: bool = False) -> str:
    """Найти git: для сетевых операций на Windows предпочтителен git.exe."""
    override = os.environ.get('SISYPHUS_GIT_EXE', '').strip()
    if override:
        return override
    candidates = ('git.exe', 'git') if network or os.name == 'nt' else ('git', 'git.exe')
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return 'git'


def _run_git_raw(
    repo: Path | None,
    args: Sequence[str],
    *,
    network: bool = False,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    input_bytes: bytes | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[bytes]:
    git_bin = find_git(network=network)
    command = [git_bin]
    if repo is not None:
        command.extend(('-C', str(repo)))
    command.extend(args)
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    completed = subprocess.run(  # noqa: S603 - argv собирается без shell из фиксированных аргументов
        command,
        input=input_bytes,
        capture_output=True,
        env=merged_env,
        timeout=timeout,
        check=False,
    )
    if check and completed.returncode != 0:
        stderr = completed.stderr.decode('utf-8', 'replace')
        raise GitError(' '.join(command), completed.returncode, stderr)
    return completed


def _git_text(
    repo: Path | None,
    args: Sequence[str],
    *,
    network: bool = False,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = 300.0,
) -> str:
    completed = _run_git_raw(
        repo,
        args,
        network=network,
        env=env,
        input_bytes=input_text.encode('utf-8') if input_text is not None else None,
        timeout=timeout,
    )
    return completed.stdout.decode('utf-8', 'replace')


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Проверить, является ли ancestor предком descendant."""
    completed = _run_git_raw(repo, ['merge-base', '--is-ancestor', ancestor, descendant], check=False)
    return completed.returncode == 0


def git_diff_bytes(repo: Path, left: str, right: str) -> bytes:
    """Бинарно-безопасный полный diff между двумя refs."""
    return _git_bytes(repo, ['diff', '--no-color', '--full-index', '--binary', left, right], timeout=300.0)


def git_output(repo: Path | None, args: Sequence[str], *, network: bool = False, timeout: float = 300.0) -> str:
    """Публичный текстовый вызов git для соседних модулей devtools.sync."""
    return _git_text(repo, args, network=network, timeout=timeout)


def _git_bytes(repo: Path | None, args: Sequence[str], *, timeout: float = 300.0) -> bytes:
    completed = _run_git_raw(repo, args, timeout=timeout)
    return completed.stdout


def is_git_repo(path: Path) -> bool:
    """Проверить, что путь — git-репозиторий с рабочим деревом."""
    if not path.exists():
        return False
    completed = _run_git_raw(path, ['rev-parse', '--is-inside-work-tree'], check=False)
    return completed.returncode == 0 and completed.stdout.decode('utf-8', 'replace').strip() == 'true'


def rev_parse(repo: Path, ref: str = 'HEAD') -> str:
    """Разрешить ref в полный SHA."""
    return _git_text(repo, ['rev-parse', '--verify', f'{ref}^{{commit}}']).strip()


def object_exists(repo: Path, ref: str) -> bool:
    """Есть ли объект-коммит в локальном репозитории."""
    completed = _run_git_raw(repo, ['cat-file', '-e', f'{ref}^{{commit}}'], check=False)
    return completed.returncode == 0


def ls_remote_head(url: str, branch: str) -> str | None:
    """Вернуть SHA ветки на remote или `None`, если ветки нет."""
    completed = _run_git_raw(
        None,
        ['ls-remote', url, f'refs/heads/{branch}'],
        network=True,
        check=False,
        timeout=60.0,
    )
    if completed.returncode != 0:
        raise GitError(
            f'git ls-remote {url} refs/heads/{branch}',
            completed.returncode,
            completed.stderr.decode('utf-8', 'replace'),
        )
    lines = completed.stdout.decode('utf-8', 'replace').strip().splitlines()
    return lines[0].split()[0] if lines else None


def commit_info(repo: Path, ref: str) -> CommitInfo:
    """Прочитать полные метаданные коммита."""
    fmt = '%H%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B'
    raw = _git_text(repo, ['show', '-s', f'--format={fmt}', ref], timeout=60.0)
    parts = raw.split('\0', 7)
    if len(parts) != _COMMIT_FORMAT_PARTS:
        raise GitError(f'git show -s {ref}', 0, ' unexpected format')
    return CommitInfo(
        sha=parts[0].strip(),
        author_name=parts[1],
        author_email=parts[2],
        author_date=parts[3],
        committer_name=parts[4],
        committer_email=parts[5],
        committer_date=parts[6],
        message=parts[7].strip('\n'),
    )


def list_commit_shas(repo: Path, base: str, head: str) -> tuple[str, ...]:
    """Список SHA коммитов `base..head` в хронологическом порядке."""
    output = _git_text(repo, ['rev-list', '--reverse', f'{base}..{head}'])
    return tuple(line.strip() for line in output.splitlines() if line.strip())


def log_subjects(repo: Path, base: str, head: str) -> tuple[str, ...]:
    """Список тем коммитов `base..head` для отчёта plan/status."""
    output = _git_text(repo, ['log', '--reverse', '--format=%h %s', f'{base}..{head}'])
    return tuple(line.strip() for line in output.splitlines() if line.strip())


def diff_name_only(
    repo: Path,
    left: str,
    right: str | None = None,
    *,
    ignore_eol: bool = False,
) -> tuple[str, ...]:
    """Вернуть имена изменённых файлов между refs или ref и рабочим деревом."""
    if ignore_eol:
        args = ['diff', '--numstat', '--no-renames', '-z', '--ignore-cr-at-eol', left]
        if right is not None:
            args.append(right)
        raw = _git_text(repo, args)
        paths: list[str] = []
        for token in raw.split('\0'):
            if not token:
                continue
            parts = token.split('\t', 2)
            if len(parts) == _NUMSTAT_MIN_FIELDS:
                paths.append(parts[2])
        return tuple(sorted(paths))
    args = ['diff', '--name-only', '-z', left]
    if right is not None:
        args.append(right)
    output = _git_text(repo, args)
    return tuple(item for item in output.split('\0') if item)


def diff_name_status(repo: Path, left: str, right: str | None = None) -> dict[str, str]:
    """Вернуть карту путь -> статус (`A/M/D/R...`) между refs."""
    args = ['diff', '--name-status', '-z']
    args.append(left)
    if right is not None:
        args.append(right)
    raw = _git_text(repo, args)
    tokens = [item for item in raw.split('\0') if item]
    result: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if status.startswith(('R', 'C')):
            if index + 1 >= len(tokens):
                break
            index += 1
        if index >= len(tokens):
            break
        result[tokens[index]] = status
        index += 1
    return result


def diff_check(repo: Path, left: str, right: str = 'HEAD') -> tuple[str, ...]:
    """Строки `git diff --check` (пробелы/конфликтные маркеры) между refs."""
    completed = _run_git_raw(repo, ['diff', '--check', left, right], check=False)
    output = completed.stdout.decode('utf-8', 'replace') + completed.stderr.decode('utf-8', 'replace')
    return tuple(line for line in output.splitlines() if line.strip())


def working_tree_state(repo: Path) -> WorkingTreeState:
    """Классифицировать изменения рабочего дерева, отделив CRLF-шум."""
    if not is_git_repo(repo):
        raise SyncConfigError(f'Не git-репозиторий: {repo}')
    normal = set(diff_name_only(repo, 'HEAD'))
    no_eol = set(diff_name_only(repo, 'HEAD', ignore_eol=True))
    eol_only = tuple(sorted(normal - no_eol))
    substantive = tuple(sorted(no_eol))
    raw_untracked = _git_text(repo, ['ls-files', '--others', '--exclude-standard', '-z'])
    untracked = tuple(sorted(item for item in raw_untracked.split('\0') if item))
    return WorkingTreeState(substantive=substantive, eol_only=eol_only, untracked=untracked)


def git_archive_bytes(repo: Path, ref: str) -> bytes:
    """Канонический tar-архив дерева коммита без EOL-конвертации."""
    return _git_bytes(
        repo,
        ['-c', 'core.autocrlf=false', '-c', 'core.eol=lf', 'archive', '--format=tar', ref],
    )


def _normalized_member_name(name: str) -> str:
    result = name
    while result.startswith('./'):
        result = result[2:]
    return result


def _ls_tree_entries(repo: Path, ref: str) -> list[tuple[str, str, str, str]]:
    """Сырые записи дерева: (mode, kind, oid, path)."""
    raw = _git_bytes(repo, ['ls-tree', '-r', '-z', ref])
    entries: list[tuple[str, str, str, str]] = []
    for item in raw.decode('utf-8', 'surrogateescape').split('\0'):
        if not item:
            continue
        meta, _, path = item.partition('\t')
        parts = meta.split()
        if len(parts) < _LS_TREE_MIN_PARTS or not path:
            continue
        entries.append((parts[0], parts[1], parts[2], path))
    return entries


def _blob_sha256(repo: Path, oids: Sequence[str]) -> dict[str, str]:
    """Посчитать SHA-256 сырых blob-объектов одним вызовом `cat-file --batch`."""
    unique = list(dict.fromkeys(oids))
    if not unique:
        return {}
    payload = ('\n'.join(unique) + '\n').encode('ascii')
    completed = _run_git_raw(repo, ['cat-file', '--batch'], input_bytes=payload, timeout=300.0)
    stdout = completed.stdout
    cursor = 0
    result: dict[str, str] = {}
    for _oid in unique:
        newline = stdout.find(b'\n', cursor)
        if newline == -1:
            raise GitError('git cat-file --batch', 0, ' неожиданный конец вывода')
        header = stdout[cursor:newline].decode('utf-8', 'replace').split()
        if len(header) < _LS_TREE_MIN_PARTS:
            raise GitError('git cat-file --batch', 0, ' объект не найден')
        oid, _kind, size_raw = header[0], header[1], header[2]
        size = int(size_raw)
        start = newline + 1
        content = stdout[start : start + size]
        if len(content) != size:
            raise GitError('git cat-file --batch', 0, ' усечённый объект')
        result[oid] = hashlib.sha256(content).hexdigest()
        cursor = start + size + 1
    return result


def tree_fingerprint(repo: Path, ref: str) -> TreeFingerprint:
    """Посчитать канонический SHA-256 отпечаток дерева по сырым blob'ам."""
    raw_entries = _ls_tree_entries(repo, ref)
    blob_oids = [oid for _mode, kind, oid, _path in raw_entries if kind == 'blob']
    blob_hashes = _blob_sha256(repo, blob_oids)
    entries: list[tuple[str, str, str]] = []
    for mode, kind, oid, path in raw_entries:
        if kind == 'blob':
            if mode == '120000':
                normalized_mode = '120000'
            elif mode == '100755':
                normalized_mode = '100755'
            else:
                normalized_mode = '100644'
            digest = blob_hashes[oid]
        else:
            normalized_mode = mode
            digest = hashlib.sha256(oid.encode('ascii')).hexdigest()
        entries.append((path, normalized_mode, digest))
    entries.sort()
    digest = hashlib.sha256(json.dumps(entries, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    return TreeFingerprint(digest=digest, entries=tuple(entries))


def tree_modes(repo: Path, ref: str) -> dict[str, str]:
    """Карта путь -> git-режим (100644/100755/120000) для дерева коммита."""
    raw = _git_text(repo, ['ls-tree', '-r', '-z', ref])
    result: dict[str, str] = {}
    for item in raw.split('\0'):
        if not item:
            continue
        meta, _, path = item.partition('\t')
        parts = meta.split()
        if len(parts) >= _LS_TREE_MIN_PARTS and path:
            result[path] = parts[0]
    return result


def _restore_extracted_modes(target: Path, members: Sequence[tarfile.TarInfo]) -> None:
    """Вернуть исполняемый бит файлам после безопасной распаковки tar."""
    for member in members:
        if member.isdir() or member.issym() or member.islnk():
            continue
        candidate = target / _normalized_member_name(member.name)
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved != target and target not in resolved.parents:
            continue
        if candidate.is_file():
            candidate.chmod(0o755 if member.mode & 0o111 else 0o644)


def replace_tree_from_archive(repo: Path, ref: str, target_dir: Path) -> int:
    """Полностью заменить рабочее дерево target_dir содержимым коммита ref."""
    target = target_dir.resolve()
    if not target.is_dir():
        raise SyncConfigError(f'Каталог зеркала не найден: {target}')
    for child in target.iterdir():
        if child.name == '.git':
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    data = git_archive_bytes(repo, ref)
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
        members = archive.getmembers()
        count = sum(1 for member in members if not member.isdir())
        archive.extractall(path=target, filter='data')
    _restore_extracted_modes(target, members)
    return count


def sync_index_modes(repo: Path, source_modes: Mapping[str, str]) -> None:
    """Синхронизировать executable-бит индекса с деревом-источником."""
    raw = _git_text(repo, ['ls-files', '-s', '-z'])
    current: dict[str, str] = {}
    for item in raw.split('\0'):
        if not item:
            continue
        meta, _, path = item.partition('\t')
        parts = meta.split()
        if parts and path:
            current[path] = parts[0]
    make_exec: list[str] = []
    drop_exec: list[str] = []
    for path, mode in source_modes.items():
        current_mode = current.get(path)
        if current_mode is None or mode not in {'100644', '100755'}:
            continue
        if mode == '100755' and current_mode != '100755':
            make_exec.append(path)
        elif mode == '100644' and current_mode != '100644':
            drop_exec.append(path)
    if make_exec:
        _git_text(repo, ['update-index', '--chmod=+x', '--', *make_exec])
    if drop_exec:
        _git_text(repo, ['update-index', '--chmod=-x', '--', *drop_exec])


def commit_snapshot(repo: Path, info: CommitInfo, *, name: str, email: str) -> str:
    """Создать коммит из подготовленного индекса с метаданными источника."""
    author_name = info.author_name or name
    author_email = info.author_email or email
    committer_name = name or info.committer_name or author_name
    committer_email = email or info.committer_email or author_email
    env = {
        'GIT_AUTHOR_NAME': author_name,
        'GIT_AUTHOR_EMAIL': author_email,
        'GIT_AUTHOR_DATE': info.author_date,
        'GIT_COMMITTER_NAME': committer_name,
        'GIT_COMMITTER_EMAIL': committer_email,
        'GIT_COMMITTER_DATE': info.committer_date or info.author_date,
    }
    message = info.message or f'sync {info.sha}'
    _git_text(
        repo,
        ['commit', '--quiet', '--allow-empty', '--no-verify', '-F', '-'],
        env=env,
        input_text=message,
        timeout=120.0,
    )
    return rev_parse(repo, 'HEAD')


def fetch_remote_branch(repo: Path, url: str, branch: str, local_ref: str) -> str:
    """Получить ветку remote в зеркало без изменения рабочего дерева."""
    _git_text(
        repo,
        ['fetch', '--no-tags', url, f'refs/heads/{branch}:{local_ref}'],
        network=True,
        timeout=300.0,
    )
    return rev_parse(repo, local_ref)


def reset_mirror_to(repo: Path, ref: str) -> None:
    """Жёстко переставить ветку dedicated push-зеркала на ref."""
    _git_text(repo, ['reset', '--hard', ref], timeout=120.0)
