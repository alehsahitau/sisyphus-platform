"""Retention `scripts/db/db_backup_prune.sh`: срок хранения резервных копий.

Prune удаляет только `sisyphus_*.dump` и парные `.sha256` старше
`SISYPHUS_BACKUP_RETENTION_DAYS`; свежие копии, посторонние файлы и всё за
пределами `BACKUP_DIR` остаются. `0` отключает удаление.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / 'scripts' / 'db' / 'db_backup_prune.sh'
_OLD_DUMP = 'sisyphus_20200101T000000Z.dump'
_OLD_SHA = f'{_OLD_DUMP}.sha256'
_FRESH_DUMP = 'sisyphus_20261101T000000Z.dump'
_FRESH_SHA = f'{_FRESH_DUMP}.sha256'
_IGNORED = ('notes.txt', 'manual_20200101.dump', 'sisyphus_notes.txt')
_OUTSIDE = 'sisyphus_outside.dump'
_OLD_AGE_SECONDS = 40 * 24 * 60 * 60


@dataclass(frozen=True)
class _PruneRun:
    """Результат prune и содержимое `BACKUP_DIR` после прогона."""

    returncode: int
    stdout: str
    stderr: str
    files: frozenset[str]
    outside_present: bool


def _wsl_path(path: Path) -> str:
    """Перевести Windows-путь в путь WSL (`C:\\...` → `/mnt/c/...`)."""
    if not path.drive:
        return path.as_posix()
    drive = path.drive.rstrip(':').lower()
    tail = path.as_posix().split(':/', 1)[1]
    return f'/mnt/{drive}/{tail}'


def _seed_native(root: Path) -> tuple[Path, Path]:
    """Создать старые, свежие и посторонние файлы для нативного `sh`."""
    backups = root / 'backups'
    backups.mkdir()
    outside = root / 'outside'
    outside.mkdir()
    old = time.time() - _OLD_AGE_SECONDS
    for name in (_OLD_DUMP, _OLD_SHA, *_IGNORED):
        path = backups / name
        path.write_text('fake backup', encoding='utf-8')
        os.utime(path, (old, old))
    for name in (_FRESH_DUMP, _FRESH_SHA):
        (backups / name).write_text('fake backup', encoding='utf-8')
    outside_file = outside / _OUTSIDE
    outside_file.write_text('fake backup', encoding='utf-8')
    os.utime(outside_file, (old, old))
    return backups, outside_file


def _run_native(shell: str, root: Path, retention_days: int) -> _PruneRun:
    """Прогон с нативным `sh`: `BACKUP_DIR` — временный каталог теста."""
    backups, outside_file = _seed_native(root)
    env = {
        **os.environ,
        'BACKUP_DIR': backups.as_posix(),
        'SISYPHUS_BACKUP_RETENTION_DAYS': str(retention_days),
    }
    proc = subprocess.run(  # noqa: S603 - argv собирается из путей репозитория
        [shell, _SCRIPT.as_posix()],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    files = frozenset(path.name for path in backups.iterdir() if path.is_file())
    return _PruneRun(proc.returncode, proc.stdout, proc.stderr, files, outside_file.exists())


def _wsl_wrapper(script: str, retention_days: int) -> str:
    """POSIX-скрипт для WSL: те же файлы во временном каталоге и прогон prune."""
    lines = [
        'set -u',
        'tmp=$(mktemp -d)',
        'trap \'rm -rf "$tmp"\' EXIT',
        'mkdir -p "$tmp/backups" "$tmp/outside"',
        f'old="$tmp/backups/{_OLD_DUMP}"',
        ': > "$old"',
        ': > "$old.sha256"',
        'for name in ' + ' '.join(_IGNORED) + '; do : > "$tmp/backups/$name"; done',
        f'outside="$tmp/outside/{_OUTSIDE}"',
        ': > "$outside"',
        'touch -d \'40 days ago\' "$old" "$old.sha256"',
        'for name in ' + ' '.join(_IGNORED) + '; do touch -d \'40 days ago\' "$tmp/backups/$name"; done',
        'touch -d \'40 days ago\' "$outside"',
        f': > "$tmp/backups/{_FRESH_DUMP}"',
        f': > "$tmp/backups/{_FRESH_SHA}"',
        (
            'BACKUP_DIR="$tmp/backups" '
            f"SISYPHUS_BACKUP_RETENTION_DAYS='{retention_days}' "
            f'sh \'{script}\' > "$tmp/out" 2> "$tmp/err"'
        ),
        'rc=$?',
        'printf \'PRUNE_EXIT=%s\\n\' "$rc"',
        "printf 'PRUNE_STDOUT_BEGIN\\n'",
        'cat "$tmp/out"',
        "printf 'PRUNE_STDOUT_END\\n'",
        "printf 'PRUNE_STDERR_BEGIN\\n'",
        'cat "$tmp/err"',
        "printf 'PRUNE_STDERR_END\\n'",
        "printf 'PRUNE_FILES_BEGIN\\n'",
        'find "$tmp/backups" -maxdepth 1 -type f -exec basename {} \\; | sort',
        "printf 'PRUNE_FILES_END\\n'",
        "printf 'PRUNE_OUTSIDE_BEGIN\\n'",
        'if [ -f "$outside" ]; then echo yes; else echo no; fi',
        "printf 'PRUNE_OUTSIDE_END\\n'",
    ]
    return '\n'.join(lines) + '\n'


def _section(text: str, name: str) -> str:
    """Содержимое между маркерами `PRUNE_<name>_BEGIN/END`."""
    body = text.split(f'PRUNE_{name}_BEGIN\n', 1)[1]
    return body.split(f'PRUNE_{name}_END\n', 1)[0]


def _run_wsl(wsl: str, distro: str, retention_days: int) -> _PruneRun | None:
    """Прогон через WSL: Windows-окружение не исполняет POSIX-скрипты напрямую."""
    proc = subprocess.run(  # noqa: S603 - argv фиксирован, скрипт передаётся через stdin
        [wsl, '-d', distro, '-e', 'sh', '-s'],
        input=_wsl_wrapper(_wsl_path(_SCRIPT), retention_days).encode('utf-8'),
        capture_output=True,
        timeout=120,
        check=False,
    )
    stdout = proc.stdout.decode('utf-8', errors='replace')
    match = re.search(r'^PRUNE_EXIT=(\d+)$', stdout, re.MULTILINE)
    if match is None:
        return None
    return _PruneRun(
        returncode=int(match.group(1)),
        stdout=_section(stdout, 'STDOUT'),
        stderr=_section(stdout, 'STDERR'),
        files=frozenset(_section(stdout, 'FILES').splitlines()),
        outside_present=_section(stdout, 'OUTSIDE').strip() == 'yes',
    )


def _prune(tmp_path: Path, *, retention_days: int) -> _PruneRun:
    """Запустить prune с временным `BACKUP_DIR` и заданным сроком хранения."""
    shell = shutil.which('sh')
    if shell:
        return _run_native(shell, tmp_path, retention_days)

    wsl = shutil.which('wsl.exe') or shutil.which('wsl')
    distro = os.environ.get('SISYPHUS_WSL_DISTRO', 'Ubuntu')
    if wsl:
        result = _run_wsl(wsl, distro, retention_days)
        if result is not None:
            return result
    pytest.skip('нет POSIX sh: ни нативного, ни исполняемого через WSL')


def test_prune_removes_only_expired_backups(tmp_path: Path) -> None:
    """Старые дамп и checksum удалены; свежие и посторонние файлы целы."""
    result = _prune(tmp_path, retention_days=30)

    assert result.returncode == 0, result.stderr
    assert _OLD_DUMP not in result.files
    assert _OLD_SHA not in result.files
    assert {_FRESH_DUMP, _FRESH_SHA, *_IGNORED} <= result.files
    assert result.outside_present, 'prune вышел за пределы BACKUP_DIR'
    assert 'удалено файлов: 2' in result.stdout


def test_zero_retention_keeps_everything(tmp_path: Path) -> None:
    """`SISYPHUS_BACKUP_RETENTION_DAYS=0` отключает удаление."""
    result = _prune(tmp_path, retention_days=0)

    assert result.returncode == 0, result.stderr
    assert {_OLD_DUMP, _OLD_SHA, _FRESH_DUMP, _FRESH_SHA, *_IGNORED} <= result.files
    assert result.outside_present
    assert 'retention отключён' in result.stdout
