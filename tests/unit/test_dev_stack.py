"""Тесты оркестратора локального стека (`scripts/dev/dev_stack.py`)."""

from __future__ import annotations

import socket
import sys
import types
from pathlib import Path
from typing import Any, cast

import pytest
from scripts.dev import dev_stack

from src.ui_reflex.runtime import prebuilt
from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

_APP_DSN = 'postgresql+psycopg://sisyphus_user:sisyphus_pass@localhost:5432/sisyphus_dev'


def test_ui_url_uses_single_backend_port_constant() -> None:
    """URL готовности UI строится из `DEFAULT_BACKEND_PORT`, а не литерала."""
    assert f'http://127.0.0.1:{DEFAULT_BACKEND_PORT}/' == dev_stack.UI_URL


def test_database_identity_normalizes_driver_and_credentials() -> None:
    """Идентичность БД не зависит от драйвера и кредов."""
    asyncpg = 'postgresql+asyncpg://u:p@localhost:5432/sisyphus_dev'
    psycopg = 'postgresql+psycopg://other:secret@LOCALHOST:5432/sisyphus_dev'

    assert dev_stack.database_identity(asyncpg) == ('localhost', '5432', 'sisyphus_dev')
    assert dev_stack.database_identity(psycopg) == dev_stack.database_identity(asyncpg)


def test_database_identity_ignores_non_postgres_urls() -> None:
    """SQLite и пустые значения не считаются сетевой БД."""
    assert dev_stack.database_identity('sqlite:////mnt/data/phoenix.db') is None
    assert dev_stack.database_identity('') is None
    assert dev_stack.database_identity('not-a-dsn') is None


def test_phoenix_on_app_database_is_rejected() -> None:
    """Phoenix не имеет права писать в БД приложения."""
    with pytest.raises(ValueError, match='Phoenix'):
        dev_stack.assert_separate_phoenix_db({'DATABASE_URL': _APP_DSN, 'PHOENIX_SQL_DATABASE_URL': _APP_DSN})


def test_phoenix_on_separate_database_is_allowed() -> None:
    """Отдельная БД или SQLite — допустимы."""
    dev_stack.assert_separate_phoenix_db(
        {
            'DATABASE_URL': _APP_DSN,
            'PHOENIX_SQL_DATABASE_URL': 'postgresql://phoenix:phoenix@localhost:5432/phoenix',
        }
    )
    dev_stack.assert_separate_phoenix_db(
        {'DATABASE_URL': _APP_DSN, 'PHOENIX_SQL_DATABASE_URL': 'sqlite:////mnt/data/phoenix.db'}
    )
    dev_stack.assert_separate_phoenix_db({'DATABASE_URL': _APP_DSN})


def test_build_plan_orders_db_phoenix_s3_setup() -> None:
    """Порядок шагов: БД → Phoenix (если включён) → S3 → схема."""
    plan = dev_stack.build_plan(with_phoenix=True, skip_setup=False, compose=('docker', 'compose'))

    assert [step.name for step in plan] == ['db', 'phoenix', 's3', 'db-setup']
    assert plan[0].command[-1] == 'db'
    assert 'observability' in plan[1].command
    assert 'storage' in plan[2].command
    assert plan[2].command[-1] == 's3'


def test_build_plan_can_skip_phoenix_and_setup() -> None:
    """Без Phoenix и без миграций остаются БД и S3."""
    plan = dev_stack.build_plan(with_phoenix=False, skip_setup=True, compose=('docker', 'compose'))

    assert [step.name for step in plan] == ['db', 's3']


def test_build_plan_without_s3_keeps_previous_steps() -> None:
    """`--no-s3` сохраняет прежний контур: БД → Phoenix → схема."""
    plan = dev_stack.build_plan(
        with_phoenix=True,
        skip_setup=False,
        compose=('docker', 'compose'),
        with_s3=False,
    )

    assert [step.name for step in plan] == ['db', 'phoenix', 'db-setup']


def test_db_setup_command_uses_sh_on_posix() -> None:
    """Linux/CI применяют схему POSIX-скриптом из PATH."""
    command = dev_stack.db_setup_command(
        ('docker', 'compose'),
        platform='linux',
        which=lambda name: '/bin/sh' if name == 'sh' else None,
    )

    assert command == ('sh', 'scripts/db/db_manager.sh', 'setup')


def test_db_setup_command_prefers_sh_on_windows_when_present() -> None:
    """Если POSIX sh есть в PATH, WSL не нужен."""
    command = dev_stack.db_setup_command(
        ('docker.exe', 'compose'),
        platform='win32',
        which=lambda name: r'C:\Program Files\Git\bin\sh.exe' if name == 'sh' else None,
    )

    assert command == ('sh', 'scripts/db/db_manager.sh', 'setup')


def test_db_setup_command_uses_wsl_without_sh_on_windows(tmp_path: Path) -> None:
    """Windows без sh выполняет POSIX-шаг в WSL с compose хоста."""
    command = dev_stack.db_setup_command(
        ('docker.exe', 'compose'),
        platform='win32',
        which=lambda name: r'C:\Windows\System32\wsl.exe' if name == 'wsl.exe' else None,
        root=tmp_path,
        environ={},
    )

    assert command[:6] == (r'C:\Windows\System32\wsl.exe', '-d', 'Ubuntu', '--cd', str(tmp_path), '-e')
    assert command[6] == 'env'
    assert command[7] == 'COMPOSE=docker.exe compose'
    assert command[8:10] == ('sh', '-c')
    assert command[10] == 'exec sh scripts/db/db_manager.sh setup'


def test_db_setup_command_respects_wsl_distro(tmp_path: Path) -> None:
    """Дистрибутив берётся из SISYPHUS_WSL_DISTRO, а не из default WSL."""
    command = dev_stack.db_setup_command(
        ('docker.exe', 'compose'),
        platform='win32',
        which=lambda name: 'wsl.exe' if name == 'wsl.exe' else None,
        root=tmp_path,
        environ={dev_stack._WSL_DISTRO_ENV: 'Debian'},
    )

    assert command[2] == 'Debian'


def test_db_setup_command_fails_without_sh_and_wsl() -> None:
    """Нет ни sh, ни WSL — явная ошибка вместо непонятного FileNotFoundError."""
    with pytest.raises(RuntimeError, match='WSL'):
        dev_stack.db_setup_command(
            ('docker.exe', 'compose'),
            platform='win32',
            which=lambda _name: None,
        )


def test_main_reports_missing_posix_shell(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Отсутствие WSL на Windows — код 2 и сообщение, а не traceback."""

    def _unavailable(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise RuntimeError('нет WSL-дистрибутива')

    monkeypatch.setattr(dev_stack, 'db_setup_command', _unavailable)

    assert dev_stack.main(['--dry-run']) == 2
    assert 'нет WSL-дистрибутива' in capsys.readouterr().err


def test_worker_and_ui_commands_are_uv_modules() -> None:
    """Долгоживущие процессы запускаются через uv, а не системным Python."""
    assert dev_stack.worker_command()[:2] == ('uv', 'run')
    assert 'src.bootstrap.entrypoints.worker' in dev_stack.worker_command()
    assert 'src.ui_reflex.run' in dev_stack.ui_command()


def test_ui_commands_use_prebuilt_and_build_only() -> None:
    """Стек запускает UI в prebuilt-режиме, а сборка идёт отдельной командой."""
    assert dev_stack.ui_command()[-1] == '--prebuilt'
    assert dev_stack.ui_build_command()[-1] == '--build-only'
    assert dev_stack.ui_build_command()[:-1] == dev_stack.ui_command()[:-1]


def test_check_mode_reports_isolation(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`--check` проверяет изоляцию и не запускает контейнеры."""
    monkeypatch.delenv('PHOENIX_SQL_DATABASE_URL', raising=False)

    code = dev_stack.main(['--check'])

    assert code == 0
    assert 'Phoenix не использует' in capsys.readouterr().out


def test_check_mode_fails_on_shared_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Общая БД с приложением — код возврата 2 и без запуска шагов."""
    monkeypatch.setenv('DATABASE_URL', _APP_DSN)
    monkeypatch.setenv('PHOENIX_SQL_DATABASE_URL', _APP_DSN)

    assert dev_stack.main(['--check']) == 2


def test_dry_run_prints_plan_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--dry-run` показывает команды и не печатает DSN с паролем."""
    monkeypatch.setenv('DATABASE_URL', _APP_DSN)
    monkeypatch.delenv('PHOENIX_SQL_DATABASE_URL', raising=False)

    code = dev_stack.main(['--dry-run'])

    output = capsys.readouterr().out
    assert code == 0
    assert 'db-setup' in output
    assert 'sisyphus_pass' not in output


def test_wait_for_fails_fast_when_process_died(tmp_path: Path) -> None:
    """Падение дочернего процесса обрывает ожидание, а не ждёт весь таймаут."""

    class _Dead:
        def poll(self) -> int:
            return 1

    started = dev_stack.time.monotonic()
    with pytest.raises(RuntimeError, match='завершился при старте'):
        dev_stack._wait_for(
            lambda: False,
            timeout=30.0,
            interval=0.01,
            what='worker',
            process=_Dead(),
            log_path=tmp_path,
        )
    assert dev_stack.time.monotonic() - started < 5.0


def test_interrupted_launch_stops_started_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl+C во время готовности останавливает уже запущенные процессы.

    Иначе worker остаётся жив, держит advisory lock и следующий `make up`
    падает с «уже запущен другой worker».
    """
    stopped: list[str] = []

    class _FakeBackground:
        def __init__(self, name: str, _command: object, *, ready_line: str = '', **_kwargs: object) -> None:
            self.name = name
            self.ready = types.SimpleNamespace(is_set=lambda: False)
            self.process = object()
            self.log_path = Path(f'{name}.log')

        def stop(self) -> None:
            stopped.append(self.name)

    def _interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(dev_stack, 'build_plan', lambda **_kwargs: [])
    monkeypatch.setattr(dev_stack, '_Background', _FakeBackground)
    monkeypatch.setattr(dev_stack, '_wait_for', _interrupt)

    assert dev_stack.main([]) == 0
    assert stopped == ['worker']


def test_child_env_forces_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    """Логи дочерних процессов читаются как UTF-8, а не как cp1251 с `����`."""
    monkeypatch.setenv('PYTHONIOENCODING', 'cp1251')
    monkeypatch.delenv('STORAGE_S3__ENDPOINT_URL', raising=False)

    env = dev_stack._child_env()

    assert env['PYTHONIOENCODING'] == 'utf-8'
    assert env['PYTHONUTF8'] == '1'
    assert env['SISYPHUS_RUN_EXECUTION_MODE'] == 'worker'
    assert env['STORAGE_BACKEND'] == 's3'
    assert env['STORAGE_S3__ENDPOINT_URL'] == dev_stack.DEFAULT_S3_ENDPOINT


def test_child_env_maps_shared_s3_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dev-креды SISYPHUS_S3_* доходят до приложения как STORAGE_S3__*."""
    monkeypatch.setenv('SISYPHUS_S3_ACCESS_KEY', 'dev-access')
    monkeypatch.setenv('SISYPHUS_S3_SECRET_KEY', 'dev-secret')
    monkeypatch.delenv('STORAGE_S3__ACCESS_KEY', raising=False)
    monkeypatch.delenv('STORAGE_S3__SECRET_KEY', raising=False)

    env = dev_stack._child_env()

    assert env['STORAGE_S3__ACCESS_KEY'] == 'dev-access'
    assert env['STORAGE_S3__SECRET_KEY'] == 'dev-secret'  # noqa: S105 - тестовая заглушка


def test_child_env_without_s3_does_not_select_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без S3 окружение не навязывает backend: приложение остаётся на postgres."""
    monkeypatch.delenv('STORAGE_BACKEND', raising=False)
    monkeypatch.delenv('STORAGE_S3__ENDPOINT_URL', raising=False)

    env = dev_stack._child_env(with_s3=False)

    assert 'STORAGE_BACKEND' not in env
    assert 'STORAGE_S3__ENDPOINT_URL' not in env


def test_port_busy_detects_listener() -> None:
    """Preflight видит занятый порт до сборки фронтенда."""
    server = socket.socket()
    server.bind(('127.0.0.1', 0))
    server.listen(1)
    try:
        assert dev_stack._port_busy('127.0.0.1', server.getsockname()[1])
    finally:
        server.close()


def test_ui_build_failure_is_retried_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Флейк сборки фронтенда не валит весь стек: один повтор сохраняет первый лог."""
    starts: list[str] = []
    waits: list[Path] = []

    class _FakeUi:
        def __init__(self, name: str, _command: object, **_kwargs: object) -> None:
            self.name = name
            self.log_path = tmp_path / f'{name}.log'
            self.log_path.write_text(
                'error: Prerender: Request failed for /: connect ECONNRESET',
                encoding='utf-8',
            )
            self.process = types.SimpleNamespace(poll=lambda: 1)
            starts.append(name)

        def stop(self) -> None:
            pass

    def _wait(ui: Any, *, timeout: float) -> None:
        del timeout
        waits.append(ui.log_path)
        if len(waits) == 1:
            raise RuntimeError('Процесс «UI» завершился при старте')

    monkeypatch.setattr(dev_stack, '_assert_ui_port_free', lambda: None)
    monkeypatch.setattr(dev_stack, '_ensure_ui_build', lambda *, with_s3: False)
    monkeypatch.setattr(dev_stack, '_Background', _FakeUi)
    monkeypatch.setattr(dev_stack, '_wait_ui', _wait)

    background: list[Any] = []
    dev_stack._launch_ui(timeout=1.0, background=background, with_s3=True)

    assert starts == ['ui', 'ui']
    assert len(waits) == 2
    assert background
    assert (tmp_path / 'ui.build-failure.log').exists()


def test_ui_start_failure_without_build_crash_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Ошибка не из сборки (порт, импорт) не маскируется повтором."""
    starts: list[str] = []

    class _FakeUi:
        def __init__(self, name: str, _command: object, **_kwargs: object) -> None:
            self.name = name
            self.log_path = tmp_path / f'{name}.log'
            self.log_path.write_text('Address already in use', encoding='utf-8')
            self.process = types.SimpleNamespace(poll=lambda: 1)
            starts.append(name)

        def stop(self) -> None:
            pass

    def _wait(_ui: object, *, timeout: float) -> None:
        del timeout
        raise RuntimeError('Процесс «UI» завершился при старте')

    monkeypatch.setattr(dev_stack, '_assert_ui_port_free', lambda: None)
    monkeypatch.setattr(dev_stack, '_ensure_ui_build', lambda *, with_s3: False)
    monkeypatch.setattr(dev_stack, '_Background', _FakeUi)
    monkeypatch.setattr(dev_stack, '_wait_ui', _wait)

    with pytest.raises(RuntimeError, match='завершился при старте'):
        dev_stack._launch_ui(timeout=1.0, background=[], with_s3=True)

    assert starts == ['ui']


_LOCK_LOG_LINE = (
    '2026-11-15 22:33:55 | WARNING  | sisyphus.infrastructure.persistence.runs.worker_lock | '
    'advisory lock worker-а занят другим процессом\n'
)


def _print_command(text: str) -> tuple[str, ...]:
    """Команда процесса, который печатает строку и завершается."""
    return (sys.executable, '-c', f'print({text!r})')


_DUPLICATE_LOG_LINE = (
    '2026-11-15 22:33:55 | WARNING  | sisyphus.__main__ | worker: на эту БД уже запущен другой worker\n'
)


def _install_fake_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    log_line: str,
    ui_ready: bool,
) -> tuple[list[str], list[str]]:
    """Подменить запуск процессов: worker пишет лог и сразу завершается.

    Возвращает имена созданных и остановленных процессов, чтобы тест видел,
    кого именно затронул запуск.
    """
    created: list[str] = []
    stopped: list[str] = []

    class _FakeWorker:
        def __init__(self, name: str, _command: object, **_kwargs: object) -> None:
            self.name = name
            self.ready = types.SimpleNamespace(is_set=lambda: False)
            self.process = types.SimpleNamespace(poll=lambda: 4, pid=4242)
            self.log_path = tmp_path / f'{name}.log'
            self.log_path.write_text(log_line, encoding='utf-8')
            created.append(name)

        def finish_log(self, *, timeout: float = 5.0) -> None:
            del timeout

        def stop(self) -> None:
            stopped.append(self.name)

    monkeypatch.setattr(dev_stack, 'build_plan', lambda **_kwargs: [])
    monkeypatch.setattr(dev_stack, '_Background', _FakeWorker)
    monkeypatch.setattr(dev_stack, '_http_ready', lambda *_args, **_kwargs: ui_ready)
    return created, stopped


def test_already_running_stack_is_reported_as_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Занятый advisory lock — признак живого стека, а не сбой запуска."""
    # Arrange: второй worker не берёт lock и завершается штатно.
    created, stopped = _install_fake_launch(
        monkeypatch,
        tmp_path,
        log_line=_LOCK_LOG_LINE,
        ui_ready=True,
    )

    # Act
    code = dev_stack.main([])

    # Assert
    assert code == 0
    assert 'уже запущен другим процессом' in capsys.readouterr().out
    assert created == ['worker']
    # Остановлен только свой уже завершившийся процесс; чужой UI не тронут.
    assert stopped == ['worker']


def test_start_failure_without_lock_marker_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Иная причина падения worker остаётся ошибкой с прежним текстом."""
    # Arrange: в логе нет ни lock-сообщения, ни сообщения о дубле.
    created, _stopped = _install_fake_launch(
        monkeypatch,
        tmp_path,
        log_line='Traceback (most recent call last):\nRuntimeError: нет сборки worker\n',
        ui_ready=True,
    )

    # Act
    code = dev_stack.main([])

    # Assert
    assert code == 2
    assert 'стек не поднят' in capsys.readouterr().err
    assert created == ['worker']


@pytest.mark.parametrize(
    'log_line',
    [
        _LOCK_LOG_LINE,
        _DUPLICATE_LOG_LINE,
        (
            '2026-11-15 22:33:55 | WARNING  | sisyphus.__main__ | '
            'memory worker: на эту БД уже запущен другой memory-worker\n'
        ),
    ],
)
def test_worker_already_running_recognizes_lock_messages(tmp_path: Path, log_line: str) -> None:
    """Классификатор ловит и lock-слой, и сообщение о занятой БД."""
    # Arrange
    log = tmp_path / 'worker.log'
    log.write_text(log_line, encoding='utf-8')

    # Act / Assert
    assert dev_stack.worker_already_running(log)


def test_worker_already_running_ignores_successful_lock_acquisition(tmp_path: Path) -> None:
    """Строка о взятом lock и готовности — не признак живого стека."""
    # Arrange: worker взял lock и упал по другой причине.
    log = tmp_path / 'worker.log'
    log.write_text(
        '2026-11-15 22:33:55 | INFO     | worker_lock | advisory lock worker-а захвачен\n'
        '2026-11-15 22:33:55 | INFO     | worker | durable worker запущен\n'
        'Traceback (most recent call last):\nRuntimeError: boom\n',
        encoding='utf-8',
    )

    # Act / Assert
    assert not dev_stack.worker_already_running(log)


def test_already_running_worker_with_dead_ui_is_reported_as_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Чужой worker есть, но UI не отвечает — честная ошибка, а не успех."""
    # Arrange
    _install_fake_launch(
        monkeypatch,
        tmp_path,
        log_line=_DUPLICATE_LOG_LINE,
        ui_ready=False,
    )

    # Act
    code = dev_stack.main([])

    # Assert
    assert code == 2
    err = capsys.readouterr().err
    assert 'UI' in err
    assert 'не отвечает' in err


def test_second_attempt_keeps_first_log_and_reads_own_lines(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Повторный запуск не обрезает лог предыдущей попытки."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    first_line = 'attempt-one: advisory lock worker-а занят другим процессом'
    attempts: list[dev_stack._Background] = []
    try:
        # Arrange: первая попытка печатает строку с lock-маркером и завершается.
        first = dev_stack._Background('worker', _print_command(first_line))
        attempts.append(first)
        first.finish_log()

        # Act: поверх «живой» БД стартует вторая попытка.
        second = dev_stack._Background('worker', _print_command('attempt-two: durable worker запущен'))
        attempts.append(second)
        second.finish_log()

        # Assert: лог первой попытки цел, классификатор второй видит только своё.
        assert first.log_path != second.log_path
        assert first_line in first.log_path.read_text(encoding='utf-8')
        assert first_line not in second.log_path.read_text(encoding='utf-8')
        assert not dev_stack.worker_already_running(second.log_path)
    finally:
        for attempt in attempts:
            attempt.stop()


def test_shared_log_appends_attempts_with_header(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Общий `logs/<имя>.log` дописывается с заголовком, а не обрезается."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    attempts: list[dev_stack._Background] = []
    try:
        # Arrange: два запуска подряд пишут в общий хвост.
        for line in ('first-run line', 'second-run line'):
            attempt = dev_stack._Background('worker', _print_command(line))
            attempts.append(attempt)
            attempt.finish_log()
        second = attempts[1]

        # Act
        tail = (tmp_path / 'worker.log').read_text(encoding='utf-8')

        # Assert: история сохранена, у каждой попытки свой заголовок.
        assert tail.count('=== запуск') == 2
        assert 'first-run line' in tail
        assert 'second-run line' in tail
        assert second.log_path.name != 'worker.log'
    finally:
        for attempt in attempts:
            attempt.stop()


def test_phoenix_config_uses_configured_endpoint_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Health/base URL берутся из neutral-конфига, а не из зашитого 127.0.0.1:6006."""
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'http://phoenix.local:7123')

    config = dev_stack.phoenix_config()

    assert config.base_url == 'http://phoenix.local:7123'
    assert config.health_url == 'http://phoenix.local:7123/healthz'


def test_phoenix_config_comes_from_neutral_section_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Явный `OBSERVABILITY_PHOENIX__*` сильнее legacy `PHOENIX_*`."""
    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'phoenix')
    monkeypatch.setenv('OBSERVABILITY_PHOENIX__COLLECTOR_ENDPOINT', 'http://phoenix.neutral:7000')
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'http://phoenix.legacy:6006')

    config = dev_stack.phoenix_config()

    assert config.base_url == 'http://phoenix.neutral:7000'
    assert config.health_url == 'http://phoenix.neutral:7000/healthz'


def test_observability_config_selects_neutral_backend_over_legacy_phoenix() -> None:
    """Neutral backend выбирается из env-снимка без чтения legacy Phoenix."""
    config = dev_stack.observability_config(
        {
            'OBSERVABILITY_BACKEND': 'langfuse',
            'OBSERVABILITY_LANGFUSE__BASE_URL': 'https://langfuse.example.test',
            'OBSERVABILITY_LANGFUSE__SECRET_KEY': 'sk-lf-secret',
            'PHOENIX_ENABLED': 'true',
        }
    )

    assert config.backend == 'langfuse'
    assert config.enabled is True
    assert config.langfuse.base_url == 'https://langfuse.example.test'


def test_dry_run_skips_phoenix_for_non_phoenix_backend(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Для Langfuse план не содержит шага Phoenix и не запускает его."""
    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'langfuse')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__BASE_URL', 'https://langfuse.example.test')
    monkeypatch.delenv('PHOENIX_SQL_DATABASE_URL', raising=False)

    code = dev_stack.main(['--dry-run'])

    output = capsys.readouterr().out
    assert code == 0
    assert 'db-setup' in output
    assert 'phoenix:' not in output


def test_launch_does_not_wait_for_phoenix_for_non_phoenix_backend(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`_launch(with_phoenix=False)` не проверяет health и не печатает Phoenix."""
    seen: list[str] = []

    def _http_ready(url: str, *, timeout: float = 2.0) -> bool:
        del timeout
        seen.append(url)
        return True

    monkeypatch.setattr(dev_stack, '_http_ready', _http_ready)
    monkeypatch.setattr(dev_stack, '_launch_ui', lambda **_kwargs: None)

    dev_stack._launch(
        with_phoenix=False,
        no_worker=True,
        timeout=1.0,
        background=[],
        with_s3=False,
    )

    assert seen == []
    assert 'Phoenix:' not in capsys.readouterr().out


def test_invalid_observability_backend_is_reported_without_phoenix(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Неизвестный backend — код 2 и ошибка конфигурации, а не запуск Phoenix."""
    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'unknown')
    monkeypatch.setenv('PHOENIX_ENABLED', 'true')

    assert dev_stack.main(['--dry-run']) == 2
    captured = capsys.readouterr()
    assert 'конфигурация наблюдаемости некорректна' in captured.err
    assert 'db-setup' not in captured.out


def test_launch_waits_and_prints_configured_phoenix_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`_launch` проверяет фактический health URL и печатает фактический base URL."""
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'http://phoenix.local:7123')
    seen: list[str] = []

    def _http_ready(url: str, *, timeout: float = 2.0) -> bool:
        del timeout
        seen.append(url)
        return True

    monkeypatch.setattr(dev_stack, '_http_ready', _http_ready)
    monkeypatch.setattr(dev_stack, '_launch_ui', lambda **_kwargs: None)

    dev_stack._launch(
        with_phoenix=True,
        no_worker=True,
        timeout=1.0,
        background=[],
        with_s3=False,
    )

    output = capsys.readouterr().out
    assert 'Phoenix: http://phoenix.local:7123' in output
    assert seen == ['http://phoenix.local:7123/healthz']


def test_ensure_ui_build_reuses_fresh_build(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Свежий manifest — сборка не запускается."""
    monkeypatch.setattr(prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})
    monkeypatch.setattr(
        dev_stack,
        '_run_ui_build_once',
        lambda *_args, **_kwargs: pytest.fail('сборка не должна запускаться для свежего manifest'),
    )

    assert dev_stack._ensure_ui_build(with_s3=False) is False
    assert 'переиспользую' in capsys.readouterr().out


def test_ensure_ui_build_builds_stale_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Устаревшая сборка собирается один раз и проверяется после сборки."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    monkeypatch.setenv('SISYPHUS_UI_REBUILD', '1')
    fresh_calls: list[dict[str, Any]] = []

    def _fresh(_root: Path, **kwargs: Any) -> bool:
        fresh_calls.append(kwargs)
        return kwargs.get('respect_force') is False

    builds: list[Path] = []

    def _build(log_path: Path, *, with_s3: bool) -> int:
        del with_s3
        builds.append(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('build ok\n', encoding='utf-8')
        return 0

    monkeypatch.setattr(prebuilt, 'is_prebuilt_fresh', _fresh)
    monkeypatch.setattr(prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})
    monkeypatch.setattr(dev_stack, '_run_ui_build_once', _build)

    assert dev_stack._ensure_ui_build(with_s3=True) is True
    assert len(builds) == 1
    assert builds[0].parent == tmp_path
    assert len(fresh_calls) == 2
    assert fresh_calls[1]['respect_force'] is False
    assert fresh_calls[0]['environ']['REFLEX_BACKEND_PORT'] == str(DEFAULT_BACKEND_PORT)
    assert fresh_calls[0]['environ']['SISYPHUS_UI_REBUILD'] == '1'


def test_ensure_ui_build_retries_prerender_econnreset_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Известный prerender ECONNRESET даёт ровно один повтор с логом первой попытки."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    monkeypatch.setattr(prebuilt, 'is_prebuilt_fresh', lambda _root, **kwargs: kwargs.get('respect_force') is False)
    monkeypatch.setattr(prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})
    builds: list[Path] = []

    def _build(log_path: Path, *, with_s3: bool) -> int:
        del with_s3
        builds.append(log_path)
        if len(builds) == 1:
            log_path.write_text('Prerender: Request failed for /: connect ECONNRESET\n', encoding='utf-8')
            return 1
        log_path.write_text('build ok\n', encoding='utf-8')
        return 0

    monkeypatch.setattr(dev_stack, '_run_ui_build_once', _build)

    assert dev_stack._ensure_ui_build(with_s3=False) is True
    assert len(builds) == 2
    assert (tmp_path / f'{builds[0].stem}.build-failure.log').exists()
    assert 'ECONNRESET' in capsys.readouterr().err


def test_ensure_ui_build_does_not_retry_other_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Иная ошибка сборки не повторяется."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    monkeypatch.setattr(prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)
    builds: list[Path] = []

    def _build(log_path: Path, *, with_s3: bool) -> int:
        del with_s3
        builds.append(log_path)
        log_path.write_text('Failed to build the frontend\n', encoding='utf-8')
        return 1

    monkeypatch.setattr(dev_stack, '_run_ui_build_once', _build)

    with pytest.raises(RuntimeError, match='сборка UI'):
        dev_stack._ensure_ui_build(with_s3=False)

    assert len(builds) == 1


def test_ensure_ui_build_stops_after_second_econnreset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Повторный ECONNRESET не запускает бесконечную серию сборок."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    monkeypatch.setattr(prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)
    builds: list[Path] = []

    def _build(log_path: Path, *, with_s3: bool) -> int:
        del with_s3
        builds.append(log_path)
        log_path.write_text('Prerender: Request failed for /: connect ECONNRESET\n', encoding='utf-8')
        return 1

    monkeypatch.setattr(dev_stack, '_run_ui_build_once', _build)

    with pytest.raises(RuntimeError, match='сборка UI'):
        dev_stack._ensure_ui_build(with_s3=False)

    assert len(builds) == 2


def test_ensure_ui_build_requires_matching_manifest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Успешный код сборки без свежего manifest — ошибка запуска."""
    monkeypatch.setattr(dev_stack, 'LOGS_DIR', tmp_path)
    monkeypatch.setattr(prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)

    def _build(log_path: Path, *, with_s3: bool) -> int:
        del with_s3
        log_path.write_text('build ok\n', encoding='utf-8')
        return 0

    monkeypatch.setattr(dev_stack, '_run_ui_build_once', _build)

    with pytest.raises(RuntimeError, match='manifest'):
        dev_stack._ensure_ui_build(with_s3=False)


def test_ui_build_failure_without_econnreset_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Постоянная ошибка сборки в логе UI не получает лишний прогон."""
    starts: list[str] = []

    class _FakeUi:
        def __init__(self, name: str, _command: object, **_kwargs: object) -> None:
            self.name = name
            self.log_path = tmp_path / f'{name}.log'
            self.log_path.write_text(
                'Creating Production Build failed\nSyntaxError: invalid syntax\n',
                encoding='utf-8',
            )
            self.process = types.SimpleNamespace(poll=lambda: 1)
            starts.append(name)

        def stop(self) -> None:
            pass

    def _wait(_ui: object, *, timeout: float) -> None:
        del timeout
        raise RuntimeError('Процесс «UI» завершился при старте')

    monkeypatch.setattr(dev_stack, '_assert_ui_port_free', lambda: None)
    monkeypatch.setattr(dev_stack, '_ensure_ui_build', lambda *, with_s3: False)
    monkeypatch.setattr(dev_stack, '_Background', _FakeUi)
    monkeypatch.setattr(dev_stack, '_wait_ui', _wait)

    with pytest.raises(RuntimeError, match='завершился при старте'):
        dev_stack._launch_ui(timeout=1.0, background=[], with_s3=True)

    assert starts == ['ui']


def test_launch_ui_checks_port_ensures_build_and_strips_force(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Порядок запуска UI: порт → ensure-build → prebuilt-процесс без force."""
    events: list[str] = []
    captured: dict[str, Any] = {}

    class _FakeUi:
        def __init__(self, name: str, command: object, **kwargs: object) -> None:
            self.name = name
            self.process = types.SimpleNamespace(poll=lambda: None)
            self.log_path = tmp_path / 'ui.log'
            captured['command'] = command
            captured['kwargs'] = kwargs

        def stop(self) -> None:
            pass

    monkeypatch.setattr(dev_stack, '_assert_ui_port_free', lambda: events.append('port'))
    monkeypatch.setattr(dev_stack, '_ensure_ui_build', lambda *, with_s3: events.append('build') or False)
    monkeypatch.setattr(dev_stack, '_Background', _FakeUi)
    monkeypatch.setattr(dev_stack, '_wait_ui', lambda _ui, *, timeout: events.append('wait'))

    dev_stack._launch_ui(timeout=1.0, background=[], with_s3=True)

    assert events == ['port', 'build', 'wait']
    command = cast('tuple[str, ...]', captured['command'])
    assert command[-1] == '--prebuilt'
    overrides = cast('dict[str, str]', captured['kwargs']['env_overrides'])
    assert overrides == dict.fromkeys(prebuilt.REBUILD_ENV_VARS, '')
