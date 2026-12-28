"""Restore drill: чистые проверки DSN, seed-набора и санитизации."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from scripts.db.restore_drill import (
    _CRITICAL_TABLES,
    _REQUIRED_SOURCE_TABLES,
    ROOT,
    DrillConfigError,
    DrillFailureError,
    _build_report,
    _database_name,
    _dataset,
    _ensure_source_ready,
    _parse_args,
    _require_distinct_databases,
    _resolve_pg_client_container,
    _run,
    _run_script,
    _sanitize_message,
    _Timings,
    _wsl_path,
)

_SOURCE = 'postgresql://user:secret@db:5432/sisyphus_src'
_TARGET = 'postgresql://user:secret@db:5432/sisyphus_restore'


def test_critical_tables_include_user_secrets_vault() -> None:
    """Restore drill проверяет наличие таблицы Secret Vault в восстановленной БД."""
    assert 'app.user_secrets' in _CRITICAL_TABLES


def test_source_ready_accepts_n_minus_one_without_new_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Source N-1 без таблиц последних миграций готов к dump; они появятся после release."""
    checked: list[str] = []

    class _FakeCursor:
        value: object = None

        def __enter__(self) -> _FakeCursor:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
            if 'app.schema_migrations' in sql and not params:
                self.value = True
                return
            table = str(params[0]) if params else ''
            checked.append(table)
            self.value = True if table in _REQUIRED_SOURCE_TABLES else None

        def fetchone(self) -> tuple[object]:
            return (self.value,)

    class _FakeConnection:
        read_only = False

        def __enter__(self) -> _FakeConnection:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def cursor(self) -> _FakeCursor:
            return _FakeCursor()

    monkeypatch.setattr('scripts.db.restore_drill.psycopg.connect', lambda dsn: _FakeConnection())

    _ensure_source_ready(_SOURCE)

    assert set(checked) == set(_REQUIRED_SOURCE_TABLES)
    assert 'app.fork_groups' not in checked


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


def test_resolve_pg_client_container_uses_explicit_or_compose_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный контейнер не переопределяется; иначе берётся id сервиса `db`."""
    monkeypatch.setenv('SISYPHUS_PG_CLIENT_CONTAINER', 'explicit-client')
    assert _resolve_pg_client_container() == 'explicit-client'

    monkeypatch.delenv('SISYPHUS_PG_CLIENT_CONTAINER')
    monkeypatch.delenv('SISYPHUS_RESTORE_DRILL_NO_PG_CLIENT', raising=False)
    captured: dict[str, object] = {}

    def _fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured['argv'] = args[0]
        captured.update(kwargs)
        return subprocess.CompletedProcess(args=['docker'], returncode=0, stdout='container-id\n', stderr='')

    def _fake_which(name: str) -> str | None:
        if name in {'docker', 'docker.exe'}:
            return name
        return None

    monkeypatch.setattr('scripts.db.restore_drill.shutil.which', _fake_which)
    monkeypatch.setattr('scripts.db.restore_drill.subprocess.run', _fake_run)

    assert _resolve_pg_client_container() == 'container-id'
    assert captured['cwd'] == ROOT
    argv = captured['argv']
    assert isinstance(argv, list)
    assert 'compose' in argv
    assert argv[-3:] == ['ps', '-q', 'db']


def test_resolve_pg_client_container_opt_out_and_missing_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-out и отсутствие docker не роняют drill: остаётся host-клиент."""
    monkeypatch.delenv('SISYPHUS_PG_CLIENT_CONTAINER', raising=False)
    monkeypatch.setenv('SISYPHUS_RESTORE_DRILL_NO_PG_CLIENT', '1')
    assert _resolve_pg_client_container() == ''

    monkeypatch.delenv('SISYPHUS_RESTORE_DRILL_NO_PG_CLIENT')
    monkeypatch.setattr('scripts.db.restore_drill.shutil.which', lambda name: None)
    assert _resolve_pg_client_container() == ''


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


def test_drill_releases_before_replay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Release идёт до replay: дамп N-1 получает таблицы, нужные удалению аккаунта."""
    calls: list[str] = []

    def fake_backup(_source: str, backup_dir: Path) -> Path:
        calls.append('backup')
        path = backup_dir / 'sisyphus_test.dump'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'dump')
        return path

    def fake_restore(_target: str, _dump: Path, *, ledger_dir: Path) -> None:
        del ledger_dir
        calls.append('restore')

    def fake_release(_target: str) -> None:
        calls.append('release')

    def fake_replay(_target: str, _ledger_dir: Path) -> None:
        calls.append('replay')

    def fake_verify(_target: str, *, prefix: str, rows: int) -> list[dict[str, object]]:
        del prefix, rows
        calls.append('verify')
        return [{'check': 'ok', 'status': 'ok'}]

    class FakeConnection:
        def close(self) -> None:
            calls.append('close')

    monkeypatch.setenv('RESTORE_DRILL_SOURCE_DATABASE_URL', _SOURCE)
    monkeypatch.setenv('RESTORE_DRILL_TARGET_DATABASE_URL', _TARGET)
    monkeypatch.setattr('scripts.db.restore_drill.ROOT', tmp_path)
    monkeypatch.setattr('scripts.db.restore_drill._require_distinct_databases', lambda source, target: None)
    monkeypatch.setattr('scripts.db.restore_drill._ensure_source_ready', lambda dsn: None)
    monkeypatch.setattr('scripts.db.restore_drill._ensure_target_empty', lambda dsn: None)
    monkeypatch.setattr('scripts.db.restore_drill._seed', lambda conn, prefix, rows: None)
    monkeypatch.setattr('scripts.db.restore_drill._cleanup_source', lambda conn, prefix: None)
    monkeypatch.setattr('scripts.db.restore_drill.psycopg.connect', lambda dsn: FakeConnection())
    monkeypatch.setattr('scripts.db.restore_drill._backup', fake_backup)
    monkeypatch.setattr('scripts.db.restore_drill._restore', fake_restore)
    monkeypatch.setattr('scripts.db.restore_drill._release', fake_release)
    monkeypatch.setattr('scripts.db.restore_drill._replay', fake_replay)
    monkeypatch.setattr('scripts.db.restore_drill._verify', fake_verify)
    monkeypatch.setattr('scripts.db.restore_drill._database_size', lambda dsn: 10)

    report = _run(_parse_args(['--rows', '1']))

    assert calls == ['backup', 'restore', 'release', 'replay', 'verify', 'close']
    assert report['status'] == 'ok'


def test_drill_with_dump_skips_replay_after_release(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Готовый dump без seed проходит release и проверки, не вызывая replay."""
    calls: list[str] = []
    dump = tmp_path / 'ready.dump'
    dump.write_bytes(b'dump')

    def fake_restore(_target: str, _dump: Path, *, ledger_dir: Path) -> None:
        del ledger_dir
        calls.append('restore')

    def fake_release(_target: str) -> None:
        calls.append('release')

    def fake_verify(_target: str, *, prefix: str, rows: int) -> list[dict[str, object]]:
        del prefix, rows
        calls.append('verify')
        return [{'check': 'ok', 'status': 'ok'}]

    def forbidden_backup(_source: str, _backup_dir: Path) -> Path:
        raise AssertionError('backup не вызывается при --dump')

    def forbidden_replay(_target: str, _ledger_dir: Path) -> None:
        raise AssertionError('replay не вызывается без --rows')

    monkeypatch.setenv('RESTORE_DRILL_SOURCE_DATABASE_URL', _SOURCE)
    monkeypatch.setenv('RESTORE_DRILL_TARGET_DATABASE_URL', _TARGET)
    monkeypatch.setattr('scripts.db.restore_drill.ROOT', tmp_path)
    monkeypatch.setattr('scripts.db.restore_drill._require_distinct_databases', lambda source, target: None)
    monkeypatch.setattr('scripts.db.restore_drill._ensure_source_ready', lambda dsn: None)
    monkeypatch.setattr('scripts.db.restore_drill._ensure_target_empty', lambda dsn: None)
    monkeypatch.setattr('scripts.db.restore_drill._backup', forbidden_backup)
    monkeypatch.setattr('scripts.db.restore_drill._restore', fake_restore)
    monkeypatch.setattr('scripts.db.restore_drill._release', fake_release)
    monkeypatch.setattr('scripts.db.restore_drill._replay', forbidden_replay)
    monkeypatch.setattr('scripts.db.restore_drill._verify', fake_verify)
    monkeypatch.setattr('scripts.db.restore_drill._database_size', lambda dsn: 10)

    report = _run(_parse_args(['--dump', str(dump)]))

    assert calls == ['restore', 'release', 'verify']
    assert report['rows'] == 0
