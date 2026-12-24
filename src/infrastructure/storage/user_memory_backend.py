"""Read-only backend `/memory/` поверх активной ревизии файловой памяти S3.

Маршрут `/memory/` монтируется в `CompositeBackend` пользовательского агента;
backend получает проверенный `user_id` и динамически читает активную ревизию
через `MemoryWorkspaceService` (ревизия не кэшируется в графе). Права записи
нет: `write`/`edit`/`delete`/`upload_files` всегда возвращают ошибку.

Контракт отказов:
    - `enabled=false`, `read_paused`, `unavailable` и сбой S3/БД не бросают
      исключение наружу: каждый метод возвращает структурированный результат
      с `error=...`;
    - относительные пути проверяются до доступа к хранилищу: абсолютный выход,
      `..`, обратные слэши и NUL запрещены;
    - ошибки не содержат текста файлов памяти.
"""

from __future__ import annotations

import asyncio
import fnmatch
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

from src.application.memory_workspace.dto import CoreMemoryStatus
from src.application.memory_workspace.reading import load_active_memory
from src.domain.memory_workspace import MemoryPathError, normalize_memory_path
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from src.application.memory_workspace.dto import MemorySnapshot
    from src.application.memory_workspace.service import MemoryWorkspaceService

__all__ = ['UserMemoryBackend']

_log = get_logger(__name__)

_READ_ONLY_ERROR = "Error: '/memory/' is read-only: memory changes go through the memory curator."
_MAX_PATH_CHARS = 1024
_MAX_GREP_MATCHES = 500


def _log_ignored(reason: str) -> None:
    """Записать DEBUG-след ожидаемого отказа разбора без содержимого файлов."""
    _log.debug('backend файловой памяти: операция отклонена', extra={'reason': reason})


_ERROR_BY_STATUS: dict[CoreMemoryStatus, str] = {
    CoreMemoryStatus.DISABLED: 'memory_disabled',
    CoreMemoryStatus.READ_PAUSED: 'memory_read_paused',
    CoreMemoryStatus.UNAVAILABLE: 'memory_unavailable',
}


class _InvalidPathError(ValueError):
    """Путь не является безопасным относительным путём внутри `/memory/`."""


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


def _file_rel(path: str) -> str:
    """Проверить файловый путь и вернуть относительный путь домена."""
    parts = _segments(path)
    if not parts:
        raise _InvalidPathError
    try:
        return normalize_memory_path('/'.join(parts))
    except MemoryPathError as exc:
        raise _InvalidPathError from exc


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


def _filters(rel_path: str, *, glob: str | None, relative_to: str, ignore_case: bool) -> bool:
    """Проверить glob-фильтр по пути относительно корня поиска."""
    if not glob:
        return True
    candidate = rel_path[len(relative_to) :] if relative_to and rel_path.startswith(relative_to) else rel_path
    try:
        matcher = compile_grep_include_glob(glob)
    except InvalidGlobPatternError:
        _log_ignored('invalid_glob_fallback')
        return fnmatch.fnmatch(candidate.casefold() if ignore_case else candidate, glob)
    return matcher(candidate)


def _grep_files(
    files: Mapping[str, str],
    pattern: str,
    *,
    path_parts: list[str] | None,
    glob: str | None,
    max_count: int | None,
    ignore_case: bool,
) -> GrepResult:
    """Найти дословные совпадения по строкам выбранных файлов."""
    base = '/'.join(path_parts or [])
    relative_to = f'{base}/' if base else ''
    if path_parts and base in files:
        candidates = [base]
        relative_to = ''
    else:
        candidates = sorted(rel for rel in files if not base or rel.startswith(relative_to))
        if path_parts and not candidates:
            return GrepResult(error='file_not_found')
    needle = pattern.casefold() if ignore_case else pattern
    cap = max_count if max_count is not None and max_count > 0 else _MAX_GREP_MATCHES
    matches: list[GrepMatch] = []
    for rel in candidates:
        if not _filters(rel, glob=glob, relative_to=relative_to, ignore_case=ignore_case):
            continue
        for number, line in enumerate(files[rel].split('\n'), start=1):
            haystack = line.casefold() if ignore_case else line
            if needle in haystack:
                matches.append({'path': f'/{rel}', 'line': number, 'text': line})
                if len(matches) > cap:
                    return GrepResult(matches=matches[:cap], truncated=True)
    return GrepResult(matches=matches)


class UserMemoryBackend(BackendProtocol):
    """Read-only файловая память пользователя, смонтированная как `/memory/`."""

    def __init__(self, *, service: MemoryWorkspaceService, user_id: str) -> None:
        """Привязать backend к сервису памяти и проверенному владельцу."""
        if not user_id or not user_id.strip():
            raise ValueError('user_id обязателен для backend памяти')
        self._service = service
        self._user_id = user_id

    async def _load(self) -> tuple[MemorySnapshot | None, str | None]:
        """Проверить доступ и вернуть снимок либо код структурированной ошибки."""
        try:
            active = await load_active_memory(self._service, self._user_id)
        except Exception as exc:  # noqa: BLE001 - backend не роняет ход исключением
            _log.error(
                'backend файловой памяти: сбой чтения состояния',
                extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return None, _ERROR_BY_STATUS[CoreMemoryStatus.UNAVAILABLE]
        if active.status is not CoreMemoryStatus.OK or active.snapshot is None:
            return None, _ERROR_BY_STATUS.get(active.status, 'memory_unavailable')
        return active.snapshot, None

    async def als(self, path: str) -> LsResult:
        """Показать файлы и каталоги активной ревизии без рекурсии."""
        try:
            parts = _segments(path)
        except _InvalidPathError:
            _log_ignored('ls_invalid_path')
            return LsResult(error='invalid_path')
        snapshot, error = await self._load()
        if error is not None or snapshot is None:
            return LsResult(error=error or 'memory_unavailable')
        entries = self._entries(snapshot, parts)
        if entries is None:
            return LsResult(error='file_not_found')
        return LsResult(entries=entries)

    @staticmethod
    def _entries(snapshot: MemorySnapshot, parts: list[str]) -> list[FileInfo] | None:
        """Собрать непосредственных потомков каталога; `None` — каталога нет."""
        base = '/'.join(parts)
        prefix = f'{base}/' if base else ''
        if base and not any(rel == base or rel.startswith(prefix) for rel in snapshot.files):
            return None
        if base in snapshot.files:
            return None
        dirs: set[str] = set()
        files: list[FileInfo] = []
        for rel, text in sorted(snapshot.files.items()):
            if not rel.startswith(prefix):
                continue
            remainder = rel[len(prefix) :]
            if not remainder:
                continue
            if '/' in remainder:
                dirs.add(remainder.split('/', 1)[0])
                continue
            files.append(
                {
                    'path': f'/{rel}',
                    'is_dir': False,
                    'size': len(text.encode('utf-8')),
                }
            )
        entries: list[FileInfo] = [{'path': f'/{prefix}{name}/', 'is_dir': True, 'size': 0} for name in sorted(dirs)]
        entries.extend(files)
        entries.sort(key=lambda entry: entry['path'])
        return entries

    async def aread(
        self,
        file_path: str,
        offset: int = 0,
        limit: int = 2000,
    ) -> ReadResult:
        """Прочитать строки файла памяти с пагинацией."""
        try:
            rel = _file_rel(file_path)
        except _InvalidPathError:
            _log_ignored('read_invalid_path')
            return ReadResult(error='invalid_path')
        snapshot, error = await self._load()
        if error is not None or snapshot is None:
            return ReadResult(error=error or 'memory_unavailable')
        if limit <= 0:
            return ReadResult(no_lines_requested=True)
        text = snapshot.files.get(rel)
        if text is None:
            return ReadResult(error=FILE_NOT_FOUND)
        return _paginate(text, offset, limit)

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Найти дословную подстроку в файлах активной ревизии."""
        parts: list[str] | None = None
        if path is not None:
            try:
                parts = _segments(path)
            except _InvalidPathError:
                _log_ignored('grep_invalid_path')
                return GrepResult(error='invalid_path')
        snapshot, error = await self._load()
        if error is not None or snapshot is None:
            return GrepResult(error=error or 'memory_unavailable')
        return _grep_files(
            snapshot.files,
            pattern,
            path_parts=parts,
            glob=glob,
            max_count=max_count,
            ignore_case=ignore_case,
        )

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Найти файлы активной ревизии по glob-шаблону."""
        parts: list[str] = []
        if path is not None:
            try:
                parts = _segments(path)
            except _InvalidPathError:
                _log_ignored('glob_invalid_path')
                return GlobResult(error='invalid_path')
        snapshot, error = await self._load()
        if error is not None or snapshot is None:
            return GlobResult(error=error or 'memory_unavailable')
        try:
            matcher = compile_grep_include_glob(pattern)
        except InvalidGlobPatternError:
            _log_ignored('glob_invalid_pattern')
            return GlobResult(error='invalid_glob')
        base = '/'.join(parts)
        prefix = f'{base}/' if base else ''
        if base and not any(rel.startswith(prefix) for rel in snapshot.files):
            return GlobResult(error='file_not_found')
        matches: list[FileInfo] = []
        for rel, text in sorted(snapshot.files.items()):
            if not rel.startswith(prefix):
                continue
            relative = rel[len(prefix) :]
            if matcher(relative):
                matches.append(
                    {
                        'path': f'/{rel}',
                        'is_dir': False,
                        'size': len(text.encode('utf-8')),
                    }
                )
        truncated = len(matches) > _MAX_GREP_MATCHES
        return GlobResult(matches=matches[:_MAX_GREP_MATCHES], truncated=truncated)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Отдать байты файлов памяти с ошибкой на каждый недоступный путь."""
        snapshot, error = await self._load()
        responses: list[FileDownloadResponse] = []
        for path in paths:
            if error is not None or snapshot is None:
                responses.append(FileDownloadResponse(path=path, content=None, error=error or 'memory_unavailable'))
                continue
            try:
                rel = _file_rel(path)
            except _InvalidPathError:
                _log_ignored('download_invalid_path')
                responses.append(FileDownloadResponse(path=path, content=None, error='invalid_path'))
                continue
            text = snapshot.files.get(rel)
            if text is None:
                responses.append(FileDownloadResponse(path=path, content=None, error=FILE_NOT_FOUND))
                continue
            responses.append(FileDownloadResponse(path=path, content=text.encode('utf-8'), error=None))
        return responses

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Отказ: маршрут памяти только для чтения."""
        del file_path, content
        return WriteResult(error=_READ_ONLY_ERROR)

    async def aedit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Отказ: маршрут памяти только для чтения."""
        del file_path, old_string, new_string, replace_all
        return EditResult(error=_READ_ONLY_ERROR)

    async def adelete(self, file_path: str) -> DeleteResult:
        """Отказ: маршрут памяти только для чтения."""
        del file_path
        return DeleteResult(error=_READ_ONLY_ERROR)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Отказ для каждого файла: маршрут памяти только для чтения."""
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
                    'backend файловой памяти: синхронный вызов завершился ошибкой',
                    extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                return fallback
        _log.debug(
            'backend файловой памяти: синхронный метод вызван внутри event loop',
            extra={'user_id': self._user_id},
        )
        return fallback

    def ls(self, path: str) -> LsResult:
        """Синхронная обёртка `als` (внутри event loop возвращает ошибку)."""
        result = self._run_sync(lambda: self.als(path), LsResult(error='async_only'))
        return result if isinstance(result, LsResult) else LsResult(error='async_only')

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Синхронная обёртка `aread`."""
        result = self._run_sync(
            lambda: self.aread(file_path, offset, limit),
            ReadResult(error='async_only'),
        )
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
        result = self._run_sync(
            lambda: self.aglob(pattern, path),
            GlobResult(error='async_only'),
        )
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
