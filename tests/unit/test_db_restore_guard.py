"""Guard `scripts/db/db_restore.sh`: отдельная БД только в direct-режиме.

В compose-режиме скрипт пишет `pg_restore --clean` в БД стенда. Если оператор
задал `RESTORE_DATABASE_URL`, он ожидает восстановление в отдельную БД, поэтому
такая комбинация обязана падать до вызова `pg_restore`, а не молча затирать стенд.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / 'scripts' / 'db' / 'db_restore.sh'
_RESTORE_URL = 'postgresql://restore:restore@db:5432/sisyphus_restore'
_SHIM = '#!/bin/sh\nprintf \'%s\\n\' "$0 $*" >> "$RESTORE_CALL_LOG"\nexit 0\n'
_UV_SHIM = '#!/bin/sh\nprintf \'%s\\n\' "$0 $*" >> "$RESTORE_CALL_LOG"\nexit "${UV_SHIM_EXIT:-0}"\n'


@dataclass(frozen=True)
class _RestoreRun:
    """Результат прогона скрипта и журнал вызовов подставных `docker`/`pg_restore`."""

    returncode: int
    stdout: str
    stderr: str
    calls: str


def _wsl_path(path: Path) -> str:
    """Перевести Windows-путь в путь WSL (`C:\\...` → `/mnt/c/...`)."""
    drive = path.drive.rstrip(':').lower()
    tail = path.as_posix().split(':/', 1)[1]
    return f'/mnt/{drive}/{tail}'


def _write_shim(directory: Path, name: str) -> None:
    """Подставить исполняемый файл, который пишет вызов в `RESTORE_CALL_LOG`."""
    shim = directory / name
    shim.write_text(_SHIM, encoding='utf-8')
    shim.chmod(0o755)


def _write_uv_shim(directory: Path) -> None:
    """Шим `uv` с управляемым кодом выхода replay."""
    shim = directory / 'uv'
    shim.write_text(_UV_SHIM, encoding='utf-8')
    shim.chmod(0o755)


def _prepare_ledger(tmp_path: Path, *, enabled: bool) -> Path:
    """Каталог реестра; при `enabled` кладёт файл, который увидит `db_restore.sh`."""
    ledger_dir = tmp_path / 'deletions'
    if enabled:
        ledger_dir.mkdir()
        (ledger_dir / 'deletions.jsonl').write_text('{"user_id":"usr-a"}\n', encoding='utf-8')
    return ledger_dir


def _called(call_log: Path) -> str:
    """Журнал вызовов шимов; пустая строка, если ничего не вызывалось."""
    return call_log.read_text(encoding='utf-8') if call_log.exists() else ''


def _run_native(
    shell: str,
    tmp_path: Path,
    db_mode: str,
    restore_url: str | None,
    *,
    ledger: bool,
    uv_exit: int,
    skip_replay: bool,
    allow_unverified: bool = True,
) -> _RestoreRun:
    """Прогон с нативным `sh`: шимы в `tmp_path`, окружение процесса."""
    dump = tmp_path / 'sisyphus_test.dump'
    dump.write_bytes(b'fake dump')
    shims = tmp_path / 'bin'
    shims.mkdir()
    _write_shim(shims, 'docker')
    _write_shim(shims, 'pg_restore')
    _write_uv_shim(shims)
    ledger_dir = _prepare_ledger(tmp_path, enabled=ledger)
    call_log = tmp_path / 'restore-calls.log'
    env = {
        'PATH': f'{shims}{os.pathsep}{os.environ.get("PATH", "")}',
        'RESTORE_CALL_LOG': str(call_log),
        'DB_MODE': db_mode,
        'SISYPHUS_RESTORE_CONFIRM': 'YES',
        'SISYPHUS_DELETION_LEDGER_DIR': str(ledger_dir),
        'SISYPHUS_SKIP_DELETION_REPLAY': '1' if skip_replay else '',
        'SISYPHUS_ALLOW_UNVERIFIED_RESTORE': '1' if allow_unverified else '',
        'UV': '',
        'UV_SHIM_EXIT': str(uv_exit),
    }
    if restore_url is not None:
        env['RESTORE_DATABASE_URL'] = restore_url
    proc = subprocess.run(  # noqa: S603 - argv собирается из путей репозитория
        [shell, str(_SCRIPT), str(dump)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **env},
        check=False,
    )
    return _RestoreRun(proc.returncode, proc.stdout, proc.stderr, _called(call_log))


def _wsl_wrapper(
    script: str,
    db_mode: str,
    restore_url: str | None,
    *,
    ledger: bool,
    uv_exit: int,
    skip_replay: bool,
    allow_unverified: bool = True,
) -> str:
    """POSIX-скрипт для WSL: шимы в Linux-tmp, затем прогон `db_restore.sh`."""
    lines = [
        'set -u',
        'tmp=$(mktemp -d)',
        'trap \'rm -rf "$tmp"\' EXIT',
        'cat > "$tmp/docker" <<\'SHIM\'',
        _SHIM.rstrip('\n'),
        'SHIM',
        'cat > "$tmp/pg_restore" <<\'SHIM\'',
        _SHIM.rstrip('\n'),
        'SHIM',
        'cat > "$tmp/uv" <<\'SHIM\'',
        _UV_SHIM.rstrip('\n'),
        'SHIM',
        'chmod +x "$tmp/docker" "$tmp/pg_restore" "$tmp/uv"',
        'printf fake-dump > "$tmp/dump"',
        'PATH="$tmp:/usr/bin:/bin"',
        'RESTORE_CALL_LOG="$tmp/calls"',
        f"UV_SHIM_EXIT='{uv_exit}'",
        'SISYPHUS_DELETION_LEDGER_DIR="$tmp/deletions"',
        f"SISYPHUS_SKIP_DELETION_REPLAY='{'1' if skip_replay else ''}'",
        f"SISYPHUS_ALLOW_UNVERIFIED_RESTORE='{'1' if allow_unverified else ''}'",
        'UV=""',
        (
            'export PATH RESTORE_CALL_LOG UV_SHIM_EXIT SISYPHUS_DELETION_LEDGER_DIR '
            'SISYPHUS_SKIP_DELETION_REPLAY SISYPHUS_ALLOW_UNVERIFIED_RESTORE UV'
        ),
    ]
    if ledger:
        lines += [
            'mkdir "$tmp/deletions"',
            'printf \'{"user_id":"usr-a"}\\n\' > "$tmp/deletions/deletions.jsonl"',
        ]
    lines += [
        f"DB_MODE='{db_mode}'",
        "SISYPHUS_RESTORE_CONFIRM='YES'",
        'export DB_MODE SISYPHUS_RESTORE_CONFIRM',
    ]
    if restore_url is not None:
        lines.append(f"RESTORE_DATABASE_URL='{restore_url}'")
        lines.append('export RESTORE_DATABASE_URL')
    lines += [
        f'sh \'{script}\' "$tmp/dump" > "$tmp/out" 2> "$tmp/err"',
        'rc=$?',
        'printf \'RESTORE_EXIT=%s\\n\' "$rc"',
        "printf 'RESTORE_STDOUT_BEGIN\\n'",
        'cat "$tmp/out"',
        "printf 'RESTORE_STDOUT_END\\n'",
        "printf 'RESTORE_STDERR_BEGIN\\n'",
        'cat "$tmp/err"',
        "printf 'RESTORE_STDERR_END\\n'",
        "printf 'RESTORE_CALLS_BEGIN\\n'",
        'cat "$tmp/calls" 2>/dev/null || true',
        "printf 'RESTORE_CALLS_END\\n'",
    ]
    return '\n'.join(lines) + '\n'


def _section(text: str, name: str) -> str:
    """Содержимое между маркерами `RESTORE_<name>_BEGIN/END`."""
    body = text.split(f'RESTORE_{name}_BEGIN\n', 1)[1]
    return body.split(f'RESTORE_{name}_END\n', 1)[0]


def _run_wsl(
    wsl: str,
    distro: str,
    db_mode: str,
    restore_url: str | None,
    *,
    ledger: bool,
    uv_exit: int,
    skip_replay: bool,
    allow_unverified: bool = True,
) -> _RestoreRun | None:
    """Прогон через WSL: Windows-окружение не исполняет POSIX-скрипты напрямую."""
    # Байты, а не text=True: текстовый stdin перевёл бы `\n` в CRLF и сломал `sh -s`.
    proc = subprocess.run(  # noqa: S603 - argv фиксирован, скрипт передаётся через stdin
        [wsl, '-d', distro, '-e', 'sh', '-s'],
        input=_wsl_wrapper(
            _wsl_path(_SCRIPT),
            db_mode,
            restore_url,
            ledger=ledger,
            uv_exit=uv_exit,
            skip_replay=skip_replay,
            allow_unverified=allow_unverified,
        ).encode('utf-8'),
        capture_output=True,
        timeout=120,
        check=False,
    )
    stdout = proc.stdout.decode('utf-8', errors='replace')
    match = re.search(r'^RESTORE_EXIT=(\d+)$', stdout, re.MULTILINE)
    if match is None:
        return None
    return _RestoreRun(
        returncode=int(match.group(1)),
        stdout=_section(stdout, 'STDOUT'),
        stderr=_section(stdout, 'STDERR'),
        calls=_section(stdout, 'CALLS'),
    )


def _restore(
    tmp_path: Path,
    *,
    db_mode: str,
    restore_url: str | None,
    ledger: bool = False,
    uv_exit: int = 0,
    skip_replay: bool = False,
    allow_unverified: bool = True,
) -> _RestoreRun:
    """Запустить restore с подставными `docker`/`pg_restore`/`uv` и записать их вызовы."""
    shell = shutil.which('sh')
    if shell:
        return _run_native(
            shell,
            tmp_path,
            db_mode,
            restore_url,
            ledger=ledger,
            uv_exit=uv_exit,
            skip_replay=skip_replay,
            allow_unverified=allow_unverified,
        )

    wsl = shutil.which('wsl.exe') or shutil.which('wsl')
    distro = os.environ.get('SISYPHUS_WSL_DISTRO', 'Ubuntu')
    if wsl:
        result = _run_wsl(
            wsl,
            distro,
            db_mode,
            restore_url,
            ledger=ledger,
            uv_exit=uv_exit,
            skip_replay=skip_replay,
            allow_unverified=allow_unverified,
        )
        if result is not None:
            return result
    pytest.skip('нет POSIX sh: ни нативного, ни исполняемого через WSL')


def test_restore_url_with_compose_mode_fails_before_pg_restore(tmp_path: Path) -> None:
    """`RESTORE_DATABASE_URL` + `DB_MODE=compose` — ошибка до `pg_restore`."""
    result = _restore(tmp_path, db_mode='compose', restore_url=_RESTORE_URL)

    assert result.returncode != 0, f'restore завершился успешно: {result.stdout}{result.stderr}'
    assert 'DB_MODE=direct' in result.stderr
    assert 'pg_restore' not in result.calls
    assert 'docker' not in result.calls


def test_restore_without_checksum_fails_by_default(tmp_path: Path) -> None:
    """Без парного `.sha256` восстановление отменяется до вызова `pg_restore`."""
    result = _restore(
        tmp_path,
        db_mode='direct',
        restore_url=_RESTORE_URL,
        allow_unverified=False,
    )

    assert result.returncode != 0
    assert 'checksum не найден' in result.stderr
    assert 'pg_restore' not in result.calls


def test_restore_without_checksum_allows_explicit_opt_in(tmp_path: Path) -> None:
    """Явный `SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1` разрешает пропуск проверки."""
    result = _restore(
        tmp_path,
        db_mode='direct',
        restore_url=_RESTORE_URL,
        allow_unverified=True,
    )

    assert result.returncode == 0, result.stderr
    assert 'SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1' in result.stderr
    assert 'pg_restore' in result.calls


def test_direct_mode_restores_into_restore_url(tmp_path: Path) -> None:
    """`DB_MODE=direct` использует `RESTORE_DATABASE_URL` и не блокируется."""
    result = _restore(tmp_path, db_mode='direct', restore_url=_RESTORE_URL)

    assert result.returncode == 0, result.stderr
    assert 'pg_restore' in result.calls
    assert _RESTORE_URL in result.calls
    # URL — это `-d <dsn>`, а не позиционный «файл дампа»: иначе pg_restore
    # получает два файла и падает «too many command-line arguments».
    call = next(line for line in result.calls.splitlines() if 'pg_restore' in line)
    argv = call.split()
    assert argv[1:3] == ['-d', _RESTORE_URL], call
    assert argv[-1].endswith('dump'), call


def test_compose_mode_without_restore_url_still_restores_stand(tmp_path: Path) -> None:
    """Compose-режим без URL остаётся штатным восстановлением БД стенда."""
    result = _restore(tmp_path, db_mode='compose', restore_url=None)

    assert result.returncode == 0, result.stderr
    assert 'docker' in result.calls
    assert 'pg_restore' in result.calls


def test_direct_restore_replays_deletions_from_registry(tmp_path: Path) -> None:
    """После direct-restore реестр удалений применяется к восстановленной БД."""
    result = _restore(tmp_path, db_mode='direct', restore_url=_RESTORE_URL, ledger=True)

    assert result.returncode == 0, result.stderr
    assert 'replay_deletions.py' in result.calls
    assert f'--dsn {_RESTORE_URL}' in result.calls


def test_direct_restore_fails_when_deletion_replay_fails(tmp_path: Path) -> None:
    """Сбой replay делает restore непринятым: код выхода ненулевой."""
    result = _restore(tmp_path, db_mode='direct', restore_url=_RESTORE_URL, ledger=True, uv_exit=5)

    assert result.returncode != 0
    assert 'replay удалений не выполнен' in result.stderr
    assert 'replay_deletions.py' in result.calls


def test_direct_restore_without_registry_warns_but_succeeds(tmp_path: Path) -> None:
    """Без файла реестра replay не вызывается, но оператор видит предупреждение."""
    result = _restore(tmp_path, db_mode='direct', restore_url=_RESTORE_URL, ledger=False)

    assert result.returncode == 0, result.stderr
    assert 'replay_deletions.py' not in result.calls
    assert 'реестр удалений не найден' in result.stderr


def test_skip_flag_disables_replay(tmp_path: Path) -> None:
    """`SISYPHUS_SKIP_DELETION_REPLAY=1` отключает шаг осознанно, с предупреждением."""
    result = _restore(tmp_path, db_mode='direct', restore_url=_RESTORE_URL, ledger=True, skip_replay=True)

    assert result.returncode == 0, result.stderr
    assert 'replay_deletions.py' not in result.calls
    assert 'SISYPHUS_SKIP_DELETION_REPLAY=1' in result.stderr


def test_compose_restore_warns_about_manual_replay(tmp_path: Path) -> None:
    """Compose-режим не может сам позвать replay: нужна явная инструкция оператору."""
    result = _restore(tmp_path, db_mode='compose', restore_url=None, ledger=True)

    assert result.returncode == 0, result.stderr
    assert 'replay_deletions.py' not in result.calls
    assert 'replay удалений автоматически не выполняется' in result.stderr
