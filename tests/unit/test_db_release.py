"""Контракт release-скрипта БД без запуска миграций."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import scripts.db.db_release as release
from scripts.db.db_release import RELEASE_LOCK_KEY, _plain_dsn


def test_direct_invocation_imports_src_layout_without_pytest_path() -> None:
    """Прямой запуск скрипта не требует pytest-`pythonpath` для импорта `src`.

    CI и Makefile вызывают `uv run python scripts/db/db_release.py`: интерпретатор
    кладёт в sys.path каталог скрипта, а не корень репозитория. Без bootstrap
    прямой запуск падает на `from src...` ещё до работы с БД.
    """
    root = Path(__file__).resolve().parents[2]
    code = (
        'import sys\n'
        'from pathlib import Path\n'
        f'root = Path(r"{root}")\n'
        'sys.path = [p for p in sys.path if p and Path(p).resolve() != root]\n'
        'sys.path.insert(0, str(root / "scripts" / "db"))\n'
        'import db_release\n'
        'print("IMPORT_OK")\n'
    )
    proc = subprocess.run(  # noqa: S603 - команда собирается из путей репозитория, недоверенный ввод не участвует
        [sys.executable, '-c', code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(root / 'scripts' / 'db'),
        env={**os.environ, 'PYTHONPATH': ''},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert 'IMPORT_OK' in proc.stdout


def test_release_lock_is_distinct_from_worker_and_retention() -> None:
    """Release не должен пересекаться с single-worker и retention advisory keys."""
    assert RELEASE_LOCK_KEY == (72401, 30)
    assert RELEASE_LOCK_KEY != (72401, 21)
    assert RELEASE_LOCK_KEY not in {(72401, key) for key in range(1, 20)}


def test_release_dsn_normalizes_driver_and_adds_search_path() -> None:
    """psql получает обычный postgresql-URI с явным search_path."""
    dsn = _plain_dsn('postgresql+asyncpg://user:pass@localhost:5432/sisyphus_dev')

    assert dsn.startswith('postgresql://user:pass@localhost:5432/sisyphus_dev?')
    assert 'search_path%3Dlanggraph%2Cpublic' in dsn


def test_release_dsn_ignores_removed_schema_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Старый `PERSISTENCE_SCHEMA_NAME` не влияет на release: схема фиксирована."""
    monkeypatch.setenv('PERSISTENCE_SCHEMA_NAME', 'evil')
    dsn = _plain_dsn('postgresql://user:pass@localhost:5432/sisyphus_dev')

    assert 'search_path%3Dlanggraph%2Cpublic' in dsn
    assert 'evil' not in dsn


def test_release_grant_schemas_use_canonical_langgraph() -> None:
    """Release выдаёт DML на app, канонический langgraph и public для расширений."""
    assert release._GRANT_SCHEMAS == ('app', 'langgraph', 'public')


def _fake_which(mapping: dict[str, str]) -> Any:
    """Инъекция поиска исполняемых файлов без обращения к реальному PATH."""

    def _which(name: str) -> str | None:
        return mapping.get(name)

    return _which


def test_migration_command_uses_posix_tools_on_linux(tmp_path: Path) -> None:
    """Linux/CI запускают db_manager.sh через sh и psql из PATH."""
    command = release._migration_command(
        'postgresql://release/db',
        platform='linux',
        which=_fake_which({'sh': '/bin/sh', 'psql': '/usr/bin/psql'}),
        root=tmp_path,
        environ={'PATH': '/usr/bin'},
    )

    assert command.argv == ['/bin/sh', str(tmp_path / 'scripts' / 'db' / 'db_manager.sh'), 'setup']
    assert command.env['DATABASE_URL'] == 'postgresql://release/db'
    assert command.env['DB_MODE'] == 'direct'
    assert command.stdin is None


def test_windows_migration_command_runs_setup_through_wsl(tmp_path: Path) -> None:
    """Windows-хост выполняет миграции в WSL с DSN на stdin, а не через env."""
    command = release._migration_command(
        'postgresql://release/db',
        platform='win32',
        which=_fake_which({'wsl.exe': r'C:\Windows\System32\wsl.exe'}),
        root=tmp_path,
        environ={'PATH': 'C:/Windows'},
    )

    assert command.argv[:6] == [r'C:\Windows\System32\wsl.exe', '-d', 'Ubuntu', '--cd', str(tmp_path), '-e']
    assert command.argv[6:] == ['sh', '-c', release._WSL_SETUP_SCRIPT]
    assert command.stdin == 'postgresql://release/db\n'
    assert 'DATABASE_URL' not in command.env
    # Инфраструктурные сбои WSL-обёртка ловит до первого SQL.
    assert 'command -v psql' in release._WSL_SETUP_SCRIPT
    assert 'read -r DATABASE_URL' in release._WSL_SETUP_SCRIPT
    assert 'tr -d' in release._WSL_SETUP_SCRIPT


def test_windows_migration_command_strips_dsn_from_child_env(tmp_path: Path) -> None:
    """DSN не остаётся в environment block wsl.exe: пароль читается другими процессами."""
    command = release._migration_command(
        'postgresql://release/secret',
        platform='win32',
        which=_fake_which({'wsl.exe': 'wsl.exe'}),
        root=tmp_path,
        environ={
            'DATABASE_URL': 'postgresql://a',
            'database_url': 'postgresql://b',
            'MIGRATION_DATABASE_URL': 'postgresql://c',
            'migration_database_url': 'postgresql://d',
            'PERSISTENCE_DSN': 'postgresql://e',
            'persistence_dsn': 'postgresql://f',
            'PATH': 'C:/Windows',
        },
    )

    assert set(command.env) == {'PATH'}
    assert command.stdin == 'postgresql://release/secret\n'


def test_windows_migration_command_honours_distro_override(tmp_path: Path) -> None:
    """Default-дистрибутив docker-desktop не подходит: выбор задаётся окружением."""
    command = release._migration_command(
        'postgresql://release/db',
        platform='win32',
        which=_fake_which({'wsl.exe': 'wsl.exe'}),
        root=tmp_path,
        environ={release._WSL_DISTRO_ENV: 'Debian'},
    )

    assert command.argv[1:3] == ['-d', 'Debian']


def test_windows_migration_command_requires_wsl(tmp_path: Path) -> None:
    """Без wsl.exe release падает явно, а не ищет несуществующий Windows sh."""
    with pytest.raises(RuntimeError, match='WSL'):
        release._migration_command(
            'postgresql://release/db',
            platform='win32',
            which=_fake_which({}),
            root=tmp_path,
            environ={},
        )


def test_posix_migration_command_requires_tools(tmp_path: Path) -> None:
    """POSIX-путь различает отсутствие sh и psql разными сообщениями."""
    with pytest.raises(RuntimeError, match='POSIX sh'):
        release._migration_command(
            'postgresql://release/db',
            platform='linux',
            which=_fake_which({}),
            root=tmp_path,
            environ={},
        )

    with pytest.raises(RuntimeError, match='psql'):
        release._migration_command(
            'postgresql://release/db',
            platform='linux',
            which=_fake_which({'sh': '/bin/sh'}),
            root=tmp_path,
            environ={},
        )


def test_run_migrations_passes_dsn_on_stdin(monkeypatch: Any) -> None:
    """Выбранная команда исполняется с stdin, encoding и проверкой кода возврата."""
    calls: list[dict[str, Any]] = []

    def _run(argv: list[str], **kwargs: Any) -> None:
        calls.append({'argv': argv, **kwargs})

    command = release._MigrationCommand(argv=['wsl.exe'], env={'PATH': 'C:/Windows'}, stdin='dsn\n')
    monkeypatch.setattr(release, '_migration_command', lambda _dsn: command)
    monkeypatch.setattr(release.subprocess, 'run', _run)

    release._run_migrations('postgresql://release/db')

    assert calls == [
        {
            'argv': ['wsl.exe'],
            'cwd': release.ROOT,
            'env': {'PATH': 'C:/Windows'},
            'input': 'dsn\n',
            'text': True,
            'encoding': 'utf-8',
            'check': True,
        }
    ]


@pytest.mark.parametrize('returncode', [97, 98])
def test_run_migrations_propagates_wrapper_exit_code(monkeypatch: Any, returncode: int) -> None:
    """Коды обёртки 97/98 доходят до вызывающего уровня, а не тонут в трейсбэке."""
    command = release._MigrationCommand(
        argv=[sys.executable, '-c', f'import sys; sys.exit({returncode})'],
        env={},
    )
    monkeypatch.setattr(release, '_migration_command', lambda _dsn: command)

    with pytest.raises(release._MigrationError) as excinfo:
        release._run_migrations('postgresql://release/db')

    assert excinfo.value.returncode == returncode


def test_main_sanitizes_unexpected_exception(monkeypatch: Any, capsys: Any) -> None:
    """Неожиданная ошибка release санитизирует DSN/пароль и возвращает код, а не traceback."""
    dsn = 'postgresql://release:super-secret@db:5432/sisyphus'
    monkeypatch.setattr(release, 'load_env_file', lambda: None)
    monkeypatch.setenv('DATABASE_URL', dsn)
    monkeypatch.delenv('MIGRATION_DATABASE_URL', raising=False)

    async def _failed() -> int:
        raise ValueError(f'не удалось открыть {dsn}')

    monkeypatch.setattr(release, '_release', _failed)

    code = release.main()
    stderr = capsys.readouterr().err

    assert code == 1
    assert 'ValueError' in stderr
    assert 'super-secret' not in stderr
    assert dsn not in stderr


def test_main_sanitizes_runtime_error(monkeypatch: Any, capsys: Any) -> None:
    """RuntimeError тоже не печатает DSN и пароль в stderr."""
    dsn = 'postgresql://release:super-secret@db:5432/sisyphus'
    monkeypatch.setattr(release, 'load_env_file', lambda: None)
    monkeypatch.setenv('DATABASE_URL', dsn)
    monkeypatch.delenv('MIGRATION_DATABASE_URL', raising=False)

    async def _failed() -> int:
        raise RuntimeError(f'не удалось подключиться к {dsn}')

    monkeypatch.setattr(release, '_release', _failed)

    code = release.main()
    stderr = capsys.readouterr().err

    assert code == 2
    assert 'RuntimeError' in stderr
    assert 'super-secret' not in stderr
    assert dsn not in stderr


@pytest.mark.parametrize('returncode', [97, 98])
def test_main_returns_wrapper_exit_code(monkeypatch: Any, capsys: Any, returncode: int) -> None:
    """CLI возвращает код обёртки для make/shell и печатает причину без DSN."""
    monkeypatch.setattr(release, 'load_env_file', lambda: None)

    async def _failed() -> int:
        raise release._MigrationError(returncode)

    monkeypatch.setattr(release, '_release', _failed)

    assert release.main() == returncode
    stderr = capsys.readouterr().err
    assert release._WRAPPER_EXIT_HINTS[returncode] in stderr
    assert 'postgresql://' not in stderr


class _Cursor:
    """Курсор advisory lock."""

    def __init__(self, locked: bool) -> None:
        self._locked = locked

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: str, params: object = None) -> None:
        del sql, params

    async def fetchone(self) -> tuple[bool]:
        return (self._locked,)


class _Connection:
    """Соединение release-скрипта."""

    def __init__(self, locked: bool) -> None:
        self._locked = locked

    def cursor(self) -> _Cursor:
        return _Cursor(self._locked)

    async def close(self) -> None:
        return None


def _patch_release(monkeypatch: Any, *, locked: bool, tables: int) -> list[str]:
    """Подменить соединение и тяжёлые шаги release; вернуть вызовы грантов."""

    class _FakeConnection:
        @classmethod
        async def connect(cls, *args: Any, **kwargs: Any) -> _Connection:
            del args, kwargs
            return _Connection(locked)

    # `_release` выставляет PERSISTENCE_DSN; monkeypatch вернёт исходное значение.
    monkeypatch.setenv('PERSISTENCE_DSN', os.environ.get('PERSISTENCE_DSN', ''))
    grants: list[str] = []

    async def _framework() -> tuple[int, int]:
        return 39, tables

    async def _grant(dsn: str, role: str) -> None:
        grants.append(role)

    monkeypatch.setattr(release, 'AsyncConnection', _FakeConnection)
    monkeypatch.setattr(release, '_migration_dsn', lambda: 'postgresql://release')
    monkeypatch.setattr(release, '_run_migrations', lambda _dsn: None)
    monkeypatch.setattr(release, '_framework_setup', _framework)
    monkeypatch.setattr(release, '_grant_runtime', _grant)
    return grants


async def test_release_exits_5_when_lock_is_busy(monkeypatch: Any) -> None:
    """Второй release-job не идёт параллельно."""
    grants = _patch_release(monkeypatch, locked=False, tables=6)

    assert await release._release() == 5
    assert grants == []


async def test_release_exits_6_when_schema_is_incomplete(monkeypatch: Any) -> None:
    """Неполная схема не получает гранты и валит release."""
    grants = _patch_release(monkeypatch, locked=True, tables=5)

    assert await release._release() == 6
    assert grants == []


async def test_release_grants_runtime_after_complete_schema(monkeypatch: Any) -> None:
    """Полная схема получает DML-гранты и успешный exit 0."""
    grants = _patch_release(monkeypatch, locked=True, tables=6)

    assert await release._release() == 0
    assert grants == ['sisyphus_user']
