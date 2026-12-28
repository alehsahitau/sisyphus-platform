"""Unit-тесты `TARGET` и трёхветвевого runner'а изолированной E2E-БД."""

from __future__ import annotations

import sys
from typing import Any

import pytest
from scripts.dev import e2e_db, e2e_runner

_TARGET_ENV = 'SISYPHUS_E2E_DATABASE_URL'
_ADMIN_ENV = 'SISYPHUS_E2E_ADMIN_URL'
_TARGET_DSN = 'postgresql://target:target-secret@localhost:5432/sisyphus_e2e_42_abcdef123456'
_ADMIN_DSN = 'postgresql://admin:admin-secret@localhost:5432/postgres?sslmode=disable'
_DEV_DSN = 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev'
_MANAGED = 'sisyphus_e2e_42_abcdef123456'

_DB_ENV_KEYS = (
    _TARGET_ENV,
    _ADMIN_ENV,
    'DATABASE_URL',
    'PERSISTENCE_DSN',
    'MIGRATION_DATABASE_URL',
    'SISYPHUS_WORKER_LOCK_DSN',
    'SISYPHUS_LISTEN_DSN',
    'SISYPHUS_TEST_DATABASE_URL',
    'POSTGRES_PASSWORD',
    'PGPASSWORD',
)


def _clear_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _DB_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)


def test_default_target_runs_full_e2e_with_require_ui() -> None:
    assert e2e_runner.build_pytest_args('') == ('tests/e2e', '--require-ui')


def test_nodeid_target_replaces_default_path_and_keeps_require_ui() -> None:
    args = e2e_runner.build_pytest_args('tests/e2e/test_w3_hitl_ui.py::test_name')

    assert args == ('tests/e2e/test_w3_hitl_ui.py::test_name', '--require-ui')


def test_keyword_expression_keeps_spaces_and_prepends_e2e_dir() -> None:
    args = e2e_runner.build_pytest_args('-k visual or palette')

    assert args == ('tests/e2e', '-k', 'visual or palette', '--require-ui')


def test_marker_expression_strips_quotes() -> None:
    args = e2e_runner.build_pytest_args('-m "not visual"')

    assert args == ('tests/e2e', '-m', 'not visual', '--require-ui')


def test_generic_pytest_option_is_split() -> None:
    args = e2e_runner.build_pytest_args('-p no:cacheprovider')

    assert args == ('tests/e2e', '-p', 'no:cacheprovider', '--require-ui')


def test_multiple_nodeids_split_into_arguments() -> None:
    args = e2e_runner.build_pytest_args('tests/e2e/test_a.py::test_one tests/e2e/test_b.py::test_two')

    assert args == (
        'tests/e2e/test_a.py::test_one',
        'tests/e2e/test_b.py::test_two',
        '--require-ui',
    )


def test_dry_run_prints_pytest_command_without_db_env(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_db_env(monkeypatch)

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y', '--dry-run'])

    output = capsys.readouterr().out
    assert code == 0
    assert '-m pytest' in output
    assert 'tests/e2e/test_x.py::test_y' in output
    assert '--require-ui' in output


def test_main_runs_pytest_with_utf8_env_and_target_args(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv('DATABASE_URL', _DEV_DSN)
    captured: dict[str, object] = {}

    def _call(command: list[str], *, cwd: object, env: dict[str, str]) -> int:
        captured['command'] = command
        captured['cwd'] = cwd
        captured['env'] = env
        return 0

    monkeypatch.setattr(e2e_runner.subprocess, 'call', _call)

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 0
    command = captured['command']
    assert isinstance(command, list)
    assert command[-2:] == ['tests/e2e/test_x.py::test_y', '--require-ui']
    env = captured['env']
    assert isinstance(env, dict)
    assert env['PYTHONUTF8'] == '1'
    assert env['PYTHONIOENCODING'] == 'utf-8'
    assert env['DATABASE_URL'] == ''
    assert env[_TARGET_ENV] == ''
    assert env[_ADMIN_ENV] == ''
    assert 'dev-secret' not in '\n'.join(env.values())
    stderr = capsys.readouterr().err
    assert _TARGET_ENV in stderr
    assert _ADMIN_ENV in stderr


def test_target_env_uses_target_and_scrubs_dev_and_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_TARGET_ENV, _TARGET_DSN)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    monkeypatch.setenv('DATABASE_URL', _DEV_DSN)
    monkeypatch.setenv('PERSISTENCE_DSN', _DEV_DSN)
    monkeypatch.setenv('MIGRATION_DATABASE_URL', _DEV_DSN)
    monkeypatch.setenv('SISYPHUS_WORKER_LOCK_DSN', _DEV_DSN)
    monkeypatch.setenv('SISYPHUS_LISTEN_DSN', _DEV_DSN)
    monkeypatch.setenv('SISYPHUS_TEST_DATABASE_URL', 'postgresql://test:test-secret@localhost:5432/sisyphus_test')
    monkeypatch.setenv('POSTGRES_PASSWORD', 'dev-secret')
    monkeypatch.setenv('SISYPHUS_E2E_SLOW_SECONDS', '7')
    captured: dict[str, Any] = {}

    def _call(command: list[str], *, cwd: object, env: dict[str, str]) -> int:
        captured['command'] = command
        captured['cwd'] = cwd
        captured['env'] = env
        return 0

    monkeypatch.setattr(e2e_runner.subprocess, 'call', _call)

    code = e2e_runner.main(['--target', 'tests/e2e/test_w1_ux.py::test_x'])

    assert code == 0
    env = captured['env']
    assert env[_TARGET_ENV] == _TARGET_DSN
    for key in (
        'DATABASE_URL',
        'PERSISTENCE_DSN',
        'SISYPHUS_WORKER_LOCK_DSN',
        'SISYPHUS_LISTEN_DSN',
        'MIGRATION_DATABASE_URL',
        'SISYPHUS_TEST_DATABASE_URL',
        'POSTGRES_PASSWORD',
        _ADMIN_ENV,
    ):
        assert env[key] == '', key
    assert env['SISYPHUS_E2E_SLOW_SECONDS'] == '7'
    serialized = '\n'.join(env.values())
    for secret in ('dev-secret', 'admin-secret', 'test-secret'):
        assert secret not in serialized, secret


def test_target_matching_dev_identity_is_rejected_without_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_TARGET_ENV, 'postgresql://target:target-secret@localhost:5432/shared_db')
    monkeypatch.setenv('DATABASE_URL', 'postgresql://dev:dev-secret@localhost:5432/shared_db')
    called: list[object] = []
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: called.append(args) or 0)

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 2
    assert not called
    stderr = capsys.readouterr().err
    assert 'DATABASE_URL' in stderr
    assert 'shared_db' in stderr
    assert 'dev-secret' not in stderr
    assert 'target-secret' not in stderr


def test_target_dev_database_name_is_rejected_even_without_dev_env(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_TARGET_ENV, 'postgresql://target:target-secret@localhost:5432/sisyphus_dev')
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: pytest.fail('pytest must not run'))

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 2
    stderr = capsys.readouterr().err
    assert 'sisyphus_dev' in stderr
    assert 'target-secret' not in stderr


def test_admin_equal_dev_dsn_is_rejected_without_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _DEV_DSN)
    monkeypatch.setenv('DATABASE_URL', _DEV_DSN)
    monkeypatch.setattr(e2e_db, 'create_database', lambda *args: pytest.fail('must not create'))
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: pytest.fail('pytest must not run'))

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 2
    stderr = capsys.readouterr().err
    assert 'dev-secret' not in stderr
    assert _ADMIN_ENV in stderr


def _patch_admin_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    *,
    create_error: Exception | None = None,
    release_error: Exception | None = None,
    drop_error: Exception | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {}
    monkeypatch.setattr(e2e_db, 'new_database_name', lambda: _MANAGED)

    def _create(admin: str, name: str) -> None:
        events.append('create')
        state['create'] = (admin, name)
        if create_error is not None:
            raise create_error

    def _release(target: str) -> None:
        events.append('release')
        state['release'] = target
        if release_error is not None:
            raise release_error

    def _drop(admin: str, name: str) -> None:
        events.append('drop')
        state['drop'] = (admin, name)
        if drop_error is not None:
            raise drop_error

    monkeypatch.setattr(e2e_db, 'create_database', _create)
    monkeypatch.setattr(e2e_db, 'run_release', _release)
    monkeypatch.setattr(e2e_db, 'drop_database', _drop)
    return state


def test_admin_branch_creates_unique_release_runs_pytest_and_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    monkeypatch.setenv('DATABASE_URL', _DEV_DSN)
    events: list[str] = []
    state = _patch_admin_lifecycle(monkeypatch, events)
    captured: dict[str, Any] = {}

    def _call(command: list[str], *, cwd: object, env: dict[str, str]) -> int:
        events.append('pytest')
        captured['command'] = command
        captured['cwd'] = cwd
        captured['env'] = env
        return 0

    monkeypatch.setattr(e2e_runner.subprocess, 'call', _call)

    code = e2e_runner.main(['--target', 'tests/e2e/test_w1_ux.py::test_x'])

    assert code == 0
    assert events == ['create', 'release', 'pytest', 'drop']
    expected_target = 'postgresql://admin:admin-secret@localhost:5432/sisyphus_e2e_42_abcdef123456?sslmode=disable'
    assert state['create'] == (_ADMIN_DSN, _MANAGED)
    assert state['release'] == expected_target
    assert state['drop'] == (_ADMIN_DSN, _MANAGED)
    env = captured['env']
    assert env[_TARGET_ENV] == expected_target
    assert env['DATABASE_URL'] == ''
    assert env['PERSISTENCE_DSN'] == ''
    assert env[_ADMIN_ENV] == ''
    assert env['MIGRATION_DATABASE_URL'] == ''
    serialized = '\n'.join(env.values())
    assert 'dev-secret' not in serialized
    assert 'admin-secret' in expected_target  # target DSN получает креды admin URL
    assert 'sisyphus_dev' not in serialized


def test_admin_branch_preserves_pytest_failure_when_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    events: list[str] = []
    _patch_admin_lifecycle(
        monkeypatch,
        events,
        drop_error=RuntimeError(f'cleanup boom {_ADMIN_DSN}'),
    )
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: 4)

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 4
    assert events == ['create', 'release', 'drop']
    stderr = capsys.readouterr().err
    assert 'cleanup boom' in stderr
    assert 'admin-secret' not in stderr


def test_admin_branch_cleanup_failure_after_success_returns_nonzero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    events: list[str] = []
    _patch_admin_lifecycle(monkeypatch, events, drop_error=RuntimeError('drop failed'))
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: 0)

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 1
    assert events == ['create', 'release', 'drop']
    assert 'drop failed' in capsys.readouterr().err


def test_admin_branch_release_failure_skips_pytest_and_drops_db(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    events: list[str] = []
    _patch_admin_lifecycle(
        monkeypatch,
        events,
        release_error=e2e_db.E2EDatabaseReleaseError(97),
    )
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: pytest.fail('pytest must not run'))

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 97
    assert events == ['create', 'release', 'drop']
    stderr = capsys.readouterr().err
    assert '97' in stderr
    assert 'admin-secret' not in stderr


def test_admin_branch_create_failure_does_not_drop_or_run_pytest(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    events: list[str] = []
    _patch_admin_lifecycle(
        monkeypatch,
        events,
        create_error=RuntimeError(f'create failed for {_ADMIN_DSN}'),
    )
    monkeypatch.setattr(e2e_runner.subprocess, 'call', lambda *args, **kwargs: pytest.fail('pytest must not run'))

    code = e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y'])

    assert code == 2
    assert events == ['create']
    stderr = capsys.readouterr().err
    assert 'create failed' in stderr
    assert 'admin-secret' not in stderr


def test_build_child_env_sets_only_e2e_target_and_shadows_dev() -> None:
    env = e2e_runner.build_child_env(
        _TARGET_DSN,
        environ={
            'DATABASE_URL': _DEV_DSN,
            'PERSISTENCE_DSN': _DEV_DSN,
            'SISYPHUS_E2E_ADMIN_URL': _ADMIN_DSN,
            'SISYPHUS_E2E_SLOW_SECONDS': '3',
        },
    )

    assert env['SISYPHUS_E2E_DATABASE_URL'] == _TARGET_DSN
    assert env['DATABASE_URL'] == ''
    assert env['PERSISTENCE_DSN'] == ''
    assert env['SISYPHUS_E2E_ADMIN_URL'] == ''
    assert env['SISYPHUS_E2E_SLOW_SECONDS'] == '3'
    assert 'dev-secret' not in '\n'.join(env.values())
    assert 'admin-secret' not in '\n'.join(env.values())


def test_dry_run_does_not_touch_admin_database(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_db_env(monkeypatch)
    monkeypatch.setenv(_ADMIN_ENV, _ADMIN_DSN)
    monkeypatch.setattr(e2e_db, 'create_database', lambda *args: pytest.fail('dry-run must not create'))

    code = e2e_runner.main(['--target', '-k x', '--dry-run'])

    assert code == 0
    output = capsys.readouterr().out
    assert 'tests/e2e' in output
    assert '-k x' in output
    assert '--require-ui' in output
    assert 'admin-secret' not in output


def test_pytest_command_uses_current_interpreter(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_db_env(monkeypatch)
    captured: list[list[str]] = []

    def _call(command: list[str], *, cwd: object, env: dict[str, str]) -> int:
        del cwd, env
        captured.append(command)
        return 0

    monkeypatch.setattr(e2e_runner.subprocess, 'call', _call)

    assert e2e_runner.main(['--target', 'tests/e2e/test_x.py::test_y']) == 0
    assert captured[0][:3] == [sys.executable, '-m', 'pytest']
