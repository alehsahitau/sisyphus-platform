"""Workspace-backend, маршрутизирующий разговор в sandbox или VFS-fallback."""

from __future__ import annotations

import shlex
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from deepagents.backends import StateBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    SandboxBackendProtocol,
    WriteResult,
)
from deepagents.backends.sandbox import BaseSandbox

from src.domain.subagent_task import SubagentWorkspaceAccess
from src.infrastructure.logging import get_logger
from src.infrastructure.sandbox.context import current_workspace
from src.infrastructure.sandbox.contracts import (
    SandboxOwnershipError,
    SandboxPolicyError,
    SandboxUnavailableError,
    WorkspaceKey,
)
from src.infrastructure.sandbox.task_scope import TaskScope, TaskScopeError, current_task_scope
from src.infrastructure.sandbox.workspace_guard import (
    READ_CHANGING_CAVEAT,
    WORKSPACE_BUSY_CODE,
    WORKSPACE_BUSY_ERROR,
    current_workspace_write_guard,
)

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol, FileData

    from src.infrastructure.sandbox.contracts import WorkspaceProvider
    from src.infrastructure.sandbox.workspace_guard import WorkspaceWriteGuardPort

_log = get_logger(__name__)

__all__ = ['SandboxWorkspaceBackend']

_VFS_EXECUTE_DISABLED = (
    'Sandbox временно недоступен: этот разговор работает в VFS-режиме, '
    'shell-команды отключены, а файлы сохраняются в состоянии диалога.'
)
_SCOPE_READ_DENIED = 'Error: чтение вне разрешённой области задачи.'
_SCOPE_WRITE_DENIED = 'Error: запись вне разрешённой области задачи.'
_SCOPE_EXECUTE_DENIED = 'Команда отклонена: рабочий каталог или shell вне разрешённой области задачи.'


@dataclass(frozen=True, slots=True)
class _RoutedSession:
    """Кэшированный backend разговора с привязкой к хешу владельца."""

    backend: BackendProtocol
    user_hash: str


class SandboxWorkspaceBackend(BaseSandbox):
    """Единый backend для кэшированного графа: sandbox per-conversation с VFS fallback.

    При сбое доступности провайдера (`SandboxUnavailableError`) и включённом
    `fallback_enabled` разговор деградирует в `StateBackend` (файлы и `/skills/`
    продолжают работать), а `execute` возвращает честную ошибку вместо запуска на
    хосте. Нарушения владения (`SandboxOwnershipError`) и политики изоляции
    (`SandboxPolicyError`) никогда не подавляются VFS fallback-ом.
    """

    def __init__(
        self,
        provider: WorkspaceProvider,
        *,
        fallback_enabled: bool = True,
        fallback_backend: BackendProtocol | None = None,
        write_guard: WorkspaceWriteGuardPort | None = None,
    ) -> None:
        """Создать routing-backend поверх провайдера."""
        self._provider = provider
        self._fallback_enabled = fallback_enabled
        self._fallback: BackendProtocol = fallback_backend or StateBackend()
        self._write_guard = write_guard
        self._sessions: dict[str, _RoutedSession] = {}
        self._degraded: set[str] = set()
        self._lock = threading.Lock()

    @property
    def id(self) -> str:
        """Идентификатор активной песочницы (или `unbound` без контекста)."""
        context = current_workspace()
        if context is not None:
            with self._lock:
                cached = self._sessions.get(context.conversation_id)
            if cached is not None:
                return str(getattr(cached.backend, 'id', 'sandbox'))
        return f'{self._provider.name}:unbound'

    def _fallback_allowed(self, scope: TaskScope | None) -> bool:
        """Разрешён ли VFS fallback с учётом scope фоновой задачи."""
        if not self._fallback_enabled:
            return False
        return scope is None or scope.allow_vfs_fallback

    def evict(self, conversation_id: str) -> None:
        """Инвалидировать кэш сессии конкретного разговора."""
        with self._lock:
            self._sessions.pop(conversation_id, None)
            self._degraded.discard(conversation_id)

    def evict_user(self, user_id: str) -> int:
        """Инвалидировать все кэшированные сессии владельца по хешу."""
        user_hash = WorkspaceKey('', user_id).user_hash
        if not user_hash:
            return 0
        with self._lock:
            targets = [conv for conv, sess in self._sessions.items() if sess.user_hash == user_hash]
            for conv in targets:
                self._sessions.pop(conv, None)
            return len(targets)

    def _lookup_cached_session(self, conversation: str, key: WorkspaceKey) -> tuple[BackendProtocol | None, bool]:
        """Вернуть активный кэшированный backend (если есть) и флаг деградации."""
        with self._lock:
            cached = self._sessions.get(conversation)
            is_degraded = conversation in self._degraded
        if cached is None:
            return None, is_degraded
        if cached.user_hash != key.user_hash:
            raise SandboxOwnershipError('sandbox workspace принадлежит другому владельцу')
        if not bool(getattr(cached.backend, 'is_expired', False)):
            return cached.backend, False
        with self._lock:
            self._sessions.pop(conversation, None)
        return None, is_degraded

    def _resolve(self) -> tuple[BackendProtocol, bool]:  # noqa: C901 - ветки scope/fallback/ownership
        """Выбрать backend текущего разговора; `(target, is_sandbox)`."""
        context = current_workspace()
        scope = current_task_scope()
        if context is None:
            if not self._fallback_allowed(scope):
                raise SandboxUnavailableError('workspace-контекст не задан для sandbox-backend')
            return self._fallback, False
        if scope is not None and scope.conversation_id and scope.conversation_id != context.conversation_id:
            _log.warning('sandbox: контекст workspace не совпадает с задачей')
            raise SandboxUnavailableError('workspace-контекст не совпадает с задачей')
        fallback_allowed = self._fallback_allowed(scope)
        conversation = context.conversation_id
        key = WorkspaceKey(conversation, context.user_id)
        cached_backend, is_degraded = self._lookup_cached_session(conversation, key)
        if cached_backend is not None:
            return cached_backend, True
        if is_degraded:
            if not fallback_allowed:
                raise SandboxUnavailableError('sandbox недоступен: VFS fallback запрещён для задачи')
            return self._fallback, False
        try:
            backend = self._provider.ensure(key)
        except SandboxOwnershipError, SandboxPolicyError:
            raise
        except Exception as exc:
            if not fallback_allowed:
                if isinstance(exc, SandboxUnavailableError):
                    raise
                raise SandboxUnavailableError(f'sandbox недоступен: {type(exc).__name__}') from exc
            with self._lock:
                self._degraded.add(conversation)
            _log.warning(
                'sandbox недоступен для разговора: включён VFS fallback',
                extra={
                    'provider': self._provider.name,
                    'conversation_hash': key.conversation_hash,
                    'error_type': type(exc).__name__,
                },
            )
            return self._fallback, False
        with self._lock:
            self._sessions[conversation] = _RoutedSession(backend=backend, user_hash=key.user_hash)
        return backend, True

    def _target(self) -> BackendProtocol:
        return self._resolve()[0]

    def _check_path(self, path: str, *, for_write: bool) -> tuple[str | None, str | None]:
        """Проверить путь по активному scope задачи; вернуть `(path, error)`."""
        scope = current_task_scope()
        if scope is None:
            return path, None
        try:
            normalized = scope.resolve(path, for_write=for_write, base_dir=scope.working_dir)
        except TaskScopeError as exc:
            _log.warning(
                'sandbox: путь вне области задачи',
                extra={'operation': 'write' if for_write else 'read', 'error_type': type(exc).__name__},
            )
            return None, _SCOPE_WRITE_DENIED if for_write else _SCOPE_READ_DENIED
        return normalized, None

    def _search_path(self, path: str | None) -> tuple[str | None, str | None]:
        scope = current_task_scope()
        if scope is None:
            return path, None
        return self._check_path(scope.workspace_dir if path is None else path, for_write=False)

    def _active_exclusive_writer(self) -> str | None:
        """Вернуть активного эксклюзивного писателя для родительского разговора."""
        if current_task_scope() is not None:
            return None
        context = current_workspace()
        if context is None:
            return None
        # ContextVar несёт запуск-специфичный pinned guard; конструктор — fallback вне запуска.
        guard = current_workspace_write_guard() or self._write_guard
        if guard is None:
            return None
        return guard.active_exclusive_writer(context.conversation_id)

    def _blocked_parent_write(self) -> str | None:
        """Вернуть `workspace_busy`, если родитель пишет при активном воркере."""
        writer = self._active_exclusive_writer()
        if writer is None:
            return None
        _log.warning(
            'sandbox: запись родителя заблокирована эксклюзивным воркером',
            extra={'code': WORKSPACE_BUSY_CODE},
        )
        return WORKSPACE_BUSY_ERROR

    def _with_read_caveat(self, result: ReadResult) -> ReadResult:
        """Добавить пометку об изменяемых файлах к текстовому чтению родителя."""
        if result.error or result.file_data is None or self._active_exclusive_writer() is None:
            return result
        if result.file_data.get('encoding', 'utf-8') != 'utf-8':
            return result
        updated = dict(result.file_data)
        content = str(updated.get('content') or '')
        separator = '\n\n' if content and not content.endswith('\n') else ('\n' if content else '')
        updated['content'] = f'{content}{separator}{READ_CHANGING_CAVEAT}'
        return ReadResult(
            error=result.error,
            file_data=cast('FileData', updated),
            total_lines=result.total_lines,
            start_line=result.start_line,
            end_line=result.end_line,
            next_offset=result.next_offset,
            no_lines_requested=result.no_lines_requested,
        )

    @staticmethod
    def _glob_allowed(pattern: str | None) -> bool:
        if current_task_scope() is None or pattern is None:
            return True
        text = str(pattern)
        return '\x00' not in text and '\\' not in text and '..' not in text.split('/')

    def _command_allowed(self, command: str) -> bool:
        """Для неисключительной задачи shell допустим только из рабочего каталога области."""
        scope = current_task_scope()
        if scope is None or scope.access is SubagentWorkspaceAccess.EXCLUSIVE:
            return True
        if '\n' in command or '\r' in command:
            return False
        quoted = shlex.quote(scope.working_dir)
        return command.startswith((f'cd {quoted} && ', f'mkdir -p {quoted} && cd {quoted} && '))

    # --- BackendProtocol: синхронные операции ---

    def ls(self, path: str) -> LsResult:
        """Список файлов через активный backend."""
        target_path, error = self._check_path(path, for_write=False)
        if error is not None:
            return LsResult(error=error)
        return self._target().ls(cast('str', target_path))

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Чтение файла через активный backend."""
        target_path, error = self._check_path(file_path, for_write=False)
        if error is not None:
            return ReadResult(error=error)
        return self._with_read_caveat(self._target().read(cast('str', target_path), offset, limit))

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Поиск через активный backend."""
        target_path, error = self._search_path(path)
        if error is not None or not self._glob_allowed(glob):
            return GrepResult(error=error or _SCOPE_READ_DENIED)
        return self._target().grep(
            pattern,
            target_path,
            glob,
            max_count=max_count,
            ignore_case=ignore_case,
        )

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Glob через активный backend."""
        target_path, error = self._search_path(path)
        if error is not None or not self._glob_allowed(pattern):
            return GlobResult(error=error or _SCOPE_READ_DENIED)
        return self._target().glob(pattern, target_path)

    def write(self, file_path: str, content: str) -> WriteResult:
        """Запись файла через активный backend."""
        target_path, error = self._check_path(file_path, for_write=True)
        if error is not None:
            return WriteResult(error=error)
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return WriteResult(error=blocked)
        return self._target().write(cast('str', target_path), content)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Правка файла через активный backend."""
        target_path, error = self._check_path(file_path, for_write=True)
        if error is not None:
            return EditResult(error=error)
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return EditResult(error=blocked)
        return self._target().edit(cast('str', target_path), old_string, new_string, replace_all)

    def delete(self, file_path: str) -> DeleteResult:
        """Удаление через активный backend."""
        target_path, error = self._check_path(file_path, for_write=True)
        if error is not None:
            return DeleteResult(error=error)
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return DeleteResult(error=blocked)
        return self._target().delete(cast('str', target_path))

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Загрузка файлов через активный backend."""
        scope = current_task_scope()
        if scope is None:
            if self._blocked_parent_write() is not None:
                return [FileUploadResponse(path=path, error=WORKSPACE_BUSY_CODE) for path, _ in files]
            return self._target().upload_files(files)
        responses: list[FileUploadResponse | None] = [None] * len(files)
        allowed: list[tuple[str, bytes]] = []
        positions: list[int] = []
        for index, (path, content) in enumerate(files):
            normalized, error = self._check_path(path, for_write=True)
            if error is not None:
                responses[index] = FileUploadResponse(path=path, error='permission_denied')
            else:
                allowed.append((cast('str', normalized), content))
                positions.append(index)
        if allowed:
            delegated = self._target().upload_files(allowed)
            for index, response in zip(positions, delegated, strict=False):
                responses[index] = FileUploadResponse(path=files[index][0], error=response.error)
        for index, response in enumerate(responses):
            if response is None:
                responses[index] = FileUploadResponse(path=files[index][0], error='permission_denied')
        return cast('list[FileUploadResponse]', responses)

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Скачивание файлов через активный backend."""
        scope = current_task_scope()
        if scope is None:
            return self._target().download_files(paths)
        responses: list[FileDownloadResponse | None] = [None] * len(paths)
        allowed: list[str] = []
        positions: list[int] = []
        for index, path in enumerate(paths):
            normalized, error = self._check_path(path, for_write=False)
            if error is not None:
                responses[index] = FileDownloadResponse(path=path, content=None, error='permission_denied')
            else:
                allowed.append(cast('str', normalized))
                positions.append(index)
        if allowed:
            delegated = self._target().download_files(allowed)
            for index, response in zip(positions, delegated, strict=False):
                responses[index] = FileDownloadResponse(
                    path=paths[index],
                    content=response.content,
                    error=response.error,
                )
        for index, response in enumerate(responses):
            if response is None:
                responses[index] = FileDownloadResponse(path=paths[index], content=None, error='permission_denied')
        return cast('list[FileDownloadResponse]', responses)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Shell только в sandbox; в VFS fallback — честная ошибка без хостового shell."""
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return ExecuteResponse(output=blocked, exit_code=1, truncated=False)
        target, is_sandbox = self._resolve()
        if not is_sandbox:
            return ExecuteResponse(output=_VFS_EXECUTE_DISABLED, exit_code=1, truncated=False)
        if not self._command_allowed(command):
            return ExecuteResponse(output=_SCOPE_EXECUTE_DENIED, exit_code=1, truncated=False)
        sandbox = cast('SandboxBackendProtocol', target)
        if timeout is not None:
            return sandbox.execute(command, timeout=timeout)
        return sandbox.execute(command)

    # --- Асинхронные операции ---

    async def als(self, path: str) -> LsResult:
        """Асинхронный список файлов."""
        target_path, error = self._check_path(path, for_write=False)
        if error is not None:
            return LsResult(error=error)
        return await self._target().als(cast('str', target_path))

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Асинхронное чтение."""
        target_path, error = self._check_path(file_path, for_write=False)
        if error is not None:
            return ReadResult(error=error)
        return self._with_read_caveat(await self._target().aread(cast('str', target_path), offset, limit))

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Асинхронный поиск."""
        target_path, error = self._search_path(path)
        if error is not None or not self._glob_allowed(glob):
            return GrepResult(error=error or _SCOPE_READ_DENIED)
        return await self._target().agrep(
            pattern,
            target_path,
            glob,
            max_count=max_count,
            ignore_case=ignore_case,
        )

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Асинхронный glob."""
        target_path, error = self._search_path(path)
        if error is not None or not self._glob_allowed(pattern):
            return GlobResult(error=error or _SCOPE_READ_DENIED)
        return await self._target().aglob(pattern, target_path)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Асинхронная запись."""
        target_path, error = self._check_path(file_path, for_write=True)
        if error is not None:
            return WriteResult(error=error)
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return WriteResult(error=blocked)
        return await self._target().awrite(cast('str', target_path), content)

    async def aedit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """Асинхронная правка."""
        target_path, error = self._check_path(file_path, for_write=True)
        if error is not None:
            return EditResult(error=error)
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return EditResult(error=blocked)
        return await self._target().aedit(cast('str', target_path), old_string, new_string, replace_all)

    async def adelete(self, file_path: str) -> DeleteResult:
        """Асинхронное удаление."""
        target_path, error = self._check_path(file_path, for_write=True)
        if error is not None:
            return DeleteResult(error=error)
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return DeleteResult(error=blocked)
        return await self._target().adelete(cast('str', target_path))

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Асинхронная загрузка."""
        scope = current_task_scope()
        if scope is None:
            if self._blocked_parent_write() is not None:
                return [FileUploadResponse(path=path, error=WORKSPACE_BUSY_CODE) for path, _ in files]
            return await self._target().aupload_files(files)
        responses: list[FileUploadResponse | None] = [None] * len(files)
        allowed: list[tuple[str, bytes]] = []
        positions: list[int] = []
        for index, (path, content) in enumerate(files):
            normalized, error = self._check_path(path, for_write=True)
            if error is not None:
                responses[index] = FileUploadResponse(path=path, error='permission_denied')
            else:
                allowed.append((cast('str', normalized), content))
                positions.append(index)
        if allowed:
            delegated = await self._target().aupload_files(allowed)
            for index, response in zip(positions, delegated, strict=False):
                responses[index] = FileUploadResponse(path=files[index][0], error=response.error)
        for index, response in enumerate(responses):
            if response is None:
                responses[index] = FileUploadResponse(path=files[index][0], error='permission_denied')
        return cast('list[FileUploadResponse]', responses)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Асинхронное скачивание."""
        scope = current_task_scope()
        if scope is None:
            return await self._target().adownload_files(paths)
        responses: list[FileDownloadResponse | None] = [None] * len(paths)
        allowed: list[str] = []
        positions: list[int] = []
        for index, path in enumerate(paths):
            normalized, error = self._check_path(path, for_write=False)
            if error is not None:
                responses[index] = FileDownloadResponse(path=path, content=None, error='permission_denied')
            else:
                allowed.append(cast('str', normalized))
                positions.append(index)
        if allowed:
            delegated = await self._target().adownload_files(allowed)
            for index, response in zip(positions, delegated, strict=False):
                responses[index] = FileDownloadResponse(
                    path=paths[index],
                    content=response.content,
                    error=response.error,
                )
        for index, response in enumerate(responses):
            if response is None:
                responses[index] = FileDownloadResponse(path=paths[index], content=None, error='permission_denied')
        return cast('list[FileDownloadResponse]', responses)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:  # noqa: ASYNC109
        """Асинхронный execute с тем же fallback-контрактом."""
        blocked = self._blocked_parent_write()
        if blocked is not None:
            return ExecuteResponse(output=blocked, exit_code=1, truncated=False)
        target, is_sandbox = self._resolve()
        if not is_sandbox:
            return ExecuteResponse(output=_VFS_EXECUTE_DISABLED, exit_code=1, truncated=False)
        if not self._command_allowed(command):
            return ExecuteResponse(output=_SCOPE_EXECUTE_DENIED, exit_code=1, truncated=False)
        sandbox = cast('SandboxBackendProtocol', target)
        if timeout is None:
            return await sandbox.aexecute(command)
        return await sandbox.aexecute(command, timeout=timeout)

    # --- BaseSandbox: явно отключаем capture-offload на обёртке ---

    enable_capture_offload = False

    def __getattr__(self, name: str) -> Any:
        """Неизвестные атрибуты не проксируем: опечатка должна падать явно."""
        raise AttributeError(name)
