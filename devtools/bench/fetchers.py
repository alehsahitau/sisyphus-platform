"""HTTP-загрузка, checksum и безопасное извлечение tar-архивов."""

from __future__ import annotations

import hashlib
import shutil
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'ArchiveTooLargeError',
    'DownloadedFile',
    'ExtractedFiles',
    'HttpFetcher',
    'extract_selected_members',
    'sha256_file',
]

_USER_AGENT = 'sisyphus-bench/1.0 (+local benchmark sync)'
_DEFAULT_TIMEOUT = 120.0
_DEFAULT_MAX_FILES = 6000
_DEFAULT_MAX_BYTES = 600 * 1024 * 1024
_HTTP_SERVER_ERROR_MIN = 500
_MIN_ARCHIVE_PARTS = 2


class ArchiveTooLargeError(RuntimeError):
    """Архив превысил лимиты безопасного извлечения."""


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    """Результат скачивания файла."""

    path: Path
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ExtractedFile:
    """Извлечённый файл архива."""

    path: str
    size: int
    sha256: str

    def as_dict(self) -> dict[str, Any]:
        """Представление для manifest.json."""
        return {'path': self.path, 'size': self.size, 'sha256': self.sha256}


@dataclass(frozen=True, slots=True)
class ExtractedFiles:
    """Итог извлечения выбранных путей архива."""

    files: tuple[ExtractedFile, ...]
    skipped_unsafe: tuple[str, ...]


class HttpFetcher:
    """Синхронный HTTP-загрузчик с retry на транзиентные ошибки."""

    def __init__(
        self, *, timeout: float = _DEFAULT_TIMEOUT, retries: int = 3, client: httpx.Client | None = None
    ) -> None:
        """Создать загрузчик; тесты могут передать готовый httpx-клиент."""
        self._retries = max(1, retries)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            headers={'User-Agent': _USER_AGENT},
        )

    def close(self) -> None:
        """Закрыть собственный httpx-клиент."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> HttpFetcher:
        """Войти в контекст загрузчика."""
        return self

    def __exit__(self, *_: object) -> None:
        """Закрыть загрузчик при выходе из контекста."""
        self.close()

    def _request(self, method: str, url: str) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(self._retries):
            try:
                response = self._client.request(method, url)
                if response.status_code >= _HTTP_SERVER_ERROR_MIN:
                    response.raise_for_status()
                return response
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_error = exc
                if attempt + 1 >= self._retries:
                    break
                time.sleep(0.5 * (2**attempt))
        raise RuntimeError(f'HTTP {method} {url} failed: {type(last_error).__name__}') from last_error

    def get_json(self, url: str) -> Any:
        """GET JSON; ошибки не содержат заголовков/секретов."""
        response = self._request('GET', url)
        response.raise_for_status()
        return response.json()

    def get_bytes(self, url: str) -> bytes:
        """GET bytes целиком."""
        response = self._request('GET', url)
        response.raise_for_status()
        return response.content

    def download(self, url: str, destination: Path) -> DownloadedFile:
        """Скачать URL потоково в файл, посчитать размер и SHA-256."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp = destination.with_name(f'.{destination.name}.part')
        digest = hashlib.sha256()
        size = 0
        try:
            last_error: Exception | None = None
            for attempt in range(self._retries):
                digest = hashlib.sha256()
                size = 0
                try:
                    with self._client.stream('GET', url) as response:
                        if response.status_code >= _HTTP_SERVER_ERROR_MIN:
                            response.raise_for_status()
                        response.raise_for_status()
                        with temp.open('wb') as handle:
                            for chunk in response.iter_bytes(chunk_size=1024 * 1024):
                                if not chunk:
                                    continue
                                handle.write(chunk)
                                digest.update(chunk)
                                size += len(chunk)
                    last_error = None
                    break
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    last_error = exc
                    if attempt + 1 >= self._retries:
                        break
                    time.sleep(0.5 * (2**attempt))
            if last_error is not None:
                raise RuntimeError(f'HTTP GET {url} failed: {type(last_error).__name__}') from last_error
            temp.replace(destination)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return DownloadedFile(destination, size, digest.hexdigest())


def sha256_file(path: Path) -> str:
    """Посчитать SHA-256 файла потоково."""
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_member_path(name: str) -> PurePosixPath | None:
    """Вернуть относительный POSIX-путь без выхода из каталога."""
    if '\\' in name or name.startswith('/'):
        return None
    parts = [part for part in PurePosixPath(name).parts if part not in {'', '.'}]
    if not parts or any(part == '..' for part in parts):
        return None
    return PurePosixPath(*parts)


def extract_selected_members(  # noqa: C901 - разбор членов архива с проверками безопасности
    archive_path: Path,
    destination: Path,
    *,
    allowed_prefixes: Sequence[str],
    strip_first_component: bool = True,
    max_files: int = _DEFAULT_MAX_FILES,
    max_bytes: int = _DEFAULT_MAX_BYTES,
) -> ExtractedFiles:
    """Безопасно извлечь из tar.gz только файлы под разрешёнными префиксами.

    Симлинки/устройства пропускаются; пути с `..` и абсолютные отклоняются.
    Итоговые относительные пути считаются после снятия корневого каталога
    GitHub-архива (`repo-tag/`).
    """
    destination.mkdir(parents=True, exist_ok=True)
    extracted: list[ExtractedFile] = []
    unsafe: list[str] = []
    total_bytes = 0
    prefix_tuple = tuple(prefix.rstrip('/') + '/' for prefix in allowed_prefixes)
    exact_prefixes = {prefix.rstrip('/') for prefix in allowed_prefixes}
    with tarfile.open(archive_path, mode='r:gz') as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            safe = _safe_member_path(member.name)
            if safe is None:
                unsafe.append(member.name)
                continue
            parts = list(safe.parts)
            if strip_first_component:
                if len(parts) < _MIN_ARCHIVE_PARTS:
                    continue
                parts = parts[1:]
            rel = '/'.join(parts)
            if not rel:
                continue
            if rel not in exact_prefixes and not any(rel.startswith(prefix) for prefix in prefix_tuple):
                continue
            target = PurePosixPath(rel)
            if len(extracted) >= max_files:
                raise ArchiveTooLargeError(f'архив превысил лимит файлов ({max_files})')
            total_bytes += member.size
            if total_bytes > max_bytes:
                raise ArchiveTooLargeError(f'архив превысил лимит размера ({max_bytes} байт)')
            output = destination.joinpath(*target.parts)
            output.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            with source, output.open('wb') as handle:
                shutil.copyfileobj(source, handle)
            extracted.append(ExtractedFile(rel, member.size, sha256_file(output)))
    return ExtractedFiles(tuple(sorted(extracted, key=lambda item: item.path)), tuple(unsafe))
