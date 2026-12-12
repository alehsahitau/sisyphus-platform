"""Единая браузерная сессия: lock, конфиг Playwright MCP и запуск обёртки.

E2E-тесты и интерактивная MCP-сессия делят порт 8913 и браузерный контур,
поэтому одновременно они не запускаются. Lock — advisory: его держит обёртка
MCP, а `check --scope ui` уважает.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sisyphus_devtools.diagnostics import ui_preflight
from sisyphus_devtools.environment import clean_env, repo_root, resource_dir
from sisyphus_devtools.report import Result

#: Без heartbeat lock живёт 6 часов; с heartbeat — секунды без обновления.
LOCK_STALE_SECONDS = 6 * 60 * 60
#: Heartbeat MCP-сессии: обновляет mtime lock-файла.
LOCK_HEARTBEAT_SECONDS = 15
#: Сколько секунд без heartbeat считать владельца мёртвым.
LOCK_HEARTBEAT_STALE_SECONDS = 3 * LOCK_HEARTBEAT_SECONDS
PACKAGE_DIR = Path(__file__).resolve().parent
AGENT_DIR = PACKAGE_DIR.parents[1] if (PACKAGE_DIR.parents[1] / 'config').is_dir() else PACKAGE_DIR
CONFIG_PATH = resource_dir('config') / 'playwright.toml'
LOCAL_BIN = AGENT_DIR / 'node_modules' / '.bin' / 'mcp-server-playwright'
WINDOWS_CHROMIUM = (Path('chrome-win64') / 'chrome.exe', Path('chrome-win') / 'chrome.exe')
LINUX_CHROMIUM = (Path('chrome-linux') / 'chrome', Path('chrome-linux64') / 'chrome')
MAC_CHROMIUM = (Path('chrome-mac') / 'Chromium.app' / 'Contents' / 'MacOS' / 'Chromium',)


def _browsers_root() -> Path:
    override = os.environ.get('PLAYWRIGHT_BROWSERS_PATH')
    if override:
        return Path(override)
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'ms-playwright'
    if platform.system() == 'Darwin':
        return Path.home() / 'Library' / 'Caches' / 'ms-playwright'
    return Path.home() / '.cache' / 'ms-playwright'


def _revision(path: Path) -> int:
    suffix = path.name.rsplit('-', 1)[-1]
    return int(suffix) if suffix.isdigit() else 0


def _expected_revision() -> int | None:
    manifest = AGENT_DIR / 'node_modules' / 'playwright-core' / 'browsers.json'
    if not manifest.is_file():
        return None
    try:
        payload = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    for item in payload.get('browsers', []) if isinstance(payload, dict) else []:
        if isinstance(item, dict) and item.get('name') == 'chromium':
            raw = item.get('revision')
            if raw is None:
                return None
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
    return None


def shared_chromium() -> Path | None:
    """Найти Chromium из кэша Python Playwright, предпочитая ревизию Node Playwright."""
    root = _browsers_root()
    if not root.is_dir():
        return None
    relatives = (
        WINDOWS_CHROMIUM if os.name == 'nt' else (MAC_CHROMIUM if platform.system() == 'Darwin' else LINUX_CHROMIUM)
    )
    candidates = [
        item
        for item in root.glob('chromium-*')
        if re.fullmatch(r'chromium-(\d+)', item.name) is not None and item.is_dir()
    ]
    expected = _expected_revision()
    candidates.sort(key=lambda item: (int(item.name.rsplit('-', 1)[1]) == expected, _revision(item)), reverse=True)
    for candidate in candidates:
        for relative in relatives:
            binary = candidate / relative
            if binary.is_file():
                return binary
    return None


def _lock_path() -> Path:
    return repo_root() / 'logs' / 'devtools' / 'ui-session.lock'


def load_config() -> dict[str, Any]:
    """Прочитать параметры браузерной сессии из config/playwright.toml."""
    with CONFIG_PATH.open('rb') as handle:
        loaded = tomllib.load(handle)
    section = loaded.get('playwright')
    if not isinstance(section, dict):
        raise ValueError('в config/playwright.toml нет секции [playwright]')
    return section


def _pinned_version(package: str) -> str:
    """Версия npm-пакета из package.json — единственного источника pins."""
    manifest = AGENT_DIR / 'package.json'
    try:
        payload = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return ''
    if not isinstance(payload, dict):
        return ''
    dependencies = payload.get('dependencies')
    if not isinstance(dependencies, dict):
        return ''
    return str(dependencies.get(package) or '').lstrip('^~=')


def _windows_process_alive(pid: int) -> bool:
    """Проверить процесс через kernel32 с корректным 64-битным HANDLE."""
    import ctypes

    windll = getattr(ctypes, 'WinDLL', None)
    if windll is None:
        return False
    kernel32 = windll('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    handle = kernel32.OpenProcess(0x1000, 0, pid)
    if not handle:
        return False
    kernel32.CloseHandle(handle)
    return True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == 'nt':
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Процесс существует, но принадлежит другому пользователю: lock живой.
        return True
    except OSError:
        return False
    return True


def read_lock() -> dict[str, Any] | None:
    """Вернуть активный lock или `None`, если он отсутствует/просрочен.

    Владелец определяется heartbeat'ом, а не только pid: pid может быть
    переиспользован другим процессом или не существовать в пространстве
    имён другой ОС (WSL-клиент и Windows-сервер), и тогда мёртвый lock
    навсегда блокировал браузер. Heartbeat-сессия обновляет mtime файла;
    отсутствие обновлений дольше `LOCK_HEARTBEAT_STALE_SECONDS` — lock
    просрочен, даже если pid «жив».
    """
    path = _lock_path()
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
        stat = path.stat()
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    started = payload.get('started_at', '')
    try:
        age = (datetime.now(tz=UTC) - datetime.fromisoformat(started)).total_seconds()
    except (TypeError, ValueError):
        age = LOCK_STALE_SECONDS + 1
    try:
        pid = int(payload.get('pid', 0))
    except (TypeError, ValueError):
        return None
    if payload.get('heartbeat'):
        silence = (datetime.now(tz=UTC) - datetime.fromtimestamp(stat.st_mtime, tz=UTC)).total_seconds()
        if silence > LOCK_HEARTBEAT_STALE_SECONDS:
            return None
        return payload
    if age > LOCK_STALE_SECONDS or not _pid_alive(pid):
        return None
    return payload


def _remove_if_unchanged(path: Path, before: os.stat_result) -> None:
    """Удалить stale/corrupt lock, только если его не пересоздали между чтением и удалением."""
    try:
        after = path.stat()
    except FileNotFoundError:
        return
    if (before.st_ino, before.st_mtime_ns, before.st_size) == (
        after.st_ino,
        after.st_mtime_ns,
        after.st_size,
    ):
        path.unlink(missing_ok=True)


def acquire(kind: str = 'mcp', *, heartbeat: bool = False) -> Result:
    """Занять браузерную сессию атомарно; `blocked`, если её держит живой процесс.

    `heartbeat=True` помечает lock как продлеваемый: его владелец обязан
    обновлять mtime, иначе lock считается просроченным через
    `LOCK_HEARTBEAT_STALE_SECONDS`.
    """
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'pid': os.getpid(),
        'kind': kind,
        'started_at': datetime.now(tz=UTC).isoformat(),
        'repo_root': str(repo_root()),
    }
    if heartbeat:
        payload['heartbeat'] = True
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    for _ in range(2):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                before = path.stat()
            except FileNotFoundError:
                continue
            active = read_lock()
            if active is not None:
                return Result(
                    operation='ui-acquire',
                    status='blocked',
                    reason='ui_session_active',
                    details={
                        'pid': active.get('pid'),
                        'kind': active.get('kind'),
                        'started_at': active.get('started_at'),
                    },
                )
            _remove_if_unchanged(path, before)
            continue
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(body)
        return Result(operation='ui-acquire', status='ok', artifacts=[str(path.relative_to(repo_root()))])
    return Result(operation='ui-acquire', status='blocked', reason='lock_race')


def release() -> Result:
    """Снять свой lock; чужой не трогается, повреждённый — удаляется."""
    path = _lock_path()
    if not path.is_file():
        return Result(operation='ui-release', status='skipped', reason='lock_absent')
    active = read_lock()
    if active is None:
        path.unlink(missing_ok=True)
        return Result(operation='ui-release', status='ok', reason='stale_lock_removed')
    if int(active.get('pid', 0)) != os.getpid():
        return Result(operation='ui-release', status='blocked', reason='lock_owned_by_other')
    path.unlink(missing_ok=True)
    return Result(operation='ui-release', status='ok')


def status() -> dict[str, Any]:
    """Показать preflight UI и состояние браузерного lock.

    Lock защищает от второй MCP-сессии; e2e отсекается занятым портом 8913,
    поэтому сам lock не переводит статус в `blocked`.
    """
    blocked, preflight = ui_preflight()
    active = read_lock()
    payload = Result(
        operation='ui-status',
        status='blocked' if blocked is not None else 'ok',
        reason=blocked.reason if blocked is not None else '',
        details={'preflight': preflight, 'session': active},
    )
    return payload.as_dict()


def mcp_command(config: dict[str, Any]) -> list[str]:
    """Собрать команду Playwright MCP с едиными флагами и закреплённой версией."""
    package = str(config.get('mcp_package', '@playwright/mcp'))
    version = str(config.get('mcp_version') or _pinned_version(package))
    spec = f'{package}@{version}' if version else package
    args = [f'--browser={config.get("browser", "chromium")}']
    if config.get('headless', True):
        args.append('--headless')
    if config.get('isolated', True):
        args.append('--isolated')
    args.append(f'--viewport-size={config.get("viewport", "1280x720")}')
    if config.get('share_browser', True):
        chromium = shared_chromium()
        if chromium is not None:
            args.append(f'--executable-path={chromium}')
    output_dir = repo_root() / str(config.get('output_dir', 'logs/devtools/playwright'))
    output_dir.mkdir(parents=True, exist_ok=True)
    args.append(f'--output-dir={output_dir}')
    local = next(
        (
            candidate
            for candidate in (LOCAL_BIN.with_suffix('.exe'), LOCAL_BIN.with_suffix('.cmd'), LOCAL_BIN)
            if candidate.is_file()
        ),
        None,
    )
    if local is not None:
        return [str(local), *args]
    bun = shutil.which('bun.exe') or shutil.which('bun')
    if bun:
        return [bun, 'x', '--bun', spec, *args]
    npx = shutil.which('npx.exe') or shutil.which('npx')
    if npx:
        return [npx, '-y', spec, *args]
    raise FileNotFoundError('нужен bun или npx для запуска Playwright MCP')


def _heartbeat(stop: threading.Event) -> None:
    """Обновлять mtime lock-файла, пока сессия жива."""
    path = _lock_path()
    while not stop.wait(LOCK_HEARTBEAT_SECONDS):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return
        if payload.get('pid') != os.getpid():
            return
        try:
            os.utime(path)
        except OSError:
            return


def run_mcp() -> int:
    """Обёртка MCP: взять lock с heartbeat, запустить Playwright MCP, снять lock."""
    held = acquire('mcp', heartbeat=True)
    if held.status != 'ok':
        print(json.dumps(held.as_dict(), ensure_ascii=False), file=sys.stderr)
        return 2
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(stop,), daemon=True).start()
    try:
        command = mcp_command(load_config())
        process = subprocess.Popen(  # noqa: S603 - аргументы списком, shell отключён
            command,
            cwd=str(repo_root()),
            env=clean_env(),
            stdin=None,
            stdout=None,
            stderr=None,
            shell=False,
        )
        return process.wait()
    finally:
        stop.set()
        release()
