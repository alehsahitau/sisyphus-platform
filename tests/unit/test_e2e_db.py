"""Unit-тесты изолированной E2E-БД: имена, guard, scrub env, CREATE/DROP и release."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

import pytest
from scripts.dev import e2e_db

if TYPE_CHECKING:
    from pathlib import Path

_TARGET = 'postgresql://target:target-secret@localhost:5432/sisyphus_e2e_42_abcdef123456'
_DEV = 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev'
_ADMIN = 'postgresql://admin:admin-secret@localhost:5432/postgres?sslmode=disable'
_MANAGED = 'sisyphus_e2e_123_abcdef012345'


def test_normalize_plain_dsn_and_identity() -> None:
    asyncpg = 'postgresql+asyncpg://u:p@localhost:5432/sisyphus_e2e_1_abcdef12'
    psycopg = 'postgresql+psycopg://u:p@LOCALHOST/sisyphus_e2e_1_abcdef12?sslmode=disable'

    assert e2e_db.normalize_plain_dsn(asyncpg) == ('postgresql://u:p@localhost:5432/sisyphus_e2e_1_abcdef12')
    assert e2e_db.database_identity(asyncpg) == ('localhost', '5432', 'sisyphus_e2e_1_abcdef12')
    assert e2e_db.database_identity(psycopg) == e2e_db.database_identity(asyncpg)
    assert e2e_db.database_identity('sqlite:///tmp/x.db') is None
    assert e2e_db.database_identity('postgresql://u:p@localhost:5432/') is None
    assert e2e_db.database_identity('') is None


def test_new_database_name_is_unique_lowercase_hex_and_fits_identifier() -> None:
    first = e2e_db.new_database_name(pid=4242, suffix='ABCDEF012345')
    second = e2e_db.new_database_name(pid=4242)

    assert first == 'sisyphus_e2e_4242_abcdef012345'
    assert second.startswith('sisyphus_e2e_4242_')
    assert second != first
    assert second == second.lower()
    assert len(second.encode('utf-8')) <= 63
    assert e2e_db.is_managed_database_name(first)
    with pytest.raises(ValueError, match='hex-строкой'):
        e2e_db.new_database_name(pid=1, suffix='short')
    with pytest.raises(ValueError, match='hex-строкой'):
        e2e_db.new_database_name(pid=1, suffix='zzzzzzzzzzzz')
    with pytest.raises(ValueError, match='положительным'):
        e2e_db.new_database_name(pid=0)
    with pytest.raises(ValueError, match='положительным'):
        e2e_db.new_database_name(pid=-3)


def test_managed_name_guard_rejects_dev_and_arbitrary_databases() -> None:
    assert e2e_db.is_managed_database_name(_MANAGED)
    for name in ('sisyphus_dev', 'postgres', 'sisyphus_e2e_1', 'sisyphus_e2e_x_abcdef12', 'SISYPHUS_E2E_1_ABCDEF12'):
        assert not e2e_db.is_managed_database_name(name), name
    for name in ('sisyphus_dev', 'postgres'):
        with pytest.raises(e2e_db.E2EDatabaseConfigError):
            e2e_db.with_database_name(_ADMIN, name)
        with pytest.raises(e2e_db.E2EDatabaseConfigError):
            e2e_db.create_database(_ADMIN, name)
        with pytest.raises(e2e_db.E2EDatabaseConfigError):
            e2e_db.drop_database(_ADMIN, name)


def test_with_database_name_preserves_credentials_host_port_and_query() -> None:
    target = e2e_db.with_database_name(_ADMIN, _MANAGED)

    assert target == ('postgresql://admin:admin-secret@localhost:5432/sisyphus_e2e_123_abcdef012345?sslmode=disable')
    assert e2e_db.database_identity(target) == ('localhost', '5432', _MANAGED)


def test_target_and_admin_env_are_normalized_without_dotenv() -> None:
    assert e2e_db.target_dsn_from_env({'SISYPHUS_E2E_DATABASE_URL': f' {_TARGET} '}) == _TARGET
    assert e2e_db.admin_dsn_from_env({'SISYPHUS_E2E_ADMIN_URL': _ADMIN}) == _ADMIN
    assert e2e_db.target_dsn_from_env({'DATABASE_URL': _DEV}) == ''
    assert e2e_db.admin_dsn_from_env({'DATABASE_URL': _DEV}) == ''
    assert e2e_db.target_dsn_from_env({'sisyphus_e2e_database_url': _TARGET}) == _TARGET


def test_resolve_dev_dsn_reads_process_env_only_when_requested() -> None:
    assert e2e_db.resolve_dev_dsn({'DATABASE_URL': _DEV}, use_dotenv=False) == _DEV
    assert e2e_db.resolve_dev_dsn({}, use_dotenv=False) == ''
    assert e2e_db.resolve_dev_dsn({'DATABASE_URL': 'postgresql+asyncpg://u:p@h/db'}, use_dotenv=False) == (
        'postgresql://u:p@h/db'
    )


def test_ensure_target_not_dev_rejects_same_identity_and_dev_name() -> None:
    e2e_db.ensure_target_not_dev(_TARGET, environ={'DATABASE_URL': _DEV}, use_dotenv=False)

    with pytest.raises(e2e_db.E2EDevDatabaseError):
        e2e_db.ensure_target_not_dev(
            'postgresql://other:secret@localhost:5432/sisyphus_dev',
            environ={'DATABASE_URL': _DEV},
            use_dotenv=False,
        )
    with pytest.raises(e2e_db.E2EDevDatabaseError):
        e2e_db.ensure_target_not_dev(
            'postgresql+asyncpg://different:secret@localhost:5432/sisyphus_dev',
            environ={'DATABASE_URL': 'postgresql+asyncpg://dev:secret@localhost:5432/sisyphus_dev'},
            use_dotenv=False,
        )
    with pytest.raises(e2e_db.E2EDatabaseConfigError):
        e2e_db.ensure_target_not_dev('sqlite:///tmp/e2e.db', environ={}, use_dotenv=False)
    with pytest.raises(e2e_db.E2EDatabaseConfigError):
        e2e_db.ensure_target_not_dev(_ADMIN, environ={'SISYPHUS_E2E_ADMIN_URL': _ADMIN}, use_dotenv=False)


def test_ensure_admin_not_dev_rejects_dev_dsn_and_allows_maintenance_db() -> None:
    e2e_db.ensure_admin_not_dev(_ADMIN, environ={'DATABASE_URL': _DEV}, use_dotenv=False)

    with pytest.raises(e2e_db.E2EDevDatabaseError):
        e2e_db.ensure_admin_not_dev(_DEV, environ={'DATABASE_URL': _DEV}, use_dotenv=False)
    with pytest.raises(e2e_db.E2EDevDatabaseError):
        e2e_db.ensure_admin_not_dev(
            'postgresql://other:secret@localhost:5432/sisyphus_dev',
            environ={'DATABASE_URL': _DEV},
            use_dotenv=False,
        )
    with pytest.raises(e2e_db.E2EDatabaseConfigError):
        e2e_db.ensure_admin_not_dev('not-a-dsn', environ={}, use_dotenv=False)


def test_scrub_db_env_leaves_only_target_dsn_and_preserves_non_db_e2e_flags() -> None:
    environ = {
        'DATABASE_URL': _DEV,
        'PERSISTENCE_DSN': 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev',
        'MIGRATION_DATABASE_URL': 'postgresql://migrator:migrator-secret@localhost:5432/sisyphus_dev',
        'SISYPHUS_WORKER_LOCK_DSN': _DEV,
        'SISYPHUS_LISTEN_DSN': _DEV,
        'SISYPHUS_TEST_DATABASE_URL': 'postgresql://test:test-secret@localhost:5432/sisyphus_test',
        'SISYPHUS_E2E_ADMIN_URL': _ADMIN,
        'SISYPHUS_E2E_REBUILD': '1',
        'SISYPHUS_E2E_SLOW_SECONDS': '5',
        'POSTGRES_PASSWORD': 'dev-secret',
        'PGPASSWORD': 'dev-secret',
        'RUNTIME_DB_USER': 'sisyphus_owner',
        'RESTORE_DRILL_SOURCE_DATABASE_URL': 'postgresql://drill:drill-secret@localhost:5432/src',
        'PHOENIX_SQL_DATABASE_URL': 'postgresql://phoenix:phoenix@localhost:5432/phoenix',
        'CUSTOM_DSN': 'postgresql://custom:custom-secret@localhost:5432/custom',
        'PATH': '/usr/bin',
    }

    scrubbed = e2e_db.scrub_db_env(environ, target_dsn=_TARGET)

    assert scrubbed['DATABASE_URL'] == _TARGET
    assert scrubbed['PERSISTENCE_DSN'] == _TARGET
    assert scrubbed['SISYPHUS_WORKER_LOCK_DSN'] == _TARGET
    assert scrubbed['SISYPHUS_LISTEN_DSN'] == _TARGET
    assert scrubbed['SISYPHUS_E2E_DATABASE_URL'] == _TARGET
    assert scrubbed['SISYPHUS_E2E_ADMIN_URL'] == ''
    assert scrubbed['MIGRATION_DATABASE_URL'] == ''
    assert scrubbed['SISYPHUS_TEST_DATABASE_URL'] == ''
    assert scrubbed['POSTGRES_PASSWORD'] == ''
    assert 'PGPASSWORD' not in scrubbed
    assert 'RUNTIME_DB_USER' in scrubbed
    assert scrubbed['RUNTIME_DB_USER'] == ''
    assert scrubbed['RESTORE_DRILL_SOURCE_DATABASE_URL'] == ''
    assert scrubbed['PHOENIX_SQL_DATABASE_URL'] == ''
    assert scrubbed['SISYPHUS_E2E_REBUILD'] == '1'
    assert scrubbed['SISYPHUS_E2E_SLOW_SECONDS'] == '5'
    assert scrubbed['PATH'] == '/usr/bin'
    assert 'CUSTOM_DSN' not in scrubbed
    serialized = '\n'.join(scrubbed.values())
    for secret in ('dev-secret', 'admin-secret', 'migrator-secret', 'test-secret', 'drill-secret', 'custom-secret'):
        assert secret not in serialized, secret


def test_scrub_db_env_without_runtime_target_keeps_only_e2e_env() -> None:
    scrubbed = e2e_db.scrub_db_env(
        {'DATABASE_URL': _DEV, 'SISYPHUS_E2E_ADMIN_URL': _ADMIN, 'PATH': '/usr/bin'},
        target_dsn=_TARGET,
        runtime_target=False,
    )

    assert scrubbed['SISYPHUS_E2E_DATABASE_URL'] == _TARGET
    assert scrubbed['DATABASE_URL'] == ''
    assert scrubbed['PERSISTENCE_DSN'] == ''
    assert scrubbed['SISYPHUS_WORKER_LOCK_DSN'] == ''
    assert scrubbed['SISYPHUS_LISTEN_DSN'] == ''
    assert scrubbed['SISYPHUS_E2E_ADMIN_URL'] == ''
    assert scrubbed['PATH'] == '/usr/bin'
    assert 'dev-secret' not in '\n'.join(scrubbed.values())


def test_scrub_db_env_without_target_has_no_db_values() -> None:
    scrubbed = e2e_db.scrub_db_env(
        {'DATABASE_URL': _DEV, 'SISYPHUS_E2E_DATABASE_URL': _TARGET, 'SISYPHUS_E2E_SLOW_SECONDS': '3'},
        target_dsn=None,
    )

    assert scrubbed['DATABASE_URL'] == ''
    assert scrubbed['PERSISTENCE_DSN'] == ''
    assert scrubbed['SISYPHUS_WORKER_LOCK_DSN'] == ''
    assert scrubbed['SISYPHUS_LISTEN_DSN'] == ''
    assert scrubbed['SISYPHUS_E2E_DATABASE_URL'] == ''
    assert scrubbed['SISYPHUS_E2E_ADMIN_URL'] == ''
    assert scrubbed['SISYPHUS_E2E_SLOW_SECONDS'] == '3'
    assert 'dev-secret' not in '\n'.join(scrubbed.values())
    assert 'target-secret' not in '\n'.join(scrubbed.values())


class _FakeConnection:
    def __init__(self, calls: list[tuple[Any, Any]]) -> None:
        self._calls = calls

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def execute(self, query: Any, params: Any = None) -> None:
        self._calls.append((query, params))


def _rendered(query: Any) -> str:
    if hasattr(query, 'as_string'):
        return str(query.as_string(None))
    return str(query)


def test_create_database_uses_quoted_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    connects: list[tuple[str, bool]] = []

    def _connect(dsn: str, *, autocommit: bool = False) -> _FakeConnection:
        connects.append((dsn, autocommit))
        return _FakeConnection(calls)

    monkeypatch.setattr(e2e_db.psycopg, 'connect', _connect)

    e2e_db.create_database(_ADMIN, _MANAGED)

    assert connects == [(_ADMIN, True)]
    assert [(_rendered(query), params) for query, params in calls] == [(f'CREATE DATABASE "{_MANAGED}"', None)]


def test_drop_database_terminates_sessions_and_forces_drop_only_target(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, Any]] = []
    connects: list[tuple[str, bool]] = []

    def _connect(dsn: str, *, autocommit: bool = False) -> _FakeConnection:
        connects.append((dsn, autocommit))
        return _FakeConnection(calls)

    monkeypatch.setattr(e2e_db.psycopg, 'connect', _connect)

    e2e_db.drop_database(_ADMIN, _MANAGED)

    assert connects == [(_ADMIN, True)]
    assert len(calls) == 2
    terminate_query, terminate_params = calls[0]
    assert 'pg_terminate_backend' in str(terminate_query)
    assert terminate_params == (_MANAGED,)
    assert _rendered(calls[1][0]) == f'DROP DATABASE IF EXISTS "{_MANAGED}" WITH (FORCE)'


def test_run_release_uses_clean_target_env_and_reports_code(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def _run(command: list[str], **kwargs: Any) -> Any:
        captured['command'] = command
        captured.update(kwargs)
        return type('Completed', (), {'returncode': 0})()

    environ = {'DATABASE_URL': _DEV, 'SISYPHUS_E2E_ADMIN_URL': _ADMIN, 'PATH': '/bin'}
    e2e_db.run_release(_TARGET, environ=environ, root=tmp_path, run=_run)

    assert captured['command'] == [sys.executable, '-m', 'scripts.db.db_release']
    assert captured['cwd'] == tmp_path
    assert captured['check'] is False
    env = captured['env']
    assert env['DATABASE_URL'] == _TARGET
    assert env['PERSISTENCE_DSN'] == _TARGET
    assert env['PYTHONUTF8'] == '1'
    assert env['SISYPHUS_E2E_ADMIN_URL'] == ''
    assert env['MIGRATION_DATABASE_URL'] == ''
    assert 'dev-secret' not in '\n'.join(env.values())
    assert 'admin-secret' not in '\n'.join(env.values())

    def _fail(command: list[str], **kwargs: Any) -> Any:
        del command, kwargs
        return type('Completed', (), {'returncode': 97})()

    with pytest.raises(e2e_db.E2EDatabaseReleaseError) as error:
        e2e_db.run_release(_TARGET, environ=environ, root=tmp_path, run=_fail)
    assert error.value.returncode == 97
    assert '97' in str(error.value)


def test_skip_hint_message_mentions_isolated_db_contract() -> None:
    base = e2e_db.skip_hint_message({})
    admin = e2e_db.skip_hint_message({'SISYPHUS_E2E_ADMIN_URL': _ADMIN})

    assert 'SISYPHUS_E2E_DATABASE_URL' in base
    assert 'SISYPHUS_E2E_ADMIN_URL' in base
    assert 'dev' in base
    assert 'scripts.dev.e2e_runner' in base
    assert 'SISYPHUS_E2E_ADMIN_URL' in admin
    assert 'scripts.dev.e2e_runner' in admin
    assert 'admin-secret' not in base + admin
