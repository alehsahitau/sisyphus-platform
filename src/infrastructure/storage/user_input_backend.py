"""Read-only backend `/input/` для исходных файлов пользователя в S3.

Ключи `users/<user_id>/input/<document_id>` принадлежат домену; backend умеет
читать текст (Markdown/TXT/извлечённый текст) и байты для скачивания, перечислять
доступные ключи через переданный `list_keys` и не имеет записи. Бинарный файл
в текстовом `read` — честная ошибка `binary_file`, а не mojibake.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from deepagents.backends.protocol import (
    FILE_NOT_FOUND,
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileData,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import InvalidGlobPatternError, compile_grep_include_glob

from src.domain.user_storage import user_input_prefix
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.domain.ports.contracts import ObjectStorePort

__all__ = ['InputFilesBackend']

_log = get_logger(__name__)


def _log_ignored(reason: str) -> None:
    """Записать DEBUG-след ожидаемого отказа разбора без содержимого файлов."""
    _log.debug('backend исходных файлов: операция отклонена', extra={'reason': reason})


_READ_ONLY_ERROR = "Error: '/input/' is read-only input files."
_MAX_PATH_CHARS = 1024
_MAX_MATCHES = 500


class _InvalidPathError(ValueError):
    """Путь не является безопасным относительным путём внутри `/input/`."""


def _segments(path: str) -> list[str]:
    """Разобрать абсолютный виртуальный путь в безопасные сегменты."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise _InvalidPathError
    if len(path) > _MAX_PATH_CHARS or '\\' in path or '\x00' in path:
        raise _InvalidPathError
    trimmed = path[1:]
    trimmed = trimmed.removesuffix('/')
    if not trimmed:
        return []
    parts = trimmed.split('/')
    if any(not part or part in {'.', '..'} for part in parts):
        raise _InvalidPathError
    return parts


def _paginate(text: str, offset: int, limit: int) -> ReadResult:
    """Нарезать текст на строки с валидными полями пагинации."""
    lines = text.split('\n')
    if lines and lines[-1] == '':
        lines = lines[:-1]
    total = len(lines)
    if total == 0:
        return ReadResult(file_data=FileData(content='', encoding='utf-8'))
    start = max(offset, 0)
    selected = lines[start : start + limit]
    if not selected:
        return ReadResult(error='offset_out_of_range')
    end = start + len(selected)
    return ReadResult(
        file_data=FileData(content='\n'.join(selected) + '\n', encoding='utf-8'),
        total_lines=total,
        start_line=start + 1,
        end_line=end,
        next_offset=end if end < total else None,
    )


class InputFilesBackend(BackendProtocol):
    """Read-only просмотр исходных файлов пользователя в `users/<uid>/input/`."""

    def __init__(
        self,
        *,
        objects: ObjectStorePort,
        user_id: str,
        list_keys: Callable[[str], Awaitable[list[str]]] | None = None,
    ) -> None:
        """Привязать backend к объектному хранилищу и проверенному владельцу."""
        if not user_id or not user_id.strip():
            raise ValueError('user_id обязателен для backend исходных файлов')
        self._objects = objects
        self._user_id = user_id
        self._prefix = user_input_prefix(user_id)
        self._list_keys = list_keys

    def _key(self, rel: str) -> str:
        """Собрать ключ объекта по относительному пути."""
        return f'{self._prefix}{rel}'

    async def _listing(self) -> tuple[list[str], str | None]:
        """Вернуть относительные имена файлов префикса или ошибку листинга."""
        if self._list_keys is None:
            return [], 'input_listing_unavailable'
        try:
            keys = await self._list_keys(self._prefix)
        except Exception as exc:  # noqa: BLE001 - листинг не должен ронять ход
            _log.error(
                'backend исходных файлов: сбой листинга',
                extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return [], 'input_unavailable'
        relative = sorted(
            key[len(self._prefix) :]
            for key in keys
            if isinstance(key, str) and key.startswith(self._prefix) and len(key) > len(self._prefix)
        )
        return relative, None

    async def _read_rel(self, rel: str) -> tuple[bytes | None, str | None]:
        """Прочитать байты относительного пути или вернуть ошибку."""
        try:
            data = await self._objects.get(self._key(rel))
        except Exception as exc:  # noqa: BLE001 - сбой S3 не роняет ход
            _log.error(
                'backend исходных файлов: сбой чтения',
                extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return None, 'input_unavailable'
        if data is None:
            return None, FILE_NOT_FOUND
        return data, None

    async def als(self, path: str) -> LsResult:
        """Показать исходные файлы и каталоги без рекурсии."""
        try:
            parts = _segments(path)
        except _InvalidPathError:
            _log_ignored('ls_invalid_path')
            return LsResult(error='invalid_path')
        relative, error = await self._listing()
        if error is not None:
            return LsResult(error=error)
        base = '/'.join(parts)
        prefix = f'{base}/' if base else ''
        if base and not any(rel == base or rel.startswith(prefix) for rel in relative):
            return LsResult(error='file_not_found')
        if base in relative:
            return LsResult(error='file_not_found')
        dirs: set[str] = set()
        entries: list[FileInfo] = []
        for rel in relative:
            if not rel.startswith(prefix):
                continue
            remainder = rel[len(prefix) :]
            if not remainder:
                continue
            if '/' in remainder:
                dirs.add(remainder.split('/', 1)[0])
                continue
            entries.append({'path': f'/{rel}', 'is_dir': False, 'size': 0})
        entries.extend({'path': f'/{prefix}{name}/', 'is_dir': True, 'size': 0} for name in sorted(dirs))
        entries.sort(key=lambda entry: entry['path'])
        return LsResult(entries=entries)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Прочитать UTF-8 текст файла; бинарный файл — ошибка `binary_file`."""
        try:
            rel = '/'.join(_segments(file_path))
        except _InvalidPathError:
            _log_ignored('read_invalid_path')
            return ReadResult(error='invalid_path')
        if not rel:
            return ReadResult(error='invalid_path')
        if limit <= 0:
            return ReadResult(no_lines_requested=True)
        data, error = await self._read_rel(rel)
        if error is not None or data is None:
            return ReadResult(error=error or FILE_NOT_FOUND)
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            _log_ignored('read_binary_file')
            return ReadResult(error='binary_file')
        return _paginate(text, offset, limit)

    async def agrep(  # noqa: C901, PLR0912 - линейный разбор листинга и фильтров
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Найти дословную подстроку в текстовых исходных файлах."""
        parts: list[str] = []
        if path is not None:
            try:
                parts = _segments(path)
            except _InvalidPathError:
                _log_ignored('grep_invalid_path')
                return GrepResult(error='invalid_path')
        relative, error = await self._listing()
        if error is not None:
            return GrepResult(error=error)
        base = '/'.join(parts)
        prefix = f'{base}/' if base else ''
        candidates = [rel for rel in relative if rel == base or rel.startswith(prefix)] if base else relative
        if base and not candidates:
            return GrepResult(error='file_not_found')
        try:
            matcher = compile_grep_include_glob(glob) if glob else None
        except InvalidGlobPatternError:
            _log_ignored('grep_invalid_pattern')
            return GrepResult(error='invalid_glob')
        cap = max_count if max_count is not None and max_count > 0 else _MAX_MATCHES
        needle = pattern.casefold() if ignore_case else pattern
        matches: list[GrepMatch] = []
        for rel in candidates:
            if matcher is not None:
                candidate = rel[len(prefix) :] if prefix and rel.startswith(prefix) else rel
                if not matcher(candidate):
                    continue
            data, read_error = await self._read_rel(rel)
            if read_error is not None or data is None:
                continue
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError:
                _log_ignored('grep_binary_skipped')
                continue
            for number, line in enumerate(text.split('\n'), start=1):
                haystack = line.casefold() if ignore_case else line
                if needle in haystack:
                    matches.append({'path': f'/{rel}', 'line': number, 'text': line})
                    if len(matches) > cap:
                        return GrepResult(matches=matches[:cap], truncated=True)
        return GrepResult(matches=matches)

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Найти исходные файлы по glob-шаблону."""
        parts: list[str] = []
        if path is not None:
            try:
                parts = _segments(path)
            except _InvalidPathError:
                _log_ignored('glob_invalid_path')
                return GlobResult(error='invalid_path')
        relative, error = await self._listing()
        if error is not None:
            return GlobResult(error=error)
        try:
            matcher = compile_grep_include_glob(pattern)
        except InvalidGlobPatternError:
            _log_ignored('glob_invalid_pattern')
            return GlobResult(error='invalid_glob')
        base = '/'.join(parts)
        prefix = f'{base}/' if base else ''
        if base and not any(rel.startswith(prefix) for rel in relative):
            return GlobResult(error='file_not_found')
        matches: list[FileInfo] = []
        for rel in relative:
            if not rel.startswith(prefix):
                continue
            candidate = rel[len(prefix) :]
            if matcher(candidate):
                matches.append({'path': f'/{rel}', 'is_dir': False, 'size': 0})
        truncated = len(matches) > _MAX_MATCHES
        return GlobResult(matches=matches[:_MAX_MATCHES], truncated=truncated)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Отдать байты исходных файлов (включая бинарные) с ошибкой на путь."""
        responses: list[FileDownloadResponse] = []
        for path in paths:
            try:
                rel = '/'.join(_segments(path))
            except _InvalidPathError:
                _log_ignored('download_invalid_path')
                responses.append(FileDownloadResponse(path=path, content=None, error='invalid_path'))
                continue
            if not rel:
                responses.append(FileDownloadResponse(path=path, content=None, error='invalid_path'))
                continue
            data, error = await self._read_rel(rel)
            responses.append(FileDownloadResponse(path=path, content=data, error=error))
        return responses

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Отказ: исходные файлы только для чтения."""
        del file_path, content
        return WriteResult(error=_READ_ONLY_ERROR)

    async def aedit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Отказ: исходные файлы только для чтения."""
        del file_path, old_string, new_string, replace_all
        return EditResult(error=_READ_ONLY_ERROR)

    async def adelete(self, file_path: str) -> DeleteResult:
        """Отказ: исходные файлы только для чтения."""
        del file_path
        return DeleteResult(error=_READ_ONLY_ERROR)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Отказ для каждого файла: исходные файлы только для чтения."""
        return [FileUploadResponse(path=path, error=_READ_ONLY_ERROR) for path, _content in files]

    def _run_sync(self, factory: Callable[[], Awaitable[Any]], fallback: Any) -> Any:
        """Выполнить async-метод вне event loop; внутри loop вернуть `fallback`."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                return asyncio.run(factory())
            except Exception as exc:  # noqa: BLE001 - sync-граница тоже возвращает результат
                _log.error(
                    'backend исходных файлов: синхронный вызов завершился ошибкой',
                    extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                return fallback
        return fallback

    def ls(self, path: str) -> LsResult:
        """Синхронная обёртка `als`."""
        result = self._run_sync(lambda: self.als(path), LsResult(error='async_only'))
        return result if isinstance(result, LsResult) else LsResult(error='async_only')

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Синхронная обёртка `aread`."""
        result = self._run_sync(lambda: self.aread(file_path, offset, limit), ReadResult(error='async_only'))
        return result if isinstance(result, ReadResult) else ReadResult(error='async_only')

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Синхронная обёртка `agrep`."""
        result = self._run_sync(
            lambda: self.agrep(pattern, path, glob, max_count=max_count, ignore_case=ignore_case),
            GrepResult(error='async_only'),
        )
        return result if isinstance(result, GrepResult) else GrepResult(error='async_only')

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Синхронная обёртка `aglob`."""
        result = self._run_sync(lambda: self.aglob(pattern, path), GlobResult(error='async_only'))
        return result if isinstance(result, GlobResult) else GlobResult(error='async_only')

    def write(self, file_path: str, content: str) -> WriteResult:
        """Синхронный отказ записи."""
        del file_path, content
        return WriteResult(error=_READ_ONLY_ERROR)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Синхронный отказ правки."""
        del file_path, old_string, new_string, replace_all
        return EditResult(error=_READ_ONLY_ERROR)

    def delete(self, file_path: str) -> DeleteResult:
        """Синхронный отказ удаления."""
        del file_path
        return DeleteResult(error=_READ_ONLY_ERROR)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Синхронный отказ загрузки."""
        return [FileUploadResponse(path=path, error=_READ_ONLY_ERROR) for path, _content in files]

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Синхронная обёртка `adownload_files`."""
        fallback = [FileDownloadResponse(path=path, content=None, error='async_only') for path in paths]
        result = self._run_sync(lambda: self.adownload_files(paths), fallback)
        if isinstance(result, list):
            return cast('list[FileDownloadResponse]', result)
        return fallback
