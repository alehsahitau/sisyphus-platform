"""Локальный стек одной командой: Postgres → Phoenix (если выбран) → worker → UI.

Зачем отдельный скрипт, а не набор целей: `make` в этом окружении работает через
`cmd.exe` и не умеет держать несколько долгоживущих процессов с корректной
остановкой. Здесь порядок запуска, проверки готовности и завершение дерева
процессов описаны в Python и покрыты юнит-тестами.

Границы:
    * стек локальный (`localhost`), не production-оркестрация;
    * Phoenix — отдельный контейнер со своим хранилищем (SQLite в volume либо
      отдельная БД); общая с приложением БД запрещена и проверяется;
    * worker и UI запускаются дочерними процессами и пишут логи в `logs/`.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._bootstrap import REPO_ROOT as ROOT
from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.observability import resolve_observability_config_from_mapping
from src.infrastructure.sandbox.settings import SandboxConfig
from src.ui_reflex.runtime import prebuilt
from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from src.infrastructure.config.observability import ObservabilityConfig, PhoenixTracingConfig

__all__ = [
    'UI_URL',
    'StackAlreadyRunningError',
    'Step',
    'assert_separate_phoenix_db',
    'build_plan',
    'database_identity',
    'db_setup_command',
    'memory_worker_command',
    'observability_config',
    'phoenix_config',
    'ui_build_command',
    'ui_command',
    'worker_already_running',
    'worker_command',
]

LOGS_DIR = ROOT / 'logs'

#: Хост из того же источника, что читает `rxconfig`: на LAN-стенде сервер
#: слушает `0.0.0.0`, но probe идёт на loopback — снаружи проверять нечего.
_BIND_HOST = os.getenv('SISYPHUS_BACKEND_HOST', '127.0.0.1').strip() or '127.0.0.1'
_PROBE_HOST = '127.0.0.1' if _BIND_HOST in {'0.0.0.0', '::'} else _BIND_HOST  # noqa: S104 - сравнение, не bind

#: UI в прод-сборке Reflex слушает единственный порт backend.
UI_URL = f'http://{_PROBE_HOST}:{DEFAULT_BACKEND_PORT}/'

#: Endpoint dev-хранилища S3. Процессы работают на хосте, поэтому идут в
#: loopback-порт compose-сервиса `s3`.
DEFAULT_S3_ENDPOINT = 'http://127.0.0.1:8333'


def observability_config(env: Mapping[str, str] | None = None) -> ObservabilityConfig:
    """Собрать нейтральный конфиг наблюдаемости по окружению стенда.

    Явные `OBSERVABILITY_*` сильнее legacy `PHOENIX_*`; пока нейтральных
    ключей нет, старый Phoenix-конфиг транслируется в Phoenix-секцию, чтобы
    существующий стенд продолжал работать без миграции env.
    """
    return resolve_observability_config_from_mapping(os.environ if env is None else env)


def phoenix_config(env: Mapping[str, str] | None = None) -> PhoenixTracingConfig:
    """Вернуть совместимый Phoenix-конфиг из выбранной neutral-секции.

    Health-check и печатаемый адрес UI берутся из neutral-конфига
    (`health_url`/`base_url`), а не из зашитого `127.0.0.1:6006`: стенд с
    нестандартным endpoint/портом проверяется по фактическому адресу.
    """
    return observability_config(env).phoenix_compat()


#: Dev-креды стенда: совпадают с compose-дефолтами SeaweedFS.
DEFAULT_S3_ACCESS_KEY = 'sisyphus'
DEFAULT_S3_SECRET_KEY = 'sisyphus_storage_pass'  # noqa: S105 - dev-дефолт стенда

#: Строка, которую worker печатает после готовности контейнера.
WORKER_READY_LINE = 'durable worker'

#: Строка готовности memory-worker'а.
MEMORY_WORKER_READY_LINE = 'memory worker'

#: Сколько ждать готовности БД/Phoenix/UI.
DEFAULT_READY_TIMEOUT = 180.0

#: Границы успешного HTTP-ответа.
_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 300

#: Префиксы Postgres-DSN, которые считаются сетевой БД.
_POSTGRES_PREFIXES = ('postgres://', 'postgresql://', 'postgresql+asyncpg://', 'postgresql+psycopg://')

#: WSL-дистрибутив для POSIX-шагов на Windows-хосте: default-дистрибутивом часто
#: оказывается `docker-desktop`, где нет ни `sh`, ни утилит Ubuntu.
_WSL_DISTRO_ENV = 'SISYPHUS_WSL_DISTRO'
_DEFAULT_WSL_DISTRO = 'Ubuntu'

#: Предел ожидания полной prod-сборки фронтенда (холодная сборка на NTFS ~150 с).
_UI_BUILD_TIMEOUT = 600.0

#: Признаки живого инстанса на той же БД: группа совпадает, когда в логе есть все
#: её подстроки. Одного `advisory lock` мало — успешный захват пишет ту же фразу.
_ALREADY_RUNNING_SIGNATURES: tuple[tuple[str, ...], ...] = (
    ('advisory lock', 'занят'),
    ('уже запущен другой',),
)

_UI_URL_PARTS = urlsplit(UI_URL)
_UI_HOST = _UI_URL_PARTS.hostname or '127.0.0.1'
_UI_PORT = _UI_URL_PARTS.port or 80


@dataclass(frozen=True, slots=True)
class Step:
    """Один шаг подготовки (короткоживущая команда)."""

    name: str
    command: tuple[str, ...]


def database_identity(dsn: str) -> tuple[str, str, str] | None:
    """Нормализовать Postgres-DSN до `(host, port, db)`.

    Креды, драйвер и параметры отбрасываются: для проверки изоляции важно, куда
    именно идёт запись, а не под каким пользователем.

    Args:
        dsn: Строка подключения (`postgresql://...`, `postgresql+psycopg://...`).

    Returns:
        Кортеж идентичности либо `None`, если это не сетевая Postgres-DSN.
    """
    value = dsn.strip()
    if not value.startswith(_POSTGRES_PREFIXES):
        return None
    normalized = (
        value.replace('postgresql+asyncpg://', 'postgresql://')
        .replace('postgresql+psycopg://', 'postgresql://')
        .replace('postgres://', 'postgresql://', 1)
    )
    parts = urlsplit(normalized)
    if not parts.hostname:
        return None
    return (parts.hostname.lower(), str(parts.port or 5432), (parts.path or '/').lstrip('/'))


def assert_separate_phoenix_db(env: Mapping[str, str]) -> None:
    """Проверить, что Phoenix не пишет в БД приложения.

    SQLite/файловое хранилище изолировано по определению. Если оператор задал
    Postgres для Phoenix, он обязан быть другим: смешивать наблюдаемость с
    продуктовыми данными нельзя даже локально.

    Args:
        env: Окружение, из которого берутся `PHOENIX_SQL_DATABASE_URL` и `DATABASE_URL`.

    Raises:
        ValueError: Phoenix указывает на ту же БД, что приложение.
    """
    phoenix = env.get('PHOENIX_SQL_DATABASE_URL', '').strip()
    app = env.get('DATABASE_URL', '').strip()
    phoenix_id = database_identity(phoenix)
    if phoenix_id is None:
        return
    if phoenix_id == database_identity(app):
        msg = (
            'PHOENIX_SQL_DATABASE_URL указывает на ту же БД, что DATABASE_URL '
            f'({phoenix_id[0]}:{phoenix_id[1]}/{phoenix_id[2]}). '
            'Phoenix должен иметь отдельную БД или SQLite в собственном volume.'
        )
        raise ValueError(msg)


def db_setup_command(
    compose: Sequence[str],
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] | None = None,
    root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Собрать команду применения схемы БД для текущей платформы.

    `scripts/db/db_manager.sh` — POSIX-скрипт, поэтому на Windows без `sh` в PATH
    шаг выполняется в WSL. Compose внутри WSL задаётся от хоста: интеграция
    Docker Desktop с дистрибутивом может быть выключена, а `docker.exe` из
    Windows доступен через interop.

    Args:
        compose: Команда compose хоста (`docker.exe compose` на Windows).
        platform: Платформа хоста; по умолчанию `sys.platform`.
        which: Поиск исполняемых файлов; по умолчанию `shutil.which`.
        root: Корень репозитория; по умолчанию корень этого скрипта.
        environ: Окружение процесса; по умолчанию `os.environ`.

    Returns:
        Готовая команда шага `db-setup`.

    Raises:
        RuntimeError: На Windows нет ни `sh`, ни `wsl.exe`.
    """
    platform = platform or sys.platform
    which = which or shutil.which
    root = root or ROOT
    environ = environ if environ is not None else os.environ

    if platform != 'win32' or which('sh') is not None:
        return ('sh', 'scripts/db/db_manager.sh', 'setup')

    wsl = which('wsl.exe') or which('wsl')
    if wsl is None:
        raise RuntimeError(
            'Для db-setup на Windows нужен POSIX sh или WSL: ни sh, ни wsl.exe не найдены в PATH. '
            f'Установите WSL-дистрибутив и задайте {_WSL_DISTRO_ENV}.'
        )
    distro = (environ.get(_WSL_DISTRO_ENV) or '').strip() or _DEFAULT_WSL_DISTRO
    # COMPOSE идёт через `env`, а не через `export` в теле `sh -c`: значение с
    # пробелами не проходит лишний слой кавычек WSL-интеропа, и docker.exe
    # получает путь к env-файлу без мусорных символов.
    return (
        wsl,
        '-d',
        distro,
        '--cd',
        str(root),
        '-e',
        'env',
        f'COMPOSE={" ".join(compose)}',
        'sh',
        '-c',
        'exec sh scripts/db/db_manager.sh setup',
    )


def build_plan(
    *,
    with_phoenix: bool,
    skip_setup: bool,
    compose: Sequence[str],
    with_s3: bool = True,
) -> list[Step]:
    """Собрать порядок подготовки стека.

    Args:
        with_phoenix: Поднимать ли коллектор трейсов.
        skip_setup: Пропустить миграции/сидинг (когда схема уже готова).
        compose: Команда compose (`docker compose` или `docker.exe compose`).
        with_s3: Поднимать ли S3-хранилище исходных байтов объектов.

    Returns:
        Шаги в порядке выполнения.
    """
    base = tuple(compose)
    steps = [Step('db', (*base, 'up', '-d', '--wait', 'db'))]
    if with_phoenix:
        steps.append(Step('phoenix', (*base, '--profile', 'observability', 'up', '-d', '--wait', 'phoenix')))
    if with_s3:
        steps.append(Step('s3', (*base, '--profile', 'storage', 'up', '-d', '--wait', 's3')))
    if not skip_setup:
        steps.append(Step('db-setup', db_setup_command(base)))
    return steps


def worker_command() -> tuple[str, ...]:
    """Команда запуска durable worker'а."""
    return ('uv', 'run', 'python', '-m', 'src.bootstrap.entrypoints.worker')


def memory_worker_command() -> tuple[str, ...]:
    """Команда запуска отдельного memory-worker'а."""
    return ('uv', 'run', 'python', '-m', 'src.bootstrap.entrypoints.memory_worker')


def ui_command() -> tuple[str, ...]:
    """Команда запуска Reflex UI в prebuilt-режиме (порт `DEFAULT_BACKEND_PORT`)."""
    return ('uv', 'run', 'python', '-m', 'src.ui_reflex.run', '--prebuilt')


def ui_build_command() -> tuple[str, ...]:
    """Команда полной prod-сборки фронтенда с manifest свежести."""
    return ('uv', 'run', 'python', '-m', 'src.ui_reflex.run', '--build-only')


def _http_ready(url: str, *, timeout: float = 2.0) -> bool:
    """Проверить HTTP-готовность без исключений."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - локальный http-URL
            status = int(response.status)
            return _HTTP_OK_MIN <= status < _HTTP_OK_MAX
    except urllib.error.URLError, TimeoutError, OSError:
        return False


def _port_busy(host: str, port: int, *, timeout: float = 0.5) -> bool:
    """Проверить, принимает ли кто-то соединения на порту."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _assert_ui_port_free() -> None:
    """Не начинать сборку или запуск UI, если порт занят прежним UI.

    Без проверки оператор ждёт полную prod-сборку, а потом получает ошибку bind.
    """
    if _port_busy(_UI_HOST, _UI_PORT):
        raise RuntimeError(f'порт {_UI_PORT} занят: остановите прежний UI или освободите порт')


def _prerender_econnreset(log_path: Path) -> bool:
    """Отличить известный prerender ECONNRESET от прочих сбоев сборки."""
    return prebuilt.is_prerender_econnreset_log(log_path)


def _append_ui_build_tail(log_path: Path) -> None:
    """Дописать лог попытки сборки в общий `logs/ui-build.log`."""
    tail = LOGS_DIR / 'ui-build.log'
    with log_path.open('rb') as source, tail.open('ab') as target:
        shutil.copyfileobj(source, target)


def _run_ui_build_once(log_path: Path, *, with_s3: bool) -> int:
    """Выполнить сборку фронтенда, записав её вывод в лог попытки."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.strftime('%Y-%m-%d %H:%M:%S')
    command = ui_build_command()
    log_path.write_text(
        f'=== сборка UI {started}: {" ".join(command)} ===\n',
        encoding='utf-8',
        newline='\n',
    )
    try:
        with log_path.open('ab') as log:
            completed = subprocess.run(  # noqa: S603 - команды фиксированы скриптом
                command,
                cwd=ROOT,
                env=_child_env(with_s3=with_s3),
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=_UI_BUILD_TIMEOUT,
            )
    except subprocess.TimeoutExpired:
        with log_path.open('ab') as log:
            log.write(f'\n[ERROR] сборка UI не уложилась в {_UI_BUILD_TIMEOUT:.0f}s\n'.encode())
        _append_ui_build_tail(log_path)
        return 124
    _append_ui_build_tail(log_path)
    return completed.returncode


def _ensure_ui_build(*, with_s3: bool = True) -> bool:
    """Собрать prod-фронтенд, если manifest отсутствует или устарел.

    Args:
        with_s3: Передавать ли S3-окружение сборочному процессу.

    Returns:
        `True`, если сборка выполнялась; `False` при переиспользовании.

    Raises:
        RuntimeError: Сборка завершилась ошибкой или не записала manifest.
    """
    build_env = prebuilt.context_env(DEFAULT_BACKEND_PORT, os.environ)

    def _run_attempt(log_path: Path | None) -> int:
        if log_path is None:
            raise RuntimeError('не задан путь лога сборки UI')
        return _run_ui_build_once(log_path, with_s3=with_s3)

    try:
        result = prebuilt.ensure_build(
            ROOT,
            runner=_run_attempt,
            environ=build_env,
            new_log_path=lambda: _attempt_log_path('ui-build'),
            on_reuse=lambda: print('UI: prod-сборка актуальна, переиспользую', flush=True),
            on_attempt=lambda log_path: print(
                f'UI: собираю prod-фронтенд, лог: {log_path}',
                flush=True,
            ),
            on_retry=lambda failed_log: print(
                f'UI: prerender оборвал соединение (ECONNRESET), повтор сборки; лог первой попытки: {failed_log}',
                file=sys.stderr,
                flush=True,
            ),
        )
    except prebuilt.PrebuiltBuildError as exc:
        raise RuntimeError(str(exc)) from None
    return result.built


def worker_already_running(log_path: Path) -> bool:
    """Определить, что worker завершился из-за занятого advisory lock.

    Второй run-worker на одной БД завершается штатным кодом: lock-слой пишет
    «advisory lock … занят другим процессом», entrypoint — «уже запущен другой
    worker». Пунктуация сообщений не контракт, поэтому подстроки ищутся в нижнем
    регистре. Успешный захват lock (`захвачен`) признаком не является.

    Args:
        log_path: Лог дочернего процесса.

    Returns:
        `True`, если в логе есть сообщение о занятом lock или о запущенном дубле.
    """
    try:
        text = log_path.read_text(encoding='utf-8', errors='replace').lower()
    except OSError:
        return False
    return any(all(part in text for part in group) for group in _ALREADY_RUNNING_SIGNATURES)


class StackAlreadyRunningError(RuntimeError):
    """Стек уже поднят другим процессом: свой worker не взял advisory lock.

    Отдельный тип отделяет работающий стек от сбоя запуска: в этом случае чужие
    процессы не останавливаются, а код выхода — успех, если UI отвечает.
    """

    def __init__(self, *, ui_url: str, ui_ready: bool, worker_pid: int | None, log_path: Path) -> None:
        """Собрать сообщение по факту занятого lock и доступности UI.

        Args:
            ui_url: Адрес UI, который обслуживает уже запущенный стек.
            ui_ready: Отвечает ли UI по HTTP в момент проверки.
            worker_pid: PID собственной попытки, отказавшейся стартовать.
            log_path: Лог попытки — доказательство причины отказа.
        """
        self.ui_url = ui_url
        self.ui_ready = ui_ready
        self.worker_pid = worker_pid
        self.log_path = log_path
        refused = f'свой worker (PID {worker_pid}) отказался стартовать: advisory lock занят'
        if ui_ready:
            message = f'стек уже запущен другим процессом: UI {ui_url} отвечает; {refused}; лог: {log_path}'
        else:
            message = f'на эту БД уже работает другой worker, но UI {ui_url} не отвечает: {refused}; лог: {log_path}'
        super().__init__(message)


def _child_env(*, with_s3: bool = True) -> dict[str, str]:
    """Окружение дочерних процессов с UTF-8: иначе кириллица в логах ломается.

    Когда stdout — пайп, Python на Windows берёт locale-кодировку (cp1251), а
    лог читается как UTF-8, поэтому сообщения превращаются в нечитаемые символы.

    При `with_s3` процессы переключаются на S3-хранилище исходных байтов;
    endpoint по умолчанию — loopback-порт compose-сервиса `s3`.
    """
    env: dict[str, str] = {
        **os.environ,
        'SISYPHUS_RUN_EXECUTION_MODE': 'worker',
        'PYTHONUNBUFFERED': '1',
        'PYTHONIOENCODING': 'utf-8',
        'PYTHONUTF8': '1',
    }
    if with_s3:
        env['STORAGE_BACKEND'] = 's3'
        env.setdefault('STORAGE_S3__ENDPOINT_URL', DEFAULT_S3_ENDPOINT)
        # Compose читает SISYPHUS_S3_* для SeaweedFS, приложение — STORAGE_S3__*.
        # Переносим общие dev-креды, не перекрывая явную настройку приложения.
        for public, app in (
            ('SISYPHUS_S3_ACCESS_KEY', 'STORAGE_S3__ACCESS_KEY'),
            ('SISYPHUS_S3_SECRET_KEY', 'STORAGE_S3__SECRET_KEY'),
        ):
            if env.get(public) and not env.get(app):
                env[app] = env[public]
        env.setdefault('STORAGE_S3__ACCESS_KEY', DEFAULT_S3_ACCESS_KEY)
        env.setdefault('STORAGE_S3__SECRET_KEY', DEFAULT_S3_SECRET_KEY)
    return env


def _wait_for(
    probe: Callable[[], bool],
    *,
    timeout: float,
    interval: float = 1.0,
    what: str,
    process: object | None = None,
    log_path: Path | None = None,
) -> None:
    """Дождаться условия, не дожидаясь таймаута при падении процесса.

    Args:
        probe: Проверка готовности.
        timeout: Предел ожидания в секундах.
        interval: Пауза между проверками.
        what: Имя ожидаемого компонента для сообщения.
        process: Дочерний процесс (`poll()`), падение которого обрывает ожидание.
        log_path: Лог процесса для сообщения об ошибке.

    Raises:
        RuntimeError: Процесс завершился или готовность не наступила за `timeout`.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process is not None and getattr(process, 'poll', lambda: None)() is not None:
            raise RuntimeError(f'Процесс «{what}» завершился при старте; см. {log_path}')
        if probe():
            return
        time.sleep(interval)
    suffix = f'; см. {log_path}' if log_path is not None else ''
    raise RuntimeError(f'Не дождались готовности: {what} (timeout {timeout:.0f}s){suffix}')


def _attempt_log_path(name: str) -> Path:
    """Уникальный путь лога попытки: повтор в ту же секунду не делит файл.

    Метка содержит время и PID оркестратора, счётчик разводит UI и его повтор
    внутри одного запуска.
    """
    stamp = f'{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    candidate = LOGS_DIR / f'{name}.{stamp}.log'
    counter = 2
    while candidate.exists():
        candidate = LOGS_DIR / f'{name}.{stamp}-{counter}.log'
        counter += 1
    return candidate


class _Background:
    """Дочерний долгоживущий процесс с логом и поиском строки готовности.

    Вывод попытки пишется в собственный файл `logs/<name>.<метка>-<pid>.log`, а
    `logs/<name>.log` — общий хвост всех попыток: он только дописывается, поэтому
    повторный запуск не стирает лог живого процесса. Логика (готовность,
    классификация отказа, сбой сборки) читает файл попытки и не видит чужих
    строк.
    """

    def __init__(
        self,
        name: str,
        command: Sequence[str],
        *,
        ready_line: str = WORKER_READY_LINE,
        with_s3: bool = True,
        env_overrides: Mapping[str, str] | None = None,
    ) -> None:
        """Запустить процесс и начать писать его вывод в лог попытки и общий хвост."""
        LOGS_DIR.mkdir(exist_ok=True)
        self.name = name
        self._ready_line = ready_line
        self._log_path = _attempt_log_path(name)
        self._tail_path = LOGS_DIR / f'{name}.log'
        # `a` вместо `w`: файл попытки уникален, но обрезать чужой лог нельзя
        # даже при совпадении метки.
        self._log = self._log_path.open('a', encoding='utf-8')
        self._tail = self._tail_path.open('a', encoding='utf-8')
        self.ready = threading.Event()
        env = _child_env(with_s3=with_s3)
        if env_overrides:
            env.update(env_overrides)
        self.process = subprocess.Popen(  # noqa: S603 - команды фиксированы скриптом
            list(command),
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0) if os.name == 'nt' else 0,
            start_new_session=os.name != 'nt',
        )
        started = time.strftime('%Y-%m-%d %H:%M:%S')
        self._tail.write(f'=== запуск {started} (PID {self.process.pid}): {" ".join(command)} ===\n')
        self._tail.flush()
        self._pump_thread = threading.Thread(target=self._pump, daemon=True)
        self._pump_thread.start()

    @property
    def log_path(self) -> Path:
        """Путь к логу этой попытки."""
        return self._log_path

    @property
    def tail_path(self) -> Path:
        """Путь к общему хвосту попыток этого процесса."""
        return self._tail_path

    def finish_log(self, *, timeout: float = 5.0) -> None:
        """Дождаться, пока поток чтения допишет лог завершившегося процесса.

        Классификатор причины отказа читает файл: без ожидания последние строки
        остаются в пайпе, и живой стек принимается за сбой запуска.
        """
        self._pump_thread.join(timeout)

    def _pump(self) -> None:
        """Читать вывод процесса, дублировать в логи и ловить маркер готовности."""
        stream = self.process.stdout
        if stream is None:
            return
        for line in stream:
            for handle in (self._log, self._tail):
                handle.write(line)
                handle.flush()
            if self._ready_line in line:
                self.ready.set()

    def stop(self) -> None:
        """Остановить процесс вместе с дочерними."""
        if self.process.poll() is None:
            if os.name == 'nt':
                subprocess.run(  # noqa: S603 - pid собственного процесса
                    ['taskkill', '/F', '/T', '/PID', str(self.process.pid)],  # noqa: S607 - системная утилита
                    capture_output=True,
                    check=False,
                )
            else:
                self.process.terminate()
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self._log.close()
        self._tail.close()


def _compose_command(env: Mapping[str, str]) -> tuple[str, ...]:
    """Вернуть команду compose с учётом платформы (Windows: `docker.exe`).

    `--env-file` нужен для интерполяции `${POSTGRES_PASSWORD}` и `${PHOENIX_*}`:
    compose читает `<проект>/.env` автоматически, а файл стенда живёт в
    `environment/.env.local`. Без файла (первый запуск до `make env`) остаются
    compose-дефолты, а не ошибка отсутствующего `--env-file`.
    """
    raw = env.get('COMPOSE', '').strip()
    if raw:
        return tuple(raw.split())
    if os.name == 'nt' and shutil.which('docker.exe'):
        return ('docker.exe', 'compose', *_env_file_args())
    return ('docker', 'compose', *_env_file_args())


def _env_file_args() -> tuple[str, ...]:
    """Вернуть `--env-file environment/.env.local`, если файл существует."""
    env_file = ROOT / 'environment' / '.env.local'
    # Путь в прямых слешах: shlex.join иначе берёт его в кавычки, а compose
    # получает env-файл с литеральными `'` и падает на CreateFile.
    return ('--env-file', env_file.as_posix()) if env_file.is_file() else ()


def _run_step(step: Step) -> None:
    """Выполнить короткоживущий шаг и упасть с его кодом при ошибке."""
    print(f'==> {step.name}: {" ".join(step.command)}', flush=True)
    completed = subprocess.run(step.command, cwd=ROOT, check=False)  # noqa: S603 - команды фиксированы скриптом
    if completed.returncode != 0:
        raise SystemExit(f'Шаг «{step.name}» завершился с кодом {completed.returncode}')


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI."""
    parser = argparse.ArgumentParser(description='Поднять локальный стек Sisyphus одной командой.')
    parser.add_argument('--no-phoenix', action='store_true', help='не поднимать коллектор трейсов')
    parser.add_argument('--no-s3', action='store_true', help='не поднимать S3 и работать с backend=postgres')
    parser.add_argument('--skip-setup', action='store_true', help='не применять миграции и сидинг')
    parser.add_argument('--no-worker', action='store_true', help='поднять только UI (без worker)')
    parser.add_argument('--dry-run', action='store_true', help='показать план и выйти')
    parser.add_argument('--check', action='store_true', help='проверить изоляцию БД Phoenix и выйти')
    parser.add_argument('--timeout', type=float, default=DEFAULT_READY_TIMEOUT, help='таймаут готовности, сек')
    return parser.parse_args(argv)


def _wait_ui(ui: _Background, *, timeout: float) -> None:
    """Ждать HTTP-готовности UI, обрывая ожидание при падении процесса."""
    _wait_for(
        lambda: _http_ready(UI_URL),
        timeout=timeout,
        what=f'UI {UI_URL}',
        process=ui.process,
        log_path=ui.log_path,
    )


def _launch_ui(*, timeout: float, background: list[_Background], with_s3: bool) -> None:
    """Запустить UI в prebuilt-режиме, дособрав фронтенд при необходимости.

    Перед стартом порт проверяется, затем manifest сверяется со входами и
    устаревшая сборка выполняется один раз (повтор prerender ECONNRESET живёт
    на шаге сборки). UI-процесс получает prebuilt-режим без флагов force,
    чтобы не запустить вторую сборку; один повтор в его логе допускается только
    для известного prerender ECONNRESET из fallback-пути.
    """
    _assert_ui_port_free()
    _ensure_ui_build(with_s3=with_s3)
    ui_env = dict.fromkeys(prebuilt.REBUILD_ENV_VARS, '')
    ui = _Background('ui', ui_command(), with_s3=with_s3, env_overrides=ui_env)
    background.append(ui)
    try:
        _wait_ui(ui, timeout=timeout)
    except RuntimeError:
        if ui.process.poll() is None:
            raise
        ui.stop()
        if not _prerender_econnreset(ui.log_path):
            raise
        failed_log = ui.log_path.with_name(f'{ui.log_path.stem}.build-failure.log')
        ui.log_path.replace(failed_log)
        background.remove(ui)
        print(
            f'UI: сборка фронтенда упала, повтор; лог первой попытки: {failed_log}',
            file=sys.stderr,
            flush=True,
        )
        ui = _Background('ui', ui_command(), with_s3=with_s3, env_overrides=ui_env)
        background.append(ui)
        _wait_ui(ui, timeout=timeout)
    print(f'UI: {UI_URL}', flush=True)


def _launch(
    *,
    with_phoenix: bool,
    no_worker: bool,
    timeout: float,
    background: list[_Background],
    with_s3: bool,
) -> None:
    """Запустить worker и UI, дождаться готовности каждого.

    Дочерние процессы попадают в `background` сразу после старта: прерывание
    на любом шаге готовности обязано остановить уже запущенные процессы, иначе
    worker удерживает advisory lock и следующий запуск падает.
    """
    if not no_worker:
        worker = _Background('worker', worker_command(), with_s3=with_s3)
        background.append(worker)
        try:
            _wait_for(
                worker.ready.is_set,
                timeout=timeout,
                what='worker',
                process=worker.process,
                log_path=worker.log_path,
            )
        except RuntimeError:
            if worker.process.poll() is None:
                raise
            # Второй worker на живую БД штатно выходит по advisory lock: это
            # признак работающего стека, поэтому чужие процессы не трогаем.
            worker.finish_log()
            if not worker_already_running(worker.log_path):
                raise
            already_running = StackAlreadyRunningError(
                ui_url=UI_URL,
                ui_ready=_http_ready(UI_URL),
                worker_pid=worker.process.pid,
                log_path=worker.log_path,
            )
            worker.stop()
            background.remove(worker)
            raise already_running from None
        print(f'worker готов, лог: {worker.log_path}', flush=True)

        memory = _Background(
            'memory-worker',
            memory_worker_command(),
            ready_line=MEMORY_WORKER_READY_LINE,
            with_s3=with_s3,
        )
        background.append(memory)
        _wait_for(
            memory.ready.is_set,
            timeout=timeout,
            what='memory-worker',
            process=memory.process,
            log_path=memory.log_path,
        )
        print(f'memory-worker готов, лог: {memory.log_path}', flush=True)

    _launch_ui(timeout=timeout, background=background, with_s3=with_s3)

    if with_phoenix:
        phoenix = observability_config().phoenix
        _wait_for(lambda: _http_ready(phoenix.health_url), timeout=timeout, what='Phoenix')
        print(f'Phoenix: {phoenix.base_url}', flush=True)


def _report_already_running(exc: StackAlreadyRunningError) -> int:
    """Сообщить о живом стеке и вернуть код выхода.

    Успех — только когда UI действительно отвечает: мёртвый UI при занятой БД
    требует явного отказа, а не «стек уже запущен».
    """
    if exc.ui_ready:
        print(str(exc), flush=True)
        return 0
    print(f'[ERROR] стек не поднят: {exc}', file=sys.stderr)
    return 2


def _print_plan(plan: Sequence[Step], *, with_worker: bool) -> None:
    """Показать план запуска без выполнения (`--dry-run`)."""
    for step in plan:
        print(f'{step.name}: {" ".join(step.command)}')
    if with_worker:
        print(f'worker: {" ".join(worker_command())}')
        print(f'memory-worker: {" ".join(memory_worker_command())}')
    print(f'ui: {" ".join(ui_command())}')


def _supervise(background: Sequence[_Background]) -> NoReturn:
    """Ждать Ctrl+C и падать, если дочерний процесс умер сам."""
    while True:
        time.sleep(1.0)
        for item in background:
            if item.process.poll() is not None:
                raise SystemExit(f'Процесс «{item.name}» завершился; см. {item.log_path}')


def _prepare_optional_sandbox() -> None:
    """Подготовить sandbox-образ при `SANDBOX_ENABLED=true`; сбой не валит стек.

    Worker/UI затем сами увидят недоступный провайдер и соберут VFS-backend со
    скиллами (graceful degradation), поэтому подготовка здесь best-effort.
    """
    clear_config_cache()
    try:
        cfg = SandboxConfig.load()
    except Exception:  # noqa: BLE001 - некорректный env не должен мешать стеку
        return
    if not cfg.enabled:
        return
    completed = subprocess.run(
        (sys.executable, '-m', 'scripts.dev.sandbox_ctl', 'prepare'),
        cwd=ROOT,
        check=False,
    )
    if completed.returncode != 0:
        print(
            '[sandbox] подготовка не удалась; worker продолжит в VFS-режиме со скиллами',
            file=sys.stderr,
            flush=True,
        )


def _serve(
    plan: Sequence[Step],
    *,
    with_phoenix: bool,
    no_worker: bool,
    timeout: float,
    with_s3: bool,
) -> int:
    """Выполнить подготовку, запустить процессы и держать их до Ctrl+C."""
    _prepare_optional_sandbox()
    for step in plan:
        _run_step(step)

    background: list[_Background] = []
    try:
        try:
            _launch(
                with_phoenix=with_phoenix,
                no_worker=no_worker,
                timeout=timeout,
                background=background,
                with_s3=with_s3,
            )
        except StackAlreadyRunningError as exc:
            return _report_already_running(exc)
        except RuntimeError as exc:
            print(f'[ERROR] стек не поднят: {exc}', file=sys.stderr)
            return 2
        print('Стек запущен. Ctrl+C — остановить.', flush=True)
        _supervise(background)
    except KeyboardInterrupt:
        print('\nОстанавливаю…', flush=True)
        return 0
    finally:
        for item in reversed(background):
            item.stop()


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа: подготовка, запуск процессов и ожидание Ctrl+C."""
    args = _parse_args(argv)
    env = os.environ
    try:
        assert_separate_phoenix_db(env)
    except ValueError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 2
    if args.check:
        print('OK: Phoenix не использует БД приложения')
        return 0

    try:
        observability = observability_config(env)
    except ValueError as exc:
        print(f'[ERROR] конфигурация наблюдаемости некорректна: {type(exc).__name__}', file=sys.stderr)
        return 2
    with_phoenix = not args.no_phoenix and observability.enabled and observability.backend == 'phoenix'
    with_s3 = not args.no_s3
    try:
        plan = build_plan(
            with_phoenix=with_phoenix,
            skip_setup=args.skip_setup,
            compose=_compose_command(env),
            with_s3=with_s3,
        )
    except RuntimeError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 2
    if args.dry_run:
        _print_plan(plan, with_worker=not args.no_worker)
        return 0
    return _serve(
        plan,
        with_phoenix=with_phoenix,
        no_worker=args.no_worker,
        timeout=args.timeout,
        with_s3=with_s3,
    )


if __name__ == '__main__':
    raise SystemExit(main())
