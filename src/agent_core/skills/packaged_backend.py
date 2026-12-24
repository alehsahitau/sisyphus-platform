"""Read-only backend над ресурсами пакета: библиотека скиллов как `/skills/`.

Контракт:
    - Источник — каталог `library/` пакета `src.agent_core.skills`; маршрутизатор
      `CompositeBackend` перед вызовом отрезает префикс `/skills/`, поэтому пути
      этого backend'а живут в пространстве `/assistant/...`.
    - Backend неизменяем и не имеет состояния: один инстанс на процесс можно
      монтировать всем продуктовым спекам.
    - Чтение (`ls`/`read`/`grep`/`glob`/`download_files`) работает по статическому
      дереву; `write`/`edit`/`delete`/`upload_files` возвращают ошибку — скиллы
      поставляются с релизом, агент их не меняет.
    - Ошибки путей возвращаются в полях `error` результатов, а не исключениями:
      контракт `SkillsMiddleware` и `FilesystemMiddleware`.
    - Файлы скиллов никогда не попадают в `StateBackend` и checkpoint.
"""

from __future__ import annotations

import asyncio
import fnmatch
from importlib.resources import files
from typing import TYPE_CHECKING

from deepagents.backends import StateBackend
from deepagents.backends.composite import CompositeBackend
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

from src.agent_core.skills.catalog import LIBRARY_ROOT
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping
    from importlib.resources.abc import Traversable

_log = get_logger(__name__)

_READ_ONLY_ERROR = "Error: '/skills/' is read-only packaged content."
_MAX_GREP_MATCHES = 200


class PackagedSkillsBackend(BackendProtocol):
    """Статическое дерево `library/`, обслуживаемое в пространстве `/skills/`."""

    def __init__(self, root: Traversable | None = None, *, read_only_error: str | None = None) -> None:
        """Инициализировать backend поверх каталога библиотеки скиллов.

        Args:
            root: Корень дерева; по умолчанию `library/` пакета. Тесты
                подставляют собственный `Traversable`.
            read_only_error: Текст отказа записи для конкретного маршрута
                (например, `/product-memory/`); по умолчанию — про `/skills/`.
        """
        self._root = root if root is not None else files(__package__).joinpath(LIBRARY_ROOT)
        self._read_only_error = read_only_error or _READ_ONLY_ERROR

    def _segments(self, path: str) -> list[str] | None:
        """Разобрать абсолютный POSIX-путь в сегменты; `None` — недопустимый путь."""
        segments = [part for part in path.split('/') if part]
        if '..' in segments or any('\\' in part for part in segments):
            return None
        return segments

    def _resolve(self, path: str) -> Traversable | None:
        """Найти узел дерева по пути; `None` — пути нет в библиотеке."""
        segments = self._segments(path)
        if segments is None:
            return None
        node: Traversable = self._root
        for segment in segments:
            if not segment:
                continue
            node = node.joinpath(segment)
        return node

    def _read_bytes(self, path: str) -> bytes | None:
        """Прочитать файл как bytes; `None` — не найден или это каталог."""
        node = self._resolve(path)
        if node is None or not node.is_file():
            return None
        return node.read_bytes()

    def ls(self, path: str) -> LsResult:
        """Показать содержимое каталога библиотеки (без рекурсии).

        Пути записей даются в пространстве запрошенного пути: маршрутизатор
        `CompositeBackend` добавляет к ним только префикс роута.
        """
        node = self._resolve(path)
        if node is None or not node.is_dir():
            return LsResult(error='file_not_found')
        base = path.rstrip('/')
        entries: list[FileInfo] = []
        for item in node.iterdir():
            name = item.name
            if item.is_dir():
                entries.append({'path': f'{base}/{name}/', 'is_dir': True, 'size': 0})
            else:
                content = item.read_bytes() if item.is_file() else b''
                entries.append({'path': f'{base}/{name}', 'is_dir': False, 'size': len(content)})
        entries.sort(key=lambda entry: entry['path'])
        return LsResult(entries=entries)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Прочитать текст файла постранично (`offset`/`limit` — строки)."""
        if limit <= 0:
            return ReadResult(no_lines_requested=True)
        raw = self._read_bytes(file_path)
        if raw is None:
            return ReadResult(error='file_not_found')
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            _log.warning(
                'файл скилла не декодируется как UTF-8',
                extra={'path': file_path, 'error_type': 'UnicodeDecodeError'},
            )
            return ReadResult(error='not_utf8')
        lines = text.split('\n')
        if lines and lines[-1] == '':
            lines = lines[:-1]
        total = len(lines)
        start = max(offset, 0)
        selected = lines[start : start + limit]
        if not selected and total:
            return ReadResult(error='offset_out_of_range')
        end = start + len(selected)
        return ReadResult(
            file_data=FileData(content='\n'.join(selected) + ('\n' if selected else ''), encoding='utf-8'),
            total_lines=total,
            start_line=start + 1 if selected else None,
            end_line=end if selected else None,
            next_offset=end if end < total else None,
        )

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Поиск дословной подстроки в текстах библиотеки."""
        root = self._resolve(path or '/')
        if root is None or not root.is_dir():
            return GrepResult(error='file_not_found')
        needle = pattern.casefold() if ignore_case else pattern
        #: Ровно cap совпадений — полный результат: усечение доказывает только (cap+1)-е.
        cap = max_count or _MAX_GREP_MATCHES
        matches: list[GrepMatch] = []
        for file_path in self._iter_files(root, prefix=path or ''):
            if glob and not fnmatch.fnmatch(file_path.rsplit('/', 1)[-1], glob):
                continue
            raw = self._read_bytes(file_path)
            if raw is None:
                continue
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                _log.warning(
                    'файл скилла не декодируется как UTF-8, пропущен в поиске',
                    extra={'path': file_path, 'error_type': 'UnicodeDecodeError'},
                )
                continue
            for number, line in enumerate(text.split('\n'), start=1):
                if needle in (line.casefold() if ignore_case else line):
                    matches.append({'path': file_path, 'line': number, 'text': line})
                    if len(matches) > cap:
                        return GrepResult(matches=matches[:cap], truncated=True)
        return GrepResult(matches=matches)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Поиск файлов по glob-шаблону относительно корня библиотеки."""
        root = self._resolve(path or '/')
        if root is None or not root.is_dir():
            return GlobResult(error='file_not_found')
        matches: list[FileInfo] = [
            {'path': file_path, 'is_dir': False, 'size': 0}
            for file_path in self._iter_files(root, prefix=path or '')
            if fnmatch.fnmatch(file_path.lstrip('/'), pattern.lstrip('/'))
        ]
        truncated = len(matches) > _MAX_GREP_MATCHES
        return GlobResult(matches=matches[:_MAX_GREP_MATCHES], truncated=truncated)

    def _iter_files(self, node: Traversable, *, prefix: str) -> list[str]:
        """Собрать пути всех файлов поддерева в пространстве запрошенного пути."""
        found: list[str] = []
        stack: list[tuple[Traversable, str]] = [(node, prefix.rstrip('/'))]
        while stack:
            current, base = stack.pop()
            for item in current.iterdir():
                item_path = f'{base}/{item.name}'
                if item.is_dir():
                    stack.append((item, item_path))
                else:
                    found.append(item_path)
        found.sort()
        return found

    def write(self, file_path: str, content: str) -> WriteResult:
        """Отказ: библиотека скиллов поставляется с релизом и неизменяема."""
        del file_path, content
        return WriteResult(error=self._read_only_error)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Отказ: библиотека скиллов поставляется с релизом и неизменяема."""
        del file_path, old_string, new_string, replace_all
        return EditResult(error=self._read_only_error)

    def delete(self, file_path: str) -> DeleteResult:
        """Отказ: библиотека скиллов поставляется с релизом и неизменяема."""
        del file_path
        return DeleteResult(error=self._read_only_error)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Отказ для всех файлов: библиотека скиллов неизменяема."""
        return [FileUploadResponse(path=path, error=self._read_only_error) for path, _content in files]

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Скачать файлы библиотеки как bytes (контракт `SkillsMiddleware`)."""
        return [
            FileDownloadResponse(
                path=path,
                content=content if (content := self._read_bytes(path)) is not None else None,
                error=None if content is not None else FILE_NOT_FOUND,
            )
            for path in paths
        ]

    async def als(self, path: str) -> LsResult:
        """Async-версия `ls` (не блокирует event loop)."""
        return await asyncio.to_thread(self.ls, path)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Async-версия `read`."""
        return await asyncio.to_thread(self.read, file_path, offset, limit)

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Async-версия `grep`."""
        return await asyncio.to_thread(self.grep, pattern, path, glob, max_count=max_count, ignore_case=ignore_case)

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Async-версия `glob`."""
        return await asyncio.to_thread(self.glob, pattern, path)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Async-версия `write` (только отказ)."""
        return self.write(file_path, content)

    async def aedit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Async-версия `edit` (только отказ)."""
        return self.edit(file_path, old_string, new_string, replace_all)

    async def adelete(self, file_path: str) -> DeleteResult:
        """Async-версия `delete` (только отказ)."""
        return self.delete(file_path)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Async-версия `upload_files` (только отказ)."""
        return self.upload_files(files)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Async-версия `download_files`."""
        return await asyncio.to_thread(self.download_files, paths)


def build_agent_backend(
    *,
    workspace_backend: BackendProtocol | None = None,
    artifacts_root: str = '/',
    extra_routes: Mapping[str, BackendProtocol] | None = None,
) -> CompositeBackend:
    """Собрать backend продуктовых агентов: workspace + read-only `/skills/`.

    Без `workspace_backend` рабочие файлы живут в `StateBackend` (VFS треда).
    Если передан материализованный sandbox-backend, он становится default, а
    `/skills/` всё равно остаётся отдельным неизменяемым маршрутом: сбой
    sandbox не лишает агента библиотеки скиллов. При недоступном sandbox
    composition root передаёт `None`, сохраняя graceful degradation до VFS.
    `artifacts_root` переносит offload/summarization во writable volume
    (`/workspace/.sisyphus`), иначе read-only root контейнера отверг бы запись.

    `extra_routes` добавляет read-only маршруты (`/product-memory/`, `/memory/`,
    `/input/`); `CompositeBackend` выбирает самый длинный префикс.
    """
    default_backend: BackendProtocol = workspace_backend if workspace_backend is not None else StateBackend()
    routes: dict[str, BackendProtocol] = {'/skills/': PackagedSkillsBackend()}
    if extra_routes:
        routes.update(extra_routes)
    return CompositeBackend(
        default=default_backend,
        routes=routes,
        artifacts_root=artifacts_root,
    )


__all__ = ['PackagedSkillsBackend', 'build_agent_backend']
