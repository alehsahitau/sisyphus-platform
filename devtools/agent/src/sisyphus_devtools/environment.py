"""Окружение репозитория и безопасный запуск внешних команд.

Модуль только читает: не устанавливает пакеты, не поднимает контейнеры и не
меняет файлы. Подпроцессы запускаются списком аргументов, с явным `cwd`,
таймаутом и урезанным окружением — без `.env`, DSN и ключей.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

ENV_ALLOWLIST = (
    'PATH',
    'PATHEXT',
    'SYSTEMROOT',
    'COMSPEC',
    'TEMP',
    'TMP',
    'HOME',
    'USERPROFILE',
    'APPDATA',
    'LOCALAPPDATA',
    'HOMEDRIVE',
    'HOMEPATH',
    'LANG',
    'LC_ALL',
)
DOTENV_ALLOWED_KEYS = frozenset({'DATABASE_URL', 'PHOENIX_URL', 'PHOENIX_PROJECT_NAME'})
#: Каталог dotenv-файлов стенда и legacy-файл в корне репозитория.
DOTENV_ENV_DIR = 'environment'
DOTENV_LEGACY_FILE = '.env'
DRIVER_SUFFIX = re.compile(r'^postgresql\+\w+://')
DEFAULT_PORTS = (8913, 6006)


class CommandTimeoutError(RuntimeError):
    """Команда превысила отведённый таймаут."""


@dataclass(frozen=True)
class RunOutcome:
    """Результат запуска внешней команды."""

    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False

    @property
    def combined(self) -> str:
        """Склеить потоки для диагностики."""
        return f'{self.stdout}\n{self.stderr}'.strip()


@dataclass(frozen=True)
class Tool:
    """Найденный исполняемый файл."""

    name: str
    path: str
    version: str = ''

    def as_dict(self) -> dict[str, str]:
        """Представить инструмент в JSON-совместимом виде."""
        return {'name': self.name, 'path': display_path(self.path), 'version': self.version}


def display_path(path: str | Path) -> str:
    """Скрыть домашний каталог пользователя в выводе."""
    text = str(path)
    home = str(Path.home())
    return text.replace(home, '~') if home and home in text else text


@dataclass
class Environment:
    """Снимок окружения: пути, порты, наличие БД и Phoenix."""

    repo_root: Path
    tools: dict[str, Tool] = field(default_factory=dict)
    wsl: bool = False
    ports: dict[int, str] = field(default_factory=dict)

    @property
    def platform_name(self) -> str:
        """Имя ОС в терминах отчёта."""
        return platform.system().lower()

    def as_dict(self) -> dict[str, object]:
        """Безопасное представление окружения без секретов."""
        return {
            'os': self.platform_name,
            'wsl': self.wsl,
            'python': platform.python_version(),
            'repo_root': display_path(self.repo_root),
            'tools': {name: tool.as_dict() for name, tool in self.tools.items()},
            'ports': {str(port): state for port, state in sorted(self.ports.items())},
        }


def clean_env() -> dict[str, str]:
    """Собрать урезанное окружение без секретов и переменных проекта."""
    env = {key: value for key, value in os.environ.items() if key.upper() in ENV_ALLOWLIST}
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env.setdefault('NO_COLOR', '1')
    return env


def tool_name(base: str) -> str:
    """Вернуть имя исполняемого файла с `.exe` на Windows."""
    return f'{base}.exe' if os.name == 'nt' else base


def run(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float = 600.0,
    env: dict[str, str] | None = None,
) -> RunOutcome:
    """Запустить команду без shell и вернуть результат с длительностью."""
    started = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - аргументы списком, shell отключён
            argv,
            cwd=str(cwd),
            env=env or clean_env(),
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            check=False,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ''
        stderr = exc.stderr if isinstance(exc.stderr, str) else ''
        return RunOutcome(
            argv=argv,
            returncode=124,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int((time.monotonic() - started) * 1000),
            timed_out=True,
        )
    return RunOutcome(
        argv=argv,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


def find_tool(base: str) -> Tool | None:
    """Найти инструмент, предпочитая `.exe` на Windows."""
    for candidate in (tool_name(base), base):
        path = shutil.which(candidate)
        if path:
            verification = run([path, '--version'], cwd=Path.cwd(), timeout=15)
            version = (verification.stdout or verification.stderr).strip().splitlines()
            return Tool(name=base, path=path, version=version[0][:120] if version else '')
    return None


def is_wsl() -> bool:
    """Определить запуск внутри WSL."""
    if platform.system() != 'Linux':
        return False
    try:
        return 'microsoft' in Path('/proc/version').read_text(encoding='utf-8').lower()
    except OSError:
        return False


def port_state(port: int, host: str = '127.0.0.1') -> str:
    """Проверить порт: `busy`, если кто-то принимает соединения, иначе `free`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return 'busy' if sock.connect_ex((host, port)) == 0 else 'free'


@lru_cache(maxsize=1)
def repo_root() -> Path:
    """Найти корень репозитория от расположения пакета."""
    override = os.environ.get('SISYPHUS_ROOT')
    if override:
        return Path(override).resolve()
    return Path(__file__).resolve().parents[4]


def resource_dir(name: str) -> Path:
    """Каталог ресурсов toolkit (`config`, `clients`) в source- и wheel-раскладке."""
    package = Path(__file__).resolve().parent
    source = package.parents[1] / name
    return source if source.is_dir() else package / name


def detect_environment() -> Environment:
    """Собрать окружение: инструменты и состояние портов."""
    env = Environment(
        repo_root=repo_root(),
        wsl=is_wsl(),
        tools={name: tool for name in ('uv', 'git', 'make', 'docker') if (tool := find_tool(name)) is not None},
    )
    env.ports = {port: port_state(port) for port in DEFAULT_PORTS}
    return env


def dotenv_candidates(root: Path | None = None) -> tuple[Path, ...]:
    """Вернуть dotenv-файлы стенда в порядке убывания приоритета.

    Диагностика должна видеть тот же DSN, что и приложение: файлы переехали в
    `environment/`, корневой `.env` остался только legacy-путём. В `prod`
    локальный оверлей пропускается — личный файл не описывает production.
    """
    base = (root or repo_root()) / DOTENV_ENV_DIR
    profile = (os.environ.get('APP_ENV', '') or 'local').strip().lower() or 'local'
    candidates: list[Path] = []
    if profile != 'prod':
        candidates.append(base / '.env.local')
    candidates.append(base / f'.env.{profile}')
    candidates.append(base / '.env')
    candidates.append((root or repo_root()) / DOTENV_LEGACY_FILE)
    return tuple(candidates)


def read_dotenv_value(key: str) -> str | None:
    """Прочитать безопасный ключ из dotenv-файлов стенда, не раскрывая остальные строки."""
    if key not in DOTENV_ALLOWED_KEYS:
        return None
    for env_file in dotenv_candidates():
        if not env_file.is_file():
            continue
        for line in env_file.read_text(encoding='utf-8', errors='replace').splitlines():
            name, separator, value = line.partition('=')
            if separator and name.strip() == key:
                resolved = value.strip().strip('"').strip("'")
                if resolved:
                    return resolved
    return None


def normalize_dsn(dsn: str) -> str:
    """Привести SQLAlchemy-DSN к виду, который понимают psycopg и `postgres-mcp`."""
    return DRIVER_SUFFIX.sub('postgresql://', dsn)


def database_dsn() -> str | None:
    """Вернуть DSN из окружения или `.env`; драйвер нормализуется к `postgresql`."""
    raw = os.environ.get('DATABASE_URL') or read_dotenv_value('DATABASE_URL')
    if not raw:
        return None
    return normalize_dsn(raw.strip())


def phoenix_base_url() -> str:
    """Читать адрес Phoenix из окружения, не подставляя удалённые хосты."""
    raw = os.environ.get('PHOENIX_URL') or os.environ.get('PHOENIX_COLLECTOR_ENDPOINT') or 'http://localhost:6006'
    return raw.rstrip('/')


def phoenix_project_name() -> str:
    """Имя проекта трассировки по умолчанию."""
    return os.environ.get('PHOENIX_PROJECT_NAME') or 'sisyphus'


def phoenix_health(timeout: float = 2.0) -> dict[str, object]:
    """Проверить `/healthz` Phoenix коротким запросом."""
    url = f'{phoenix_base_url()}/healthz'
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - только локальный http
            body = response.read(200).decode('utf-8', errors='replace')
            return {
                'reachable': response.status == 200,
                'status': response.status,
                'latency_ms': int((time.monotonic() - started) * 1000),
                'body': body.strip()[:120],
            }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {
            'reachable': False,
            'status': None,
            'latency_ms': int((time.monotonic() - started) * 1000),
            'error': type(exc).__name__,
        }


def project_python() -> str:
    """Версия Python текущего интерпретатора toolkit."""
    return sys.version.split()[0]
