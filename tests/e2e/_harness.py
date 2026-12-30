"""Инфраструктура E2E: владение стеком, session-lock, логи и артефакты падений.

Стек поднимается на одном порту `DEFAULT_BACKEND_PORT` и одной изолированной
целевой БД (`SISYPHUS_E2E_DATABASE_URL`; dev/dotenv fallback запрещён), поэтому
параллельный прогон координируется файловым lock-ом `.ui_tests/e2e.lock`, а
остановка затрагивает только собственное дерево процессов — чужие слушатели
порта не убиваются. Дочерние UI/worker получают очищенное окружение только с
target DSN. Серверный/worker-лог пишется в `.ui_tests/` с построчным flush,
чтобы ошибка старта и `pytest_terminal_summary` показывали причину.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from scripts.dev import e2e_db

from src.ui_reflex.runtime import prebuilt
from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = PROJECT_ROOT / '.ui_tests'
SERVER_LOG_PATH = E2E_DIR / 'e2e-server.log'
WORKER_LOG_PATH = E2E_DIR / 'e2e-worker.log'
UI_BUILD_LOG_PATH = E2E_DIR / 'e2e-ui-build.log'
LOCK_PATH = E2E_DIR / 'e2e.lock'
FAILURES_DIR = E2E_DIR / 'failures'

E2E_USER = 'e2e-reflex-user'
E2E_USERNAME = 'e2e'
E2E_PASSWORD = 'e2e-pass'  # noqa: S105 - тестовый пароль
DEFAULT_PORT = DEFAULT_BACKEND_PORT
BASE_URL = f'http://localhost:{DEFAULT_PORT}'

SERVER_STARTUP_TIMEOUT_SEC = 300.0
WORKER_STARTUP_TIMEOUT_SEC = 120.0
PORT_RELEASE_TIMEOUT_SEC = 15.0
STOP_TIMEOUT_SEC = 15.0
WORKER_READY_LINE = 'durable worker'
DEFAULT_PAGE_TIMEOUT_MS = 45_000
LOG_MAX_BYTES = 8_000_000
LOG_TAIL_LINES = 400
LOG_ERROR_TAIL_LINES = 40
SUMMARY_TAIL_LINES = 20

_DSN_CREDENTIALS = re.compile(r'((?:postgres(?:ql)?(?:\+[A-Za-z0-9_]+)?)://)([^:@/\s]+):([^@/\s]+)@')
_SECRET_TOKEN = re.compile(
    r'\b(?:xoxb-[0-9A-Za-z-]+|xoxp-[0-9A-Za-z-]+|gh[pousr]_[0-9A-Za-z]+'
    r'|sk-[0-9A-Za-z_-]{8,}|AKIA[0-9A-Z]{16}|glpat-[0-9A-Za-z_-]{10,})\b'
)
_QUERY_SECRET = re.compile(r'([?&](?:token|password|passwd|secret|key|api_key|access_token)=)[^&\s]+', re.IGNORECASE)
_SHARE_PATH = re.compile(r'(/share/)[^/?#\s]+')
_PYTEST_PHASE = re.compile(r'\s+\((?:call|setup|teardown)\)$')
_SLUG_INVALID = re.compile(r'[^0-9A-Za-z._-]+')
_CORRUPT_LOCK_GRACE_SEC = 5.0

#: Порт, PID-борьба и ожидание готовности не должны зависать в тестах.
_POLL_INTERVAL_SEC = 0.2
_HTTP_TIMEOUT_SEC = 2.0
_LOCK_POLL_INTERVAL_SEC = 0.05

_KERNEL32: Any = None
_KERNEL32_CONFIGURED = False
_PROBE_ACCESS_DENIED = 5
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _FileTime(ctypes.Structure):
    _fields_ = [('dwLowDateTime', ctypes.c_ulong), ('dwHighDateTime', ctypes.c_ulong)]


class PortBusyError(RuntimeError):
    """Порт E2E-стенда занят; чужой слушатель не останавливается."""


class E2ELockBusyError(RuntimeError):
    """Session-lock занят живым владельцем; второй прогон не стартует."""

    def __init__(self, path: Path, owner: LockInfo | None) -> None:
        self.path = path
        self.owner = owner
        owner_text = owner.describe() if owner is not None else 'нечитаемый или чужой lock'
        super().__init__(
            f'E2E-сессия уже запущена: {path} занят ({owner_text}); '
            'остановите её или дождитесь завершения (чужой lock не удаляется)'
        )


@dataclass(frozen=True, slots=True)
class LockInfo:
    """Содержимое session-lock без секретов и DSN целиком."""

    pid: int
    start_time: str
    boot_id: str
    host: str
    port: int
    db: str
    token: str
    created_at: str

    def as_dict(self) -> dict[str, str | int]:
        return {
            'pid': self.pid,
            'start_time': self.start_time,
            'boot_id': self.boot_id,
            'host': self.host,
            'port': self.port,
            'db': self.db,
            'token': self.token,
            'created_at': self.created_at,
        }

    def describe(self) -> str:
        return f'pid={self.pid}, host={self.host}, port={self.port}, db={self.db or "?"}, started={self.created_at}'


class SessionLock:
    """Владение session-lock: снимает только свой файл по token."""

    def __init__(self, path: Path, info: LockInfo) -> None:
        self.path = path
        self.info = info

    @property
    def token(self) -> str:
        return self.info.token

    def release(self) -> bool:
        """Удалить lock, только если он всё ещё принадлежит этому владельцу."""
        try:
            raw = self.path.read_text(encoding='utf-8')
            data = json.loads(raw)
        except FileNotFoundError, OSError, json.JSONDecodeError:
            return False
        if not isinstance(data, dict) or data.get('token') != self.token:
            return False
        with contextlib.suppress(FileNotFoundError, OSError):
            self.path.unlink()
        return True


def sanitize_text(text: str, *, limit: int = 4000) -> str:
    """Убрать из диагностического текста пароли DSN, токены и query-секреты."""
    value = _DSN_CREDENTIALS.sub(r'\1<redacted>@', text)
    value = _SECRET_TOKEN.sub('<token>', value)
    value = _QUERY_SECRET.sub(r'\1<redacted>', value)
    value = _SHARE_PATH.sub(r'\1<redacted>', value)
    if len(value) > limit:
        return value[:limit] + '…'
    return value


def database_name(dsn: str) -> str:
    """Имя БД из DSN без кредов; пустая строка, если DSN не PostgreSQL."""
    value = dsn.strip()
    if not value:
        return ''
    normalized = value.replace('postgresql+asyncpg://', 'postgresql://').replace(
        'postgresql+psycopg://', 'postgresql://'
    )
    if not normalized.startswith(('postgresql://', 'postgres://')):
        return ''
    rest = normalized.split('://', 1)[1]
    if '@' in rest:
        rest = rest.rsplit('@', 1)[1]
    path = rest.split('/', 1)[1] if '/' in rest else ''
    return path.split('?', 1)[0].strip()


def process_start_marker(pid: int) -> str | None:
    """Идентификатор запуска процесса для защиты lock от PID reuse."""
    if pid <= 0:
        return None
    alive, marker = _process_probe(pid)
    return marker if alive else None


def boot_id() -> str:
    """Идентификатор загрузки ОС, если платформа его отдаёт."""
    boot_path = Path('/proc/sys/kernel/random/boot_id')
    try:
        value = boot_path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''
    return value


def _kernel32() -> Any:
    """Лениво настроить kernel32 для Windows-проверки PID."""
    global _KERNEL32, _KERNEL32_CONFIGURED  # noqa: PLW0603 - одноразовая настройка ctypes
    if os.name != 'nt':
        return None
    if _KERNEL32_CONFIGURED:
        return _KERNEL32
    win_dll = getattr(ctypes, 'WinDLL', None)
    if win_dll is None:
        return None
    kernel32 = win_dll('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    ]
    kernel32.GetProcessTimes.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    _KERNEL32 = kernel32
    _KERNEL32_CONFIGURED = True
    return kernel32


def _process_probe(pid: int) -> tuple[bool, str | None]:
    """Проверить, жив ли PID, и вернуть маркер его создания (защита от reuse)."""
    if os.name == 'nt':
        return _windows_probe(pid)
    return _posix_probe(pid)


def _windows_last_error() -> int:
    """Код последней ошибки WinAPI; вне Windows атрибут `ctypes` отсутствует."""
    getter: Any = getattr(ctypes, 'get_last_error', None)
    if getter is None:
        return 0
    return int(getter())


def _windows_probe(pid: int) -> tuple[bool, str | None]:
    if sys.platform != 'win32':
        return False, None
    k32 = _kernel32()
    if k32 is None:
        return False, None
    handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return _windows_last_error() == _PROBE_ACCESS_DENIED, None
    try:
        exit_code = ctypes.c_ulong(0)
        if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True, None
        if exit_code.value != _STILL_ACTIVE:
            return False, None
        creation = _FileTime()
        exit_time = _FileTime()
        kernel_time = _FileTime()
        user_time = _FileTime()
        times_ok = k32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        )
        marker = f'{creation.dwHighDateTime:08x}{creation.dwLowDateTime:08x}' if times_ok else None
        return True, marker
    finally:
        k32.CloseHandle(handle)


def _posix_probe(pid: int) -> tuple[bool, str | None]:
    proc_root = Path('/proc')
    if proc_root.is_dir():
        try:
            text = (proc_root / str(pid) / 'stat').read_text(encoding='utf-8', errors='replace')
        except OSError:
            return False, None
        close_index = text.rfind(')')
        if close_index == -1:
            return False, None
        fields = text[close_index + 2 :].split()
        if len(fields) < 20:
            return True, None
        alive = fields[0] != 'Z'
        return alive, fields[19] if alive else None
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return isinstance(exc, PermissionError), None
    return True, None


def lock_is_stale(info: LockInfo, *, current_host: str | None = None) -> bool:
    """Считать lock протухшим только при доказанной смерти владельца."""
    host = socket.gethostname() if current_host is None else current_host
    if info.host and info.host != host:
        return False
    current_boot = boot_id()
    if info.boot_id and current_boot and info.boot_id != current_boot:
        return True
    alive, marker = _process_probe(info.pid)
    if not alive:
        return True
    return bool(info.start_time and marker and info.start_time != marker)


def _parse_lock_info(data: Any) -> LockInfo | None:
    if not isinstance(data, dict):
        return None
    raw_pid = data.get('pid')
    if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
        return None
    raw_port = data.get('port', DEFAULT_PORT)
    port = raw_port if isinstance(raw_port, int) and not isinstance(raw_port, bool) else DEFAULT_PORT
    return LockInfo(
        pid=raw_pid,
        start_time=str(data.get('start_time') or ''),
        boot_id=str(data.get('boot_id') or ''),
        host=str(data.get('host') or ''),
        port=port,
        db=str(data.get('db') or ''),
        token=str(data.get('token') or ''),
        created_at=str(data.get('created_at') or ''),
    )


def _read_lock(path: Path) -> tuple[bool, LockInfo | None]:
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return True, None
    return True, _parse_lock_info(data)


def _read_existing_lock(path: Path) -> tuple[bool, LockInfo | None]:
    for attempt in range(6):
        exists, info = _read_lock(path)
        if not exists:
            return False, None
        if info is not None:
            return True, info
        if attempt < 5:
            time.sleep(_LOCK_POLL_INTERVAL_SEC)
    return True, None


def _try_create_lock(path: Path, payload: str) -> bool:
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        os.write(fd, payload.encode('utf-8'))
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def _remove_stale_lock(path: Path, expected: LockInfo | None) -> None:
    """Удалить только тот stale-lock, который успели прочитать до удаления."""
    exists, current = _read_lock(path)
    if not exists:
        return
    if expected is None:
        if current is not None:
            return
    elif current is None or current.token != expected.token or current.pid != expected.pid:
        return
    with contextlib.suppress(FileNotFoundError, OSError):
        path.unlink()


def _corrupt_lock_is_old(path: Path) -> bool:
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age > _CORRUPT_LOCK_GRACE_SEC


def _new_lock_info(*, port: int, db_name: str) -> LockInfo:
    pid = os.getpid()
    return LockInfo(
        pid=pid,
        start_time=process_start_marker(pid) or '',
        boot_id=boot_id(),
        host=socket.gethostname(),
        port=port,
        db=db_name,
        token=uuid.uuid4().hex,
        created_at=datetime.now(tz=UTC).isoformat(),
    )


def acquire_session_lock(
    *,
    path: Path = LOCK_PATH,
    port: int = DEFAULT_PORT,
    db_name: str = '',
) -> SessionLock:
    """Атомарно занять session-lock; живой чужой lock не удаляется."""
    path.parent.mkdir(parents=True, exist_ok=True)
    info = _new_lock_info(port=port, db_name=db_name)
    payload = json.dumps(info.as_dict(), ensure_ascii=False, sort_keys=True) + '\n'
    for _ in range(3):
        if _try_create_lock(path, payload):
            return SessionLock(path, info)
        exists, existing = _read_existing_lock(path)
        if not exists:
            continue
        if existing is not None:
            if not lock_is_stale(existing):
                raise E2ELockBusyError(path, existing)
            _remove_stale_lock(path, existing)
            continue
        # Нечитаемый lock мог остаться от оборванной записи: свежий считаем
        # чужим, старый — мусором после падения.
        if _corrupt_lock_is_old(path):
            _remove_stale_lock(path, None)
            continue
        raise E2ELockBusyError(path, None)
    exists, existing = _read_existing_lock(path)
    raise E2ELockBusyError(path, existing if exists else None)


@contextmanager
def session_lock(
    *,
    path: Path = LOCK_PATH,
    port: int = DEFAULT_PORT,
    db_name: str = '',
) -> Generator[SessionLock]:
    """Владеть session-lock на время блока и освободить только свой файл."""
    lock = acquire_session_lock(path=path, port=port, db_name=db_name)
    try:
        yield lock
    finally:
        lock.release()


def read_log_tail(path: Path, *, lines: int = 40) -> str:
    """Хвост файла лога без чтения всего объёма."""
    try:
        with path.open('rb') as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 65536))
            data = handle.read()
    except OSError:
        return ''
    text = data.decode('utf-8', errors='replace')
    return '\n'.join(text.splitlines()[-lines:])


class ProcessLog:
    """Построчный лог процесса: flush на строку, ограниченный хвост и файл."""

    def __init__(
        self,
        path: Path,
        *,
        max_bytes: int = LOG_MAX_BYTES,
        tail_lines: int = LOG_TAIL_LINES,
    ) -> None:
        self.path = path
        self._max_bytes = max_bytes
        self._tail: deque[str] = deque(maxlen=tail_lines)
        self._lock = threading.Lock()
        self._handle: Any = None
        self._written = 0
        self._truncated = False

    def open(self, header: str = '') -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open('w', encoding='utf-8', newline='\n')
        if header:
            self.write_line(header)

    def _write_raw(self, text: str) -> None:
        if self._handle is None:
            return
        self._handle.write(text)
        self._handle.flush()
        self._written += len(text.encode('utf-8'))

    def write_line(self, line: str) -> None:
        text = line if line.endswith('\n') else f'{line}\n'
        with self._lock:
            self._tail.append(text.rstrip('\n'))
            if self._handle is not None and not self._truncated:
                size = len(text.encode('utf-8'))
                if self._written + size <= self._max_bytes:
                    self._write_raw(text)
                else:
                    self._truncated = True
                    self._write_raw('[e2e] лог усечён по лимиту размера\n')

    def contains(self, marker: str) -> bool:
        with self._lock:
            return any(marker in line for line in self._tail)

    def tail(self, *, lines: int = LOG_ERROR_TAIL_LINES) -> str:
        with self._lock:
            selected = list(self._tail)[-lines:]
        return '\n'.join(selected)

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                with contextlib.suppress(OSError):
                    self._handle.close()
                self._handle = None


def attach_output(proc: subprocess.Popen[str], log: ProcessLog) -> threading.Thread:
    """Читать stdout процесса в фоне и писать строки в лог."""
    stream = proc.stdout

    def _reader() -> None:
        if stream is None:
            return
        for line in stream:
            log.write_line(line)

    thread = threading.Thread(target=_reader, name=f'e2e-log-{log.path.name}', daemon=True)
    thread.start()
    return thread


def e2e_database_url(environ: Mapping[str, str] | None = None) -> str:
    """Целевой DSN E2E из `SISYPHUS_E2E_DATABASE_URL` (без dotenv/fallback)."""
    return e2e_db.target_dsn_from_env(environ)


def e2e_plain_dsn(environ: Mapping[str, str] | None = None) -> str:
    """Нормализованный целевой DSN для asyncpg/psycopg."""
    return e2e_db.target_dsn_from_env(environ)


def require_e2e_plain_dsn() -> str:
    """Вернуть целевой DSN или отказать с инструкцией по изолированной БД."""
    target = e2e_database_url()
    if not target:
        raise RuntimeError(e2e_db.skip_hint_message())
    e2e_db.ensure_target_not_dev(target)
    return target


def child_env(*, target_dsn: str | None = None) -> dict[str, str]:
    """Окружение дочерних процессов E2E: worker-режим, principal и только target DSN.

    Все DB/DSN-ключи из `os.environ` и dotenv-теней очищаются/переопределяются
    целевым DSN, поэтому `.env.local` не может привести UI/worker в dev-БД.
    """
    resolved = (target_dsn or '').strip() or e2e_database_url()
    if not resolved:
        raise RuntimeError(e2e_db.skip_hint_message())
    resolved = e2e_db.normalize_plain_dsn(resolved)
    e2e_db.ensure_target_not_dev(resolved)
    env = e2e_db.scrub_db_env(os.environ, target_dsn=resolved)
    env.update(
        {
            'SISYPHUS_RUN_EXECUTION_MODE': 'worker',
            # Короткий lease ускоряет кооперативную отмену: worker проверяет флаг
            # отмены на каждом heartbeat (lease/3), а не ждёт 10 секунд.
            'SISYPHUS_WORKER_LEASE_SECONDS': '6',
            # Файловая память в E2E не активна: честный disabled-экран не требует S3.
            'FILE_MEMORY_ENABLED': 'false',
            'SISYPHUS_REFLEX_USER_ID': E2E_USER,
            'SISYPHUS_BOOTSTRAP_USERNAME': E2E_USERNAME,
            'SISYPHUS_BOOTSTRAP_PASSWORD': E2E_PASSWORD,
            'SISYPHUS_BOOTSTRAP_USER_ID': E2E_USER,
            'PYTHONIOENCODING': 'utf-8',
            'PYTHONUNBUFFERED': '1',
        }
    )
    return env


def _creation_flags() -> int:
    if os.name != 'nt':
        return 0
    return int(getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def spawn_command(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> subprocess.Popen[str]:
    """Запустить команду отдельным процессом с общим окружением E2E."""
    return subprocess.Popen(  # noqa: S603 - команда задаётся тестом, ввод пользователя не участвует
        list(command),
        cwd=PROJECT_ROOT,
        env=child_env() if env is None else dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        start_new_session=os.name != 'nt',
        creationflags=_creation_flags(),
    )


def spawn(module: str, *args: str, env: Mapping[str, str] | None = None) -> subprocess.Popen[str]:
    """Запустить Python-модуль отдельным процессом."""
    return spawn_command([sys.executable, '-m', module, *args], env=env)


def _run_ui_build_once(log_path: Path) -> int:
    """Собрать prod-фронтенд E2E один раз, сохранив вывод в файл лога."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('wb') as log:
        completed = subprocess.run(
            [sys.executable, '-m', 'src.ui_reflex.run', '--build-only'],
            cwd=PROJECT_ROOT,
            env=child_env(),
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    return completed.returncode


def ensure_ui_build() -> bool:
    """Собрать prod-фронтенд, если manifest отсутствует или устарел."""
    build_env = prebuilt.context_env(DEFAULT_PORT, os.environ)

    def _run_attempt(log_path: Path | None) -> int:
        if log_path is None:
            raise RuntimeError('не задан путь лога сборки UI для E2E')
        return _run_ui_build_once(log_path)

    try:
        result = prebuilt.ensure_build(
            PROJECT_ROOT,
            runner=_run_attempt,
            environ=build_env,
            new_log_path=lambda: UI_BUILD_LOG_PATH,
            on_retry=_report_ui_build_retry,
        )
    except prebuilt.PrebuiltBuildError as exc:
        if exc.reason == 'build_failed':
            raise AssertionError(
                f'Сборка UI для E2E завершилась с кодом {exc.returncode}; см. {exc.log_path}'
            ) from None
        raise AssertionError('Сборка UI для E2E не записала актуальный manifest') from None
    return result.built


def _report_ui_build_retry(failed_log: Path) -> None:
    """Сообщить о повторе сборки E2E с путём сохранённого лога первой попытки."""
    sys.stderr.write(
        f'UI: prerender оборвал соединение (ECONNRESET), повтор сборки для E2E; лог первой попытки: {failed_log}\n'
    )
    sys.stderr.flush()


def spawn_ui() -> subprocess.Popen[str]:
    """Запустить Reflex UI в prebuilt-режиме после ensure-build."""
    ensure_ui_build()
    env = child_env()
    for name in prebuilt.REBUILD_ENV_VARS:
        env.pop(name, None)
    return spawn('src.ui_reflex.run', '--prebuilt', env=env)


def port_busy(port: int = DEFAULT_PORT) -> bool:
    """Проверить, принимает ли кто-то соединения на порту (без kill)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(('127.0.0.1', port)) == 0


def ensure_port_free(port: int = DEFAULT_PORT) -> None:
    """Отказать до старта, если порт занят: чужой слушатель не трогаем."""
    if port_busy(port):
        raise PortBusyError(
            f'Порт {port} занят другим процессом: E2E не останавливает чужие процессы; '
            'остановите запущенный Reflex/иной слушатель и повторите'
        )


def wait_port_free(
    port: int = DEFAULT_PORT,
    *,
    timeout: float = PORT_RELEASE_TIMEOUT_SEC,
    interval: float = _POLL_INTERVAL_SEC,
) -> bool:
    """Дождаться освобождения порта после остановки собственного дерева."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not port_busy(port):
            return True
        time.sleep(interval)
    return not port_busy(port)


def _log_tail(log: ProcessLog | None, path: Path, *, lines: int) -> str:
    if log is not None:
        return log.tail(lines=lines)
    return read_log_tail(path, lines=lines)


def _log_contains(log: ProcessLog | None, path: Path, marker: str) -> bool:
    if log is not None:
        return log.contains(marker)
    return marker in read_log_tail(path, lines=LOG_TAIL_LINES)


def wait_http_ready(
    proc: subprocess.Popen[str],
    *,
    log: ProcessLog | None = None,
    url: str = BASE_URL,
    timeout: float = SERVER_STARTUP_TIMEOUT_SEC,
) -> None:
    """Дождаться готовности Reflex-сервера; ошибка показывает лог и хвост."""
    path = log.path if log is not None else SERVER_LOG_PATH
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=_HTTP_TIMEOUT_SEC, follow_redirects=True) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = _log_tail(log, path, lines=LOG_ERROR_TAIL_LINES)
                raise AssertionError(f'Reflex-сервер завершился (код {proc.returncode}); лог: {path}\n{tail}')
            try:
                if client.get(url).status_code == 200:
                    if proc.poll() is not None:
                        tail = _log_tail(log, path, lines=LOG_ERROR_TAIL_LINES)
                        raise AssertionError(
                            f'Reflex-сервер завершился после HTTP 200 (код {proc.returncode}); лог: {path}\n{tail}'
                        )
                    return
            except httpx.HTTPError:
                pass
            time.sleep(_POLL_INTERVAL_SEC)
    tail = _log_tail(log, path, lines=LOG_ERROR_TAIL_LINES)
    raise AssertionError(f'Reflex-сервер не поднялся за {timeout:g} с; лог: {path}\n{tail}')


def wait_worker_ready(
    proc: subprocess.Popen[str],
    *,
    log: ProcessLog | None = None,
    timeout: float = WORKER_STARTUP_TIMEOUT_SEC,
) -> None:
    """Дождаться строки запуска worker'а; ошибка показывает лог и хвост."""
    path = log.path if log is not None else WORKER_LOG_PATH
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _log_contains(log, path, WORKER_READY_LINE):
            return
        if proc.poll() is not None:
            if _log_contains(log, path, WORKER_READY_LINE):
                return
            tail = _log_tail(log, path, lines=LOG_ERROR_TAIL_LINES)
            raise AssertionError(f'E2E worker завершился (код {proc.returncode}); лог: {path}\n{tail}')
        time.sleep(_POLL_INTERVAL_SEC)
    if _log_contains(log, path, WORKER_READY_LINE):
        return
    tail = _log_tail(log, path, lines=LOG_ERROR_TAIL_LINES)
    raise AssertionError(f'E2E worker не стартовал за {timeout:g} с; лог: {path}\n{tail}')


def _windows_taskkill_tree(pid: int) -> None:
    """Остановить только своё дерево процессов по его PID."""
    taskkill = shutil.which('taskkill') or 'taskkill'
    subprocess.run(  # noqa: S603 - системная утилита Windows, PID собственного процесса
        [taskkill, '/F', '/T', '/PID', str(pid)],
        capture_output=True,
        check=False,
    )


def _signal_process_group(pid: int, *, hard: bool = False) -> None:
    """Послать сигнал своей группе процессов (POSIX)."""
    killpg = getattr(os, 'killpg', None)
    sig = getattr(signal, 'SIGKILL' if hard else 'SIGTERM', None)
    if killpg is None or sig is None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        killpg(pid, sig)


def _posix_group_alive(pgid: int) -> bool:
    killpg = getattr(os, 'killpg', None)
    if killpg is None:
        return False
    try:
        killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_posix_tree(proc: Any, *, timeout: float = STOP_TIMEOUT_SEC) -> None:
    """Остановить группу процессов, даже если лидер уже завершился."""
    pgid = proc.pid
    if _posix_group_alive(pgid):
        _signal_process_group(pgid, hard=False)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _posix_group_alive(pgid):
            return
        time.sleep(_POLL_INTERVAL_SEC)
    if _posix_group_alive(pgid):
        _signal_process_group(pgid, hard=True)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)
    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline and _posix_group_alive(pgid):
        time.sleep(_POLL_INTERVAL_SEC)


def _stop_windows_tree(proc: subprocess.Popen[str], *, timeout: float = STOP_TIMEOUT_SEC) -> None:
    """Остановить дерево Windows через taskkill /T по собственному PID."""
    _windows_taskkill_tree(proc.pid)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _windows_taskkill_tree(proc.pid)
        if proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)


def stop_process(proc: subprocess.Popen[str] | None) -> None:
    """Остановить собственный процесс/дерево; чужие процессы не затрагиваются."""
    if proc is None:
        return
    if os.name == 'nt':
        _stop_windows_tree(proc)
    else:
        _stop_posix_tree(proc)


@dataclass(slots=True)
class RunningStack:
    """Поднятый E2E-стек с логами и потоками их чтения."""

    server: subprocess.Popen[str]
    worker: subprocess.Popen[str]
    server_log: ProcessLog
    worker_log: ProcessLog
    server_thread: threading.Thread
    worker_thread: threading.Thread
    port: int = DEFAULT_PORT

    def _finish_logs(self) -> None:
        for thread in (self.worker_thread, self.server_thread):
            thread.join(timeout=2.0)
        self.server_log.close()
        self.worker_log.close()

    def close(self) -> None:
        """Остановить worker и сервер, дождаться свободного порта и закрыть логи."""
        try:
            try:
                stop_process(self.worker)
            finally:
                stop_process(self.server)
        finally:
            self._finish_logs()
        if not wait_port_free(self.port):
            raise RuntimeError(
                f'Порт {self.port} всё ещё занят после остановки своего стека: '
                'слушатель не принадлежит нашему дереву или процесс не завершился; '
                f'логи: {self.server_log.path}, {self.worker_log.path}'
            )


def _stop_partial_stack(
    *,
    server: subprocess.Popen[str] | None,
    worker: subprocess.Popen[str] | None,
    server_log: ProcessLog,
    worker_log: ProcessLog,
    server_thread: threading.Thread | None,
    worker_thread: threading.Thread | None,
    port: int,
) -> None:
    """Убрать частично запущенный стек, не маскируя исходную ошибку старта."""
    try:
        stop_process(worker)
    finally:
        try:
            stop_process(server)
        finally:
            for thread in (worker_thread, server_thread):
                if thread is not None:
                    thread.join(timeout=2.0)
            server_log.close()
            worker_log.close()
    if server is not None and not wait_port_free(port):
        sys.stderr.write(
            f'[e2e] внимание: порт {port} остался занят после остановки своего стека; лог: {server_log.path}\n'
        )


@contextmanager
def stack_processes(*, port: int = DEFAULT_PORT) -> Generator[RunningStack]:
    """Поднять UI + fake worker с логами и гарантированно остановить своё дерево."""
    ensure_port_free(port)
    server_log = ProcessLog(SERVER_LOG_PATH)
    worker_log = ProcessLog(WORKER_LOG_PATH)
    stamp = datetime.now(tz=UTC).isoformat()
    server_log.open(header=f'=== E2E server {stamp} ===')
    worker_log.open(header=f'=== E2E worker {stamp} ===')
    server: subprocess.Popen[str] | None = None
    worker: subprocess.Popen[str] | None = None
    server_thread: threading.Thread | None = None
    worker_thread: threading.Thread | None = None
    try:
        ensure_ui_build()
        server = spawn_ui()
        server_log.write_line(f'spawn: pid={server.pid}, port={port}')
        server_thread = attach_output(server, server_log)
        server_url = f'http://localhost:{port}'
        wait_http_ready(server, log=server_log, url=server_url)
        worker = spawn('tests.e2e._fake_worker')
        worker_log.write_line(f'spawn: pid={worker.pid}')
        worker_thread = attach_output(worker, worker_log)
        wait_worker_ready(worker, log=worker_log)
    except BaseException:
        _stop_partial_stack(
            server=server,
            worker=worker,
            server_log=server_log,
            worker_log=worker_log,
            server_thread=server_thread,
            worker_thread=worker_thread,
            port=port,
        )
        raise
    running = RunningStack(
        server=server,
        worker=worker,
        server_log=server_log,
        worker_log=worker_log,
        server_thread=server_thread,
        worker_thread=worker_thread,
        port=port,
    )
    try:
        yield running
    except BaseException:
        _stop_partial_stack(
            server=server,
            worker=worker,
            server_log=server_log,
            worker_log=worker_log,
            server_thread=server_thread,
            worker_thread=worker_thread,
            port=port,
        )
        raise
    else:
        running.close()


def _resolve_nodeid(nodeid: str | None) -> str:
    if nodeid:
        return nodeid
    current = os.environ.get('PYTEST_CURRENT_TEST', '').strip()
    if current:
        return _PYTEST_PHASE.sub('', current).strip()
    return 'manual'


def nodeid_slug(nodeid: str) -> str:
    """Детерминированное имя каталога артефактов для nodeid."""
    slug = _SLUG_INVALID.sub('-', nodeid).strip('-') or 'test'
    if len(slug) <= 120:
        return slug
    digest = hashlib.sha256(nodeid.encode('utf-8')).hexdigest()[:10]
    return f'{slug[:109]}-{digest}'


def failure_directory(nodeid: str | None = None, *, root: Path | None = None) -> Path:
    """Каталог артефактов падения конкретного nodeid."""
    base = FAILURES_DIR if root is None else root
    return base / nodeid_slug(_resolve_nodeid(nodeid))


def _attempt[T](action: Callable[[], T], *, context: str, default: T) -> T:
    try:
        return action()
    except Exception as exc:  # noqa: BLE001 - артефакт падения best-effort и не маскирует исходную ошибку
        sys.stderr.write(f'[e2e] не удалось сохранить {context}: {type(exc).__name__}\n')
        return default


def _wire_page_errors(page: Any) -> tuple[list[str], list[str], list[str]]:
    combined: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    def _console(message: Any) -> None:
        if message.type == 'error':
            text = str(message.text)
            console_errors.append(text)
            combined.append(text)

    def _pageerror(error: Any) -> None:
        text = str(error)
        page_errors.append(text)
        combined.append(text)

    page.on('console', _console)
    page.on('pageerror', _pageerror)
    return combined, console_errors, page_errors


def _page_snapshot(page: Any, *, directory: Path, name: str) -> dict[str, Any]:
    url = _attempt(lambda: str(page.url), context='page.url', default='')
    title = _attempt(lambda: str(page.title()), context='page.title', default='')
    screenshot = f'{name}.png'

    def _take_shot() -> str:
        page.screenshot(
            path=str(directory / screenshot),
            full_page=False,
            animations='disabled',
            caret='hide',
        )
        return screenshot

    shot = _attempt(_take_shot, context=f'screenshot {screenshot}', default='')
    return {'url': sanitize_text(url), 'title': sanitize_text(title), 'screenshot': shot or None}


def _write_failure_artifacts(
    *,
    nodeid: str,
    error: BaseException,
    pages: Sequence[tuple[Any, list[str], list[str]]],
    root: Path | None = None,
) -> Path:
    base = FAILURES_DIR if root is None else root
    directory = base / nodeid_slug(nodeid)
    if directory.exists():
        _attempt(lambda: shutil.rmtree(directory), context='очистка старого failure-каталога', default=None)
    directory.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for index, (page, console_errors, page_errors) in enumerate(pages):
        name = 'screenshot' if len(pages) == 1 else f'page-{index + 1}'
        snapshot = _page_snapshot(page, directory=directory, name=name)
        snapshot['console_errors'] = [sanitize_text(item) for item in console_errors[-50:]]
        snapshot['page_errors'] = [sanitize_text(item) for item in page_errors[-50:]]
        entries.append(snapshot)
    first = entries[0] if entries else {'url': '', 'title': ''}
    meta: dict[str, Any] = {
        'nodeid': nodeid,
        'time': datetime.now(tz=UTC).isoformat(),
        'error': {
            'type': type(error).__name__,
            'message': sanitize_text(str(error)),
        },
        'url': first['url'],
        'title': first['title'],
        'console_errors': first.get('console_errors', []),
        'page_errors': first.get('page_errors', []),
        'pages': entries,
    }

    def _write_meta() -> None:
        with (directory / 'meta.json').open('w', encoding='utf-8', newline='\n') as handle:
            handle.write(json.dumps(meta, ensure_ascii=False, indent=2) + '\n')

    _attempt(_write_meta, context='meta.json', default=None)
    return directory


def _remove_failure_directory(nodeid: str, *, root: Path | None = None) -> None:
    directory = failure_directory(nodeid, root=root)
    if directory.exists():
        _attempt(lambda: shutil.rmtree(directory), context='очистка своего failure-каталога', default=None)


@contextmanager
def open_page(
    playwright: Any,
    *,
    nodeid: str | None = None,
) -> Generator[tuple[Any, Any, Any, list[str]]]:
    """Страница с автоматическим закрытием и артефактами падения до close()."""
    resolved = _resolve_nodeid(nodeid)
    browser = playwright.chromium.launch()
    try:
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(DEFAULT_PAGE_TIMEOUT_MS)
        combined, console_errors, page_errors = _wire_page_errors(page)
        try:
            yield browser, context, page, combined
        except BaseException as exc:
            captured = exc
            _attempt(
                lambda: _write_failure_artifacts(
                    nodeid=resolved,
                    error=captured,
                    pages=[(page, console_errors, page_errors)],
                ),
                context='failure artifacts',
                default=None,
            )
            raise
        else:
            _remove_failure_directory(resolved)
    finally:
        _attempt(browser.close, context='browser.close', default=None)


@contextmanager
def open_two_pages(
    playwright: Any,
    *,
    nodeid: str | None = None,
) -> Generator[tuple[Any, Any, Any, list[str], list[str]]]:
    """Два независимых контекста с автоматическим закрытием и артефактами падения."""
    resolved = _resolve_nodeid(nodeid)
    browser = playwright.chromium.launch()
    try:
        contexts: list[Any] = []
        pages: list[Any] = []
        combined_lists: list[list[str]] = []
        metadata: list[tuple[Any, list[str], list[str]]] = []
        for _ in range(2):
            context = browser.new_context()
            contexts.append(context)
            page = context.new_page()
            page.set_default_timeout(DEFAULT_PAGE_TIMEOUT_MS)
            combined, console_errors, page_errors = _wire_page_errors(page)
            pages.append(page)
            combined_lists.append(combined)
            metadata.append((page, console_errors, page_errors))
        try:
            yield browser, pages[0], pages[1], combined_lists[0], combined_lists[1]
        except BaseException as exc:
            captured = exc
            _attempt(
                lambda: _write_failure_artifacts(nodeid=resolved, error=captured, pages=metadata),
                context='failure artifacts',
                default=None,
            )
            raise
        else:
            _remove_failure_directory(resolved)
    finally:
        _attempt(browser.close, context='browser.close', default=None)


def format_terminal_summary(*, e2e_dir: Path = E2E_DIR, exitstatus: int = 1) -> list[str]:
    """Строки итоговой сводки: путь артефактов, failure-файлы и хвосты логов."""
    del exitstatus
    if not e2e_dir.exists():
        return []
    lines = [f'E2E artifacts: {e2e_dir}']
    failures_dir = e2e_dir / 'failures'
    artifacts: list[Path] = []
    if failures_dir.is_dir():
        artifacts = sorted(path for path in failures_dir.glob('*/*') if path.is_file())
    if artifacts:
        lines.append('Failure artifacts:')
        lines.extend(f'  {path.relative_to(e2e_dir).as_posix()}' for path in artifacts)
    for name in ('e2e-server.log', 'e2e-worker.log'):
        path = e2e_dir / name
        tail = read_log_tail(path, lines=SUMMARY_TAIL_LINES)
        if tail:
            lines.append(f'--- {path} (tail) ---')
            lines.extend(tail.splitlines())
    return lines
