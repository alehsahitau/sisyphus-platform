"""Restore drill: чистые проверки DSN, seed-набора и санитизации."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.db import restore_drill as rd
from scripts.db.restore_drill import (
    ROOT,
    DrillConfigError,
    DrillFailureError,
    _build_report,
    _database_name,
    _dataset,
    _parse_args,
    _require_distinct_databases,
    _run_script,
    _sanitize_message,
    _Timings,
    _wsl_path,
)

_SOURCE = 'postgresql://user:secret@db:5432/sisyphus_src'
_TARGET = 'postgresql://user:secret@db:5432/sisyphus_restore'


def test_dataset_marks_one_victim_and_keeps_rest() -> None:
    """Первый набор — victim для replay, остальные — sentinel."""
    rows = _dataset('drill-1', 3)

    assert [item[0] for item in rows] == ['drill-1-drop', 'drill-1-keep-0', 'drill-1-keep-1']


def test_dataset_with_single_row_is_only_victim() -> None:
    """При rows=1 sentinel-наборов нет, но victim создаётся."""
    assert _dataset('drill-1', 1) == [('drill-1-drop', 'drill-1-conv-drop', 'drill-1-run-drop')]


def test_same_database_is_rejected() -> None:
    """Source и target не могут указывать на одну БД."""
    with pytest.raises(DrillConfigError, match='разными'):
        _require_distinct_databases(_SOURCE, _SOURCE)


def test_distinct_databases_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разные имена БД и разные серверные identity допустимы."""
    monkeypatch.setattr(
        'scripts.db.restore_drill._server_identity',
        lambda dsn: ('sisyphus_src', '10.0.0.1', 5432) if 'src' in dsn else ('sisyphus_restore', '10.0.0.2', 5432),
    )

    _require_distinct_databases(_SOURCE, _TARGET)


def test_database_name_does_not_expose_credentials() -> None:
    """В отчёт попадает только имя БД, не DSN и не пароль."""
    assert _database_name(_SOURCE) == 'sisyphus_src'


def test_sanitize_message_removes_every_dsn() -> None:
    """Ошибка внешней команды не должна содержать ни source, ни target DSN."""
    message = _sanitize_message(f'{_SOURCE} -> {_TARGET}', _SOURCE, _TARGET)

    assert 'secret' not in message
    assert _SOURCE not in message
    assert _TARGET not in message


@pytest.mark.skipif(sys.platform != 'win32', reason='WSL-путь нужен только на Windows')
def test_wsl_path_translates_drive() -> None:
    """Windows-путь переводится в `/mnt/<drive>/...`."""
    assert _wsl_path(Path('C:/Users/test/repo')) == '/mnt/c/Users/test/repo'


def test_negative_rows_are_rejected() -> None:
    """Отрицательный объём seed — ошибка аргументов."""
    with pytest.raises(SystemExit):
        _parse_args(['--rows', '-1'])


def test_dump_with_seed_is_rejected() -> None:
    """Готовый dump не содержит seed-строк, поэтому --dump и --rows несовместимы."""
    with pytest.raises(SystemExit):
        _parse_args(['--dump', 'backup.dump', '--rows', '5'])


def test_sanitize_message_ignores_empty_dsn() -> None:
    """Пустой DSN не должен превращать текст в набор placeholder'ов."""
    assert _sanitize_message('boom', '', '') == 'boom'


def test_shell_step_runs_from_repository_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shell-шаг drill не зависит от каталога оператора: cwd — корень репозитория."""
    captured: dict[str, object] = {}

    def _fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured['argv'] = args
        captured.update(kwargs)
        return subprocess.CompletedProcess(args=['sh'], returncode=0, stdout='', stderr='')

    monkeypatch.setattr('scripts.db.restore_drill.sys.platform', 'linux')
    monkeypatch.setattr('scripts.db.restore_drill.subprocess.run', _fake_run)

    _run_script('scripts/db/db_backup.sh', env={})

    assert captured['cwd'] == ROOT
    assert captured['argv'] == (['sh', 'scripts/db/db_backup.sh'],)


def test_build_report_rejects_failed_check() -> None:
    """Любая failed-проверка делает drill неуспешным."""
    timings = _Timings(backup=0.0, restore=0.0, replay=0.0, release=0.0, verify=0.0, rto=0.0)

    with pytest.raises(DrillFailureError, match='проверки не прошли'):
        _build_report(
            source=_SOURCE,
            target=_TARGET,
            rows=1,
            dump_bytes=1,
            source_bytes=10,
            target_bytes=9,
            checks=[{'check': 'sentinel', 'status': 'failed'}],
            timings=timings,
        )


def test_build_report_includes_database_bytes() -> None:
    """Отчёт содержит размеры source и target для prod-like оценки."""
    timings = _Timings(backup=0.0, restore=0.0, replay=0.0, release=0.0, verify=0.0, rto=0.0)

    report = _build_report(
        source=_SOURCE,
        target=_TARGET,
        rows=1,
        dump_bytes=5,
        source_bytes=10,
        target_bytes=9,
        checks=[{'check': 'sentinel', 'status': 'ok'}],
        timings=timings,
    )

    assert report['database_bytes'] == {'source': 10, 'target': 9}


def test_release_runs_before_replay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Release приводит N-1 схему к head до replay удалений (есть app.research_tasks)."""
    dump = tmp_path / 'restore-drill.dump'
    dump.write_bytes(b'dump')
    order: list[str] = []

    class _Conn:
        def close(self) -> None:
            pass

    monkeypatch.setattr(rd, 'ROOT', tmp_path)
    monkeypatch.setenv(rd._SOURCE_ENV, _SOURCE)
    monkeypatch.setenv(rd._TARGET_ENV, _TARGET)
    monkeypatch.setattr(rd, '_require_distinct_databases', lambda source, target: None)
    monkeypatch.setattr(rd, '_ensure_source_ready', lambda source: None)
    monkeypatch.setattr(rd, '_ensure_target_empty', lambda target: None)
    monkeypatch.setattr(rd, 'psycopg', SimpleNamespace(connect=lambda source: _Conn()))
    monkeypatch.setattr(rd, '_seed', lambda conn, prefix, rows: None)
    monkeypatch.setattr(rd, '_write_deletion_ledger', lambda path, victim: None)
    monkeypatch.setattr(rd, '_backup', lambda source, backup_dir: dump)
    monkeypatch.setattr(rd, '_database_size', lambda dsn: 10)
    monkeypatch.setattr(rd, '_cleanup_source', lambda conn, prefix: None)
    monkeypatch.setattr(rd, '_restore', lambda target, dump, *, ledger_dir: order.append('restore'))
    monkeypatch.setattr(rd, '_release', lambda target: order.append('release'))
    monkeypatch.setattr(rd, '_replay', lambda target, ledger_dir: order.append('replay'))

    def _verify(target: str, *, prefix: str, rows: int) -> list[dict[str, object]]:
        order.append('verify')
        return []

    monkeypatch.setattr(rd, '_verify', _verify)
    monkeypatch.setattr(rd, '_build_report', lambda **kwargs: {'ok': True})

    rd._run(rd._parse_args(['--rows', '1']))

    assert order == ['restore', 'release', 'replay', 'verify']
