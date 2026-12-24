"""Read-only backend `/skills/user/` поверх пользовательских скиллов S3.

Маршрут `/skills/user/` монтируется только в per-user `CompositeBackend`
главного агента и его саб-агентов; backend привязан к проверенному `user_id`
и читает скиллы через `UserSkillsService`, поэтому чужие ключи недоступны.
Пути backend'а локальны относительно маршрута: `/` — каталог скиллов,
`/<slug>/SKILL.md` — файл скилла.

Контракт:
    - запись (`write`/`edit`/`delete`/`upload_files`) всегда возвращает ошибку;
    - ошибки хранилища и отсутствие скилла приходят в `error` результата, а не
      исключением;
    - путь проверяется до обращения к сервису: `..`, `.`, обратные слэши, NUL,
      относительные и слишком длинные пути отклоняются;
    - отдаётся только `SKILL.md`, собранный сервером: frontmatter содержит
      только `name` и `description`, без `include_tools` и `metadata`.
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

from src.application.errors import InvalidCommandError, NotFoundError, SourceUnavailableError
from src.application.user_skills.render import is_valid_user_skill_slug, render_skill_markdown
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.application.user_skills.dto import UserSkillView
    from src.application.user_skills.service import UserSkillsService

__all__ = ['UserSkillsBackend']

_log = get_logger(__name__)

_READ_ONLY_ERROR = "Error: '/skills/user/' is read-only: manage skills in settings."
_UNAVAILABLE = 'user_skills_unavailable'
_DISABLED = 'user_skills_disabled'
_MAX_PATH_CHARS = 1024
_MAX_MATCHES = 500
_SKILL_FILE_NAME = 'SKILL.md'
_SKILL_PATH_PARTS = 2


def _log_ignored(reason: str) -> None:
    """Записать DEBUG-след ожидаемого отказа разбора без содержимого скиллов."""
    _log.debug('backend пользовательских скиллов: операция отклонена', extra={'reason': reason})


class _InvalidPathError(ValueError):
    """Путь не является безопасным абсолютным путём внутри `/skills/user/`."""


def _segments(path: str) -> list[str]:
    """Разобрать виртуальный путь маршрута в безопасные сегменты."""
    if not isinstance(path, str) or not path.startswith('/'):
        raise _InvalidPathError
    if len(path) > _MAX_PATH_CHARS or '\\' in path or '\x00' in path:
        raise _InvalidPathError
    trimmed = path[1:].removesuffix('/')
    if not trimmed:
        return []
    parts = trimmed.split('/')
    if any(not part or part in {'.', '..'} for part in parts):
        raise _InvalidPathError
    return parts


def _parse_target(path: str) -> tuple[str, str] | None:
    """Вернуть `(slug, SKILL.md)` либо `None`, если путь не указывает на файл скилла."""
    parts = _segments(path)
    if not parts:
        raise _InvalidPathError
    if len(parts) != _SKILL_PATH_PARTS:
        return None
    slug, filename = parts
    if filename != _SKILL_FILE_NAME or not is_valid_user_skill_slug(slug):
        return None
    return slug, filename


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


def _scope_views(
    views: list[UserSkillView],
    parts: list[str] | None,
) -> tuple[list[tuple[UserSkillView, str]] | None, str | None]:
    """Выбрать скиллы в области поиска и пути относительно корня поиска."""
    if not parts:
        pairs = [
            (view, f'{view.skill_id}/{_SKILL_FILE_NAME}') for view in sorted(views, key=lambda item: item.skill_id)
        ]
        return pairs, None
    if len(parts) > _SKILL_PATH_PARTS or (len(parts) == _SKILL_PATH_PARTS and parts[1] != _SKILL_FILE_NAME):
        return None, FILE_NOT_FOUND
    slug = parts[0]
    if not is_valid_user_skill_slug(slug):
        return None, FILE_NOT_FOUND
    for view in views:
        if view.skill_id == slug:
            return [(view, _SKILL_FILE_NAME)], None
    return None, FILE_NOT_FOUND


class UserSkillsBackend(BackendProtocol):
    """Read-only пользовательские скиллы, смонтированные как `/skills/user/`."""

    def __init__(self, *, service: UserSkillsService, user_id: str) -> None:
        """Привязать backend к сервису скиллов и проверенному владельцу."""
        if not user_id or not user_id.strip():
            raise ValueError('user_id обязателен для backend пользовательских скиллов')
        self._service = service
        self._user_id = user_id

    async def _list_views(self) -> tuple[list[UserSkillView] | None, str | None]:
        """Вернуть валидные скиллы владельца либо код структурированной ошибки."""
        if not self._service.user_skills_active:
            return None, _DISABLED
        try:
            views = await self._service.list_skills(self._user_id)
        except SourceUnavailableError as exc:
            _log.error(
                'backend пользовательских скиллов: список недоступен',
                extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
            )
            return None, _UNAVAILABLE
        except Exception as exc:  # noqa: BLE001 - backend не роняет ход исключением
            _log.error(
                'backend пользовательских скиллов: сбой списка',
                extra={'user_id': self._user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return None, _UNAVAILABLE
        return views, None

    async def _get_view(self, slug: str) -> tuple[UserSkillView | None, str | None]:  # noqa: PLR0911 - коды отказов
        """Вернуть один скилл владельца либо код структурированной ошибки."""
        if not self._service.user_skills_active:
            return None, _DISABLED
        if not is_valid_user_skill_slug(slug):
            return None, FILE_NOT_FOUND
        try:
            return await self._service.get_skill(self._user_id, slug), None
        except NotFoundError:
            _log_ignored('skill_not_found')
            return None, FILE_NOT_FOUND
        except InvalidCommandError as exc:
            if not self._service.user_skills_active:
                return None, _DISABLED
            _log.warning(
                'backend пользовательских скиллов: скилл отклонён сервисом',
                extra={'user_id': self._user_id, 'skill_id': slug, 'error_type': type(exc).__name__},
            )
            return None, FILE_NOT_FOUND
        except SourceUnavailableError as exc:
            _log.error(
                'backend пользовательских скиллов: скилл недоступен',
                extra={'user_id': self._user_id, 'skill_id': slug, 'error_type': type(exc).__name__},
            )
            return None, _UNAVAILABLE
        except Exception as exc:  # noqa: BLE001 - backend не роняет ход исключением
            _log.error(
                'backend пользовательских скиллов: сбой чтения скилла',
                extra={'user_id': self._user_id, 'skill_id': slug, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return None, _UNAVAILABLE

    def _render(self, view: UserSkillView) -> str | None:
        """Собрать канонический `SKILL.md` из валидированного представления."""
        try:
            return render_skill_markdown(view.fields, view.skill_id)
        except InvalidCommandError as exc:
            _log.warning(
                'backend пользовательских скиллов: скилл не рендерится',
                extra={'user_id': self._user_id, 'skill_id': view.skill_id, 'error_type': type(exc).__name__},
            )
            return None

    async def als(self, path: str) -> LsResult:  # noqa: PLR0911 - коды отказов маршрута
        """Показать каталоги скиллов либо содержимое каталога одного скилла."""
        try:
            parts = _segments(path)
        except _InvalidPathError:
            _log_ignored('ls_invalid_path')
            return LsResult(error='invalid_path')
        if not parts:
            views, error = await self._list_views()
            if error is not None or views is None:
                return LsResult(error=error or _UNAVAILABLE)
            entries: list[FileInfo] = [
                {'path': f'/{view.skill_id}/', 'is_dir': True, 'size': 0}
                for view in sorted(views, key=lambda item: item.skill_id)
            ]
            return LsResult(entries=entries)
        if len(parts) != 1:
            return LsResult(error=FILE_NOT_FOUND)
        view, error = await self._get_view(parts[0])
        if error is not None or view is None:
            return LsResult(error=error or FILE_NOT_FOUND)
        text = self._render(view)
        if text is None:
            return LsResult(error=FILE_NOT_FOUND)
        entry: FileInfo = {
            'path': f'/{view.skill_id}/{_SKILL_FILE_NAME}',
            'is_dir': False,
            'size': len(text.encode('utf-8')),
        }
        return LsResult(entries=[entry])

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Прочитать `SKILL.md` пользовательского скилла постранично."""
        try:
            target = _parse_target(file_path)
        except _InvalidPathError:
            _log_ignored('read_invalid_path')
            return ReadResult(error='invalid_path')
        if target is None:
            return ReadResult(error=FILE_NOT_FOUND)
        if limit <= 0:
            return ReadResult(no_lines_requested=True)
        view, error = await self._get_view(target[0])
        if error is not None or view is None:
            return ReadResult(error=error or FILE_NOT_FOUND)
        text = self._render(view)
        if text is None:
            return ReadResult(error=FILE_NOT_FOUND)
        return _paginate(text, offset, limit)

    async def agrep(  # noqa: C901 - линейный разбор области и фильтра glob
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Найти дословную подстроку в `SKILL.md` доступных скиллов."""
        parts: list[str] | None = None
        if path is not None:
            try:
                parts = _segments(path)
            except _InvalidPathError:
                _log_ignored('grep_invalid_path')
                return GrepResult(error='invalid_path')
        try:
            matcher = compile_grep_include_glob(glob) if glob else None
        except InvalidGlobPatternError:
            _log_ignored('grep_invalid_pattern')
            return GrepResult(error='invalid_glob')
        views, error = await self._list_views()
        if error is not None or views is None:
            return GrepResult(error=error or _UNAVAILABLE)
        pairs, scope_error = _scope_views(views, parts)
        if scope_error is not None or pairs is None:
            return GrepResult(error=scope_error or FILE_NOT_FOUND)
        cap = max_count if max_count is not None and max_count > 0 else _MAX_MATCHES
        needle = pattern.casefold() if ignore_case else pattern
        matches: list[GrepMatch] = []
        for view, candidate in pairs:
            if matcher is not None and not matcher(candidate):
                continue
            text = self._render(view)
            if text is None:
                continue
            for number, line in enumerate(text.split('\n'), start=1):
                haystack = line.casefold() if ignore_case else line
                if needle in haystack:
                    matches.append({'path': f'/{view.skill_id}/{_SKILL_FILE_NAME}', 'line': number, 'text': line})
                    if len(matches) > cap:
                        return GrepResult(matches=matches[:cap], truncated=True)
        return GrepResult(matches=matches)

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Найти `SKILL.md` пользовательских скиллов по glob-шаблону."""
        parts: list[str] = []
        if path is not None:
            try:
                parts = _segments(path)
            except _InvalidPathError:
                _log_ignored('glob_invalid_path')
                return GlobResult(error='invalid_path')
        try:
            matcher = compile_grep_include_glob(pattern)
        except InvalidGlobPatternError:
            _log_ignored('glob_invalid_pattern')
            return GlobResult(error='invalid_glob')
        views, error = await self._list_views()
        if error is not None or views is None:
            return GlobResult(error=error or _UNAVAILABLE)
        pairs, scope_error = _scope_views(views, parts)
        if scope_error is not None or pairs is None:
            return GlobResult(error=scope_error or FILE_NOT_FOUND)
        matches: list[FileInfo] = []
        for view, candidate in pairs:
            if not matcher(candidate):
                continue
            text = self._render(view)
            if text is None:
                continue
            matches.append(
                {
                    'path': f'/{view.skill_id}/{_SKILL_FILE_NAME}',
                    'is_dir': False,
                    'size': len(text.encode('utf-8')),
                }
            )
        truncated = len(matches) > _MAX_MATCHES
        return GlobResult(matches=matches[:_MAX_MATCHES], truncated=truncated)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Отдать байты `SKILL.md` с ошибкой на каждый недоступный путь."""
        responses: list[FileDownloadResponse] = []
        for path in paths:
            try:
                target = _parse_target(path)
            except _InvalidPathError:
                _log_ignored('download_invalid_path')
                responses.append(FileDownloadResponse(path=path, content=None, error='invalid_path'))
                continue
            if target is None:
                responses.append(FileDownloadResponse(path=path, content=None, error=FILE_NOT_FOUND))
                continue
            view, error = await self._get_view(target[0])
            if error is not None or view is None:
                responses.append(FileDownloadResponse(path=path, content=None, error=error or FILE_NOT_FOUND))
                continue
            text = self._render(view)
            if text is None:
                responses.append(FileDownloadResponse(path=path, content=None, error=FILE_NOT_FOUND))
                continue
            responses.append(FileDownloadResponse(path=path, content=text.encode('utf-8'), error=None))
        return responses

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Отказ: пользовательские скиллы меняются только через настройки."""
        del file_path, content
        return WriteResult(error=_READ_ONLY_ERROR)

    async def aedit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Отказ: пользовательские скиллы меняются только через настройки."""
        del file_path, old_string, new_string, replace_all
        return EditResult(error=_READ_ONLY_ERROR)

    async def adelete(self, file_path: str) -> DeleteResult:
        """Отказ: пользовательские скиллы меняются только через настройки."""
        del file_path
        return DeleteResult(error=_READ_ONLY_ERROR)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Отказ для каждого файла: пользовательские скиллы только для чтения."""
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
                    'backend пользовательских скиллов: синхронный вызов завершился ошибкой',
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
