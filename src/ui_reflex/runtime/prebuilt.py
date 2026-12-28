"""Freshness manifest prebuilt-фронтенда Reflex UI.

Полная prod-сборка фронтенда дорогая, а перезапуск UI/E2E должен
переиспользовать `.web/build`, пока не изменились явные frontend-входы.
Manifest хранит content-fingerprint: mtime и backend-код в него не входят.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import logging
import os
import secrets
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from pathlib import Path

__all__ = [
    'BUILD_INDEX_RELATIVE',
    'LOCK_RELATIVE',
    'MANIFEST_RELATIVE',
    'MANIFEST_VERSION',
    'REBUILD_ENV_VARS',
    'EnsureBuildResult',
    'PrebuiltBuildError',
    'build_fingerprint',
    'build_index_path',
    'build_lock',
    'context_env',
    'ensure_build',
    'force_rebuild_requested',
    'installed_reflex_version',
    'is_prebuilt_fresh',
    'is_prerender_econnreset_log',
    'lock_path',
    'manifest_path',
    'read_manifest',
    'remove_manifest',
    'write_manifest',
]

#: Путь manifest относительно корня проекта.
MANIFEST_RELATIVE = '.web/.sisyphus-ui-build.json'

#: Готовый prod-бандл, который монтирует Reflex в prebuilt-режиме.
BUILD_INDEX_RELATIVE = '.web/build/client/index.html'

#: Sidecar-файл file lock сборки.
LOCK_RELATIVE = '.web/.sisyphus-ui-build.lock'

#: Версия схемы manifest: несовпадение трактуется как устаревшая сборка.
MANIFEST_VERSION = 1

#: Флаги принудительной пересборки на входе ensure-build.
REBUILD_ENV_VARS = ('SISYPHUS_E2E_REBUILD', 'SISYPHUS_UI_REBUILD')

_TRUTHY = frozenset({'1', 'true', 'yes', 'y', 'on'})

_EXPLICIT_INPUTS = (
    'rxconfig.py',
    'config/ui.toml',
    'src/infrastructure/config/ui.py',
    'pyproject.toml',
    'uv.lock',
    'reflex.lock/package.json',
    'reflex.lock/bun.lock',
)
_INPUT_DIRECTORIES = ('src/ui_reflex', 'assets')
_INPUT_GLOBS = ('config/i18n/*.toml',)
_EXCLUDED_DIR_NAMES = frozenset({'__pycache__', '.pytest_cache', '.ruff_cache', '.mypy_cache'})
_EXCLUDED_SUFFIXES = ('.pyc', '.pyo')

#: Явные env-ключи, влияющие на содержимое frontend-сборки.
_BUILD_ENV_KEYS = (
    'REFLEX_ENV_MODE',
    'REFLEX_BACKEND_PORT',
    'REFLEX_FRONTEND_PORT',
    'REFLEX_API_URL',
    'REFLEX_FRONTEND_PATH',
    'REFLEX_FRONTEND_COMPRESSION_FORMATS',
    'REFLEX_SSR',
    'REFLEX_NO_AUTOPREFIXER',
    'VITE_MINIFY',
    'VITE_SOURCEMAP',
    'REFLEX_USE_NPM',
)
#: Префиксы env-настроек, которые читает UI-конфигурация при сборке.
_BUILD_ENV_PREFIXES = ('SISYPHUS_UI_', 'SISYPHUS_I18N_')
#: Служебные ключи с тем же префиксом, не влияющие на бандл.
_IGNORED_ENV_KEYS = frozenset({'SISYPHUS_UI_REBUILD', 'SISYPHUS_UI_REPLICAS'})

_LOCK_POLL_SECONDS = 0.05
_LOCK_TIMEOUT_SECONDS = 900.0

#: Маркеры известного флейка prerender: обрыв соединения с собственным preview-сервером.
_PRERENDER_ECONNRESET_MARKERS = ('prerender', 'econnreset')

#: Одна повторная попытка сборки после известного prerender ECONNRESET.
_MAX_BUILD_ATTEMPTS = 2

_log = logging.getLogger(__name__)


def manifest_path(root: Path) -> Path:
    """Путь manifest сборки для корня проекта."""
    return root / MANIFEST_RELATIVE


def build_index_path(root: Path) -> Path:
    """Путь собранного `index.html`, который монтирует prebuilt-режим."""
    return root / BUILD_INDEX_RELATIVE


def lock_path(root: Path) -> Path:
    """Путь sidecar-файла блокировки сборки."""
    return root / LOCK_RELATIVE


def installed_reflex_version() -> str:
    """Версия установленного пакета `reflex`; пустая строка, если пакета нет."""
    try:
        return importlib.metadata.version('reflex')
    except importlib.metadata.PackageNotFoundError:
        _log.warning('пакет reflex не найден в окружении')
        return ''


def force_rebuild_requested(environ: Mapping[str, str] | None = None) -> bool:
    """Запрошена ли принудительная пересборка через env.

    Args:
        environ: Окружение процесса; по умолчанию `os.environ`.

    Returns:
        `True` для значений `1`/`true`/`yes`/`y`/`on` в любом из флагов.
    """
    env = os.environ if environ is None else environ
    return any(env.get(name, '').strip().lower() in _TRUTHY for name in REBUILD_ENV_VARS)


def context_env(port: int, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Окружение prod-сборки и prebuilt-запуска с единым портом.

    Args:
        port: Порт frontend/backend, запечённый в бандл и используемый сервером.
        environ: Базовое окружение; по умолчанию `os.environ`.

    Returns:
        Копия окружения с prod-режимом и явными портами.
    """
    env = dict(os.environ if environ is None else environ)
    env['REFLEX_ENV_MODE'] = 'prod'
    env['REFLEX_FRONTEND_PORT'] = str(port)
    env['REFLEX_BACKEND_PORT'] = str(port)
    return env


def _effective_build_env(environ: Mapping[str, str] | None, *, port: int | None) -> dict[str, str]:
    """Собрать снимок build-влияющих env-значений с детерминированными дефолтами."""
    env = os.environ if environ is None else environ
    effective: dict[str, str] = {}
    for key in _BUILD_ENV_KEYS:
        value = env.get(key, '').strip()
        if not value and port is not None and key in ('REFLEX_BACKEND_PORT', 'REFLEX_FRONTEND_PORT'):
            value = str(port)
        if not value and key == 'REFLEX_ENV_MODE':
            value = 'prod'
        effective[key] = value
    for key in sorted(env):
        if key in _IGNORED_ENV_KEYS or not key.startswith(_BUILD_ENV_PREFIXES):
            continue
        effective[key] = env[key].strip()
    return effective


def _directory_input_files(root: Path, directory: str) -> dict[str, Path]:
    """Файлы отслеживаемого каталога без кэшей и скомпилированного Python."""
    base = root / directory
    if not base.is_dir():
        return {}
    files: dict[str, Path] = {}
    for path in base.rglob('*'):
        if not path.is_file():
            continue
        relative_path = path.relative_to(root)
        if any(part in _EXCLUDED_DIR_NAMES for part in relative_path.parts):
            continue
        if path.suffix in _EXCLUDED_SUFFIXES:
            continue
        files[relative_path.as_posix()] = path
    return files


def _iter_input_files(root: Path) -> dict[str, Path]:
    """Перечислить явные frontend-входы; backend-код и тесты сюда не входят."""
    files = {relative: root / relative for relative in _EXPLICIT_INPUTS}
    for directory in _INPUT_DIRECTORIES:
        files.update(_directory_input_files(root, directory))
    for pattern in _INPUT_GLOBS:
        for path in root.glob(pattern):
            if path.is_file():
                files[path.relative_to(root).as_posix()] = path
    return files


def _file_digest(path: Path) -> str:
    """SHA-256 содержимого файла."""
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def build_fingerprint(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    port: int | None = None,
    reflex_version: str | None = None,
) -> str:
    """Посчитать content-fingerprint frontend-входов и окружения сборки.

    Args:
        root: Корень проекта.
        environ: Окружение процесса; по умолчанию `os.environ`.
        port: Порт по умолчанию для отсутствующих `REFLEX_*_PORT`.
        reflex_version: Версия Reflex; по умолчанию установленный пакет.

    Returns:
        SHA-256 hex-дайджест состава, содержимого, версии и env-снимка.
    """
    version = installed_reflex_version() if reflex_version is None else reflex_version
    digest = hashlib.sha256()
    digest.update(f'schema:{MANIFEST_VERSION}\n'.encode())
    digest.update(f'reflex:{version}\n'.encode())
    for key, value in sorted(_effective_build_env(environ, port=port).items()):
        digest.update(f'env:{key}={value}\n'.encode())
    for relative, path in sorted(_iter_input_files(root).items()):
        if path.is_file():
            digest.update(f'file:{relative}:{_file_digest(path)}\n'.encode())
        else:
            digest.update(f'missing:{relative}\n'.encode())
    return digest.hexdigest()


def read_manifest(root: Path) -> dict[str, object] | None:
    """Прочитать manifest; отсутствие или повреждение даёт `None`."""
    path = manifest_path(root)
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        _log.debug('manifest сборки UI отсутствует')
        return None
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning('manifest сборки UI не прочитан', extra={'error_type': type(exc).__name__})
        return None
    try:
        data = json.loads(text)
    except ValueError:
        _log.warning('manifest сборки UI повреждён')
        return None
    return cast('dict[str, object]', data) if isinstance(data, dict) else None


def write_manifest(
    root: Path,
    *,
    fingerprint: str,
    reflex_version: str | None = None,
    created_at: str | None = None,
) -> Path:
    """Атомарно записать manifest с LF-переводом строк.

    Args:
        root: Корень проекта.
        fingerprint: Content-fingerprint собранного фронтенда.
        reflex_version: Версия Reflex; по умолчанию установленный пакет.
        created_at: ISO-время сборки; по умолчанию текущее UTC.

    Returns:
        Путь записанного manifest.
    """
    path = manifest_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    version = installed_reflex_version() if reflex_version is None else reflex_version
    timestamp = datetime.now(UTC).isoformat(timespec='seconds') if created_at is None else created_at
    payload = {
        'version': MANIFEST_VERSION,
        'fingerprint': fingerprint,
        'reflex_version': version,
        'created_at': timestamp,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    temp = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp')
    try:
        with temp.open('w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path


def remove_manifest(root: Path) -> None:
    """Удалить manifest перед новой сборкой, чтобы сбой не оставил старую метку."""
    manifest_path(root).unlink(missing_ok=True)


def is_prebuilt_fresh(
    root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    port: int | None = None,
    reflex_version: str | None = None,
    respect_force: bool = True,
) -> bool:
    """Проверить, что `.web/build` собран из текущих входов и manifest актуален.

    Args:
        root: Корень проекта.
        environ: Окружение процесса; по умолчанию `os.environ`.
        port: Порт по умолчанию для отсутствующих `REFLEX_*_PORT`.
        reflex_version: Версия Reflex; по умолчанию установленный пакет.
        respect_force: Учитывать ли флаги принудительной пересборки.

    Returns:
        `True` только для существующего бандла и совпадающего manifest.
    """
    env = os.environ if environ is None else environ
    if respect_force and force_rebuild_requested(env):
        return False
    if not build_index_path(root).is_file():
        return False
    manifest = read_manifest(root)
    if manifest is None:
        return False
    version = installed_reflex_version() if reflex_version is None else reflex_version
    if manifest.get('version') != MANIFEST_VERSION or manifest.get('reflex_version') != version:
        return False
    try:
        expected = build_fingerprint(root, environ=env, port=port, reflex_version=version)
    except OSError as exc:
        _log.warning('frontend-входы не прочитаны для проверки сборки', extra={'error_type': type(exc).__name__})
        return False
    return manifest.get('fingerprint') == expected


@dataclass(frozen=True, slots=True)
class EnsureBuildResult:
    """Итог ensure-build: переиспользование готовой сборки или новая сборка."""

    built: bool
    manifest: dict[str, object]
    log_path: Path | None = None
    failed_log_path: Path | None = None
    returncode: int = 0


class PrebuiltBuildError(RuntimeError):
    """Ensure-build не получил свежий manifest.

    Attributes:
        reason: `build_failed` — сборка вернула ненулевой код;
            `stale_manifest` — код 0, но manifest не соответствует входам.
        returncode: Код возврата сборки (`0` для `stale_manifest`).
        log_path: Лог последней попытки, если он вёлся.
        failed_log_path: Сохранённый лог первой попытки при повторе, если он был.
    """

    def __init__(
        self,
        *,
        reason: Literal['build_failed', 'stale_manifest'],
        returncode: int,
        log_path: Path | None = None,
        failed_log_path: Path | None = None,
    ) -> None:
        """Сохранить причину и коды ошибки ensure-build в понятном сообщении."""
        self.reason = reason
        self.returncode = returncode
        self.log_path = log_path
        self.failed_log_path = failed_log_path
        if reason == 'build_failed':
            message = f'сборка UI завершилась с кодом {returncode}'
        else:
            message = 'сборка UI не записала актуальный manifest'
        if log_path is not None:
            message = f'{message}; см. {log_path}'
        super().__init__(message)


def is_prerender_econnreset_log(path: Path) -> bool:
    """Отличить известный prerender ECONNRESET от прочих сбоев сборки."""
    try:
        text = path.read_text(encoding='utf-8', errors='replace').lower()
    except OSError as exc:
        _log.debug('лог сборки UI не прочитан', extra={'error_type': type(exc).__name__})
        return False
    return all(marker in text for marker in _PRERENDER_ECONNRESET_MARKERS)


def _fresh_manifest(root: Path, environ: Mapping[str, str]) -> dict[str, object] | None:
    """Вернуть manifest только для действительно свежей prebuilt-сборки."""
    if not is_prebuilt_fresh(root, environ=environ):
        return None
    return read_manifest(root)


def _require_fresh_manifest(
    root: Path,
    environ: Mapping[str, str],
    *,
    log_path: Path | None,
    failed_log_path: Path | None,
) -> dict[str, object]:
    """Проверить manifest после сборки без учёта force-флага."""
    if is_prebuilt_fresh(root, environ=environ, respect_force=False):
        manifest = read_manifest(root)
        if manifest is not None:
            return manifest
    raise PrebuiltBuildError(
        reason='stale_manifest',
        returncode=0,
        log_path=log_path,
        failed_log_path=failed_log_path,
    )


def _retry_source_log(*, log_path: Path | None, attempts: int, enabled: bool) -> Path | None:
    """Вернуть лог попытки для повтора, только если сработал известный флейк."""
    if not enabled or attempts >= _MAX_BUILD_ATTEMPTS or log_path is None:
        return None
    if not is_prerender_econnreset_log(log_path):
        return None
    return log_path


def ensure_build(
    root: Path,
    *,
    runner: Callable[[Path | None], int],
    environ: Mapping[str, str] | None = None,
    new_log_path: Callable[[], Path] | None = None,
    retry_prerender_econnreset: bool = True,
    on_reuse: Callable[[], None] | None = None,
    on_attempt: Callable[[Path | None], None] | None = None,
    on_retry: Callable[[Path], None] | None = None,
) -> EnsureBuildResult:
    """Переиспользовать свежую prebuilt-сборку или пересобрать её один раз.

    Args:
        root: Корень проекта.
        runner: Сборка за один вызов; получает путь лога текущей попытки или `None`.
        environ: Окружение проверки свежести и сборки; по умолчанию `os.environ`.
        new_log_path: Фабрика пути лога на каждую попытку; без неё лог не ведётся.
        retry_prerender_econnreset: Повторить ли один раз известный prerender ECONNRESET.
        on_reuse: Уведомление о переиспользовании без сборки.
        on_attempt: Уведомление перед каждой попыткой сборки с путём её лога.
        on_retry: Уведомление о повторе с путём сохранённого лога первой попытки.

    Returns:
        Итог с manifest и признаком `built`.

    Raises:
        PrebuiltBuildError: Сборка не дала свежий manifest или завершилась ошибкой.
    """
    env = os.environ if environ is None else environ
    manifest = _fresh_manifest(root, env)
    if manifest is not None:
        if on_reuse is not None:
            on_reuse()
        return EnsureBuildResult(built=False, manifest=manifest)
    failed_log_path: Path | None = None
    log_path: Path | None = None
    attempts = 0
    while True:
        attempts += 1
        log_path = new_log_path() if new_log_path is not None else None
        if on_attempt is not None:
            on_attempt(log_path)
        returncode = runner(log_path)
        if returncode == 0:
            break
        retry_source = _retry_source_log(
            log_path=log_path,
            attempts=attempts,
            enabled=retry_prerender_econnreset,
        )
        if retry_source is None:
            raise PrebuiltBuildError(
                reason='build_failed',
                returncode=returncode,
                log_path=log_path,
                failed_log_path=failed_log_path,
            )
        failed_log_path = retry_source.with_name(f'{retry_source.stem}.build-failure.log')
        retry_source.replace(failed_log_path)
        if on_retry is not None:
            on_retry(failed_log_path)
    verified = _require_fresh_manifest(
        root,
        env,
        log_path=log_path,
        failed_log_path=failed_log_path,
    )
    return EnsureBuildResult(
        built=True,
        manifest=verified,
        log_path=log_path,
        failed_log_path=failed_log_path,
        returncode=0,
    )


def _try_acquire_lock(fd: int) -> bool:
    """Один неблокирующий заход на file lock."""
    if sys.platform == 'win32':
        import msvcrt  # noqa: PLC0415 - платформенный API доступен только на Windows

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            _log.debug('lock сборки UI занят', extra={'error_type': type(exc).__name__})
            return False
        return True
    import fcntl  # noqa: PLC0415 - платформенный API доступен только на POSIX

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        _log.debug('lock сборки UI занят', extra={'error_type': type(exc).__name__})
        return False
    return True


def _release_lock(fd: int) -> None:
    """Освободить file lock, открытый на `fd`."""
    if sys.platform == 'win32':
        import msvcrt  # noqa: PLC0415 - платформенный API доступен только на Windows

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError as exc:
            _log.debug('lock сборки UI не освобождён', extra={'error_type': type(exc).__name__})
        return
    import fcntl  # noqa: PLC0415 - платформенный API доступен только на POSIX

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def build_lock(root: Path, *, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Generator[None]:
    """Серийный file lock вокруг изменения `.web/build` и manifest.

    Args:
        root: Корень проекта.
        timeout: Предел ожидания освобождения lock в секундах.

    Raises:
        TimeoutError: Lock не освободился за `timeout`.

    Yields:
        Управление после получения эксклюзивного lock.
    """
    path = lock_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    deadline = time.monotonic() + timeout
    try:
        if sys.platform == 'win32' and os.fstat(fd).st_size == 0:
            os.write(fd, b'\0')
        os.lseek(fd, 0, os.SEEK_SET)
        while not _try_acquire_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f'lock сборки UI не получен за {timeout:.0f}s: {path}')
            time.sleep(_LOCK_POLL_SECONDS)
        acquired = True
        yield
    finally:
        if acquired:
            _release_lock(fd)
        os.close(fd)
