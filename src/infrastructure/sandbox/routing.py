"""Workspace-backend, маршрутизирующий разговор в sandbox или VFS-fallback."""

from __future__ import annotations

import threading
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

from src.infrastructure.logging import get_logger
from src.infrastructure.sandbox.context import current_workspace
from src.infrastructure.sandbox.contracts import SandboxUnavailableError, WorkspaceKey

if TYPE_CHECKING:
    from deepagents.backends.protocol import BackendProtocol

    from src.infrastructure.sandbox.contracts import WorkspaceProvider

_log = get_logger(__name__)

__all__ = ['SandboxWorkspaceBackend']

_VFS_EXECUTE_DISABLED = (
    'Sandbox временно недоступен: этот разговор работает в VFS-режиме, '
    'shell-команды отключены, а файлы сохраняются в состоянии диалога.'
)


class SandboxWorkspaceBackend(BaseSandbox):
    """Единый backend для кэшированного графа: sandbox per-conversation с VFS fallback.

    Если провайдер не смог поднять/найти песочницу, разговор деградирует в
    `StateBackend` (файлы и `/skills/` продолжают работать), а `execute`
    возвращает честную ошибку вместо запуска на хосте. Ошибки после успешного
    создания сессии не подменяются VFS молча — иначе файлы «исчезли» бы из
    материализованного workspace.
    """

    def __init__(
        self,
        provider: WorkspaceProvider,
        *,
        fallback_enabled: bool = True,
        fallback_backend: BackendProtocol | None = None,
    ) -> None:
        """Создать routing-backend поверх провайдера."""
        self._provider = provider
        self._fallback_enabled = fallback_enabled
        self._fallback: BackendProtocol = fallback_backend or StateBackend()
        self._sessions: dict[str, BackendProtocol] = {}
        self._degraded: set[str] = set()
        self._lock = threading.Lock()

    @property
    def id(self) -> str:
        """Идентификатор активной песочницы (или `vfs` в fallback)."""
        context = current_workspace()
        if context is not None:
            cached = self._sessions.get(context.conversation_id)
            if cached is not None:
                return str(getattr(cached, 'id', 'sandbox'))
        return f'{self._provider.name}:unbound'

    def _resolve(self) -> tuple[BackendProtocol, bool]:
        """Выбрать backend текущего разговора; `(target, is_sandbox)`."""
        context = current_workspace()
        if context is None:
            if not self._fallback_enabled:
                raise SandboxUnavailableError('workspace-контекст не задан для sandbox-backend')
            return self._fallback, False
        conversation = context.conversation_id
        with self._lock:
            cached = self._sessions.get(conversation)
        if cached is not None:
            return cached, True
        if conversation in self._degraded:
            return self._fallback, False
        try:
            backend = self._provider.ensure(WorkspaceKey(conversation, context.user_id))
        except Exception as exc:
            if not self._fallback_enabled:
                raise SandboxUnavailableError(f'sandbox недоступен: {type(exc).__name__}') from exc
            with self._lock:
                self._degraded.add(conversation)
            key = WorkspaceKey(conversation, context.user_id)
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
            self._sessions[conversation] = backend
        return backend, True

    def _target(self) -> BackendProtocol:
        return self._resolve()[0]

    # --- BackendProtocol: синхронные операции ---

    def ls(self, path: str) -> LsResult:
        """Список файлов через активный backend."""
        return self._target().ls(path)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Чтение файла через активный backend."""
        return self._target().read(file_path, offset, limit)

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
        return self._target().grep(
            pattern,
            path,
            glob,
            max_count=max_count,
            ignore_case=ignore_case,
        )

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Glob через активный backend."""
        return self._target().glob(pattern, path)

    def write(self, file_path: str, content: str) -> WriteResult:
        """Запись файла через активный backend."""
        return self._target().write(file_path, content)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        """Правка файла через активный backend."""
        return self._target().edit(file_path, old_string, new_string, replace_all)

    def delete(self, file_path: str) -> DeleteResult:
        """Удаление через активный backend."""
        return self._target().delete(file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Загрузка файлов через активный backend."""
        return self._target().upload_files(files)

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Скачивание файлов через активный backend."""
        return self._target().download_files(paths)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Shell только в sandbox; в VFS fallback — честная ошибка."""
        target, is_sandbox = self._resolve()
        if not is_sandbox:
            return ExecuteResponse(output=_VFS_EXECUTE_DISABLED, exit_code=1, truncated=False)
        sandbox = cast('SandboxBackendProtocol', target)
        if timeout is not None:
            return sandbox.execute(command, timeout=timeout)
        return sandbox.execute(command)

    # --- Асинхронные операции ---

    async def als(self, path: str) -> LsResult:
        """Асинхронный список файлов."""
        return await self._target().als(path)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """Асинхронное чтение."""
        return await self._target().aread(file_path, offset, limit)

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
        return await self._target().agrep(
            pattern,
            path,
            glob,
            max_count=max_count,
            ignore_case=ignore_case,
        )

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Асинхронный glob."""
        return await self._target().aglob(pattern, path)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """Асинхронная запись."""
        return await self._target().awrite(file_path, content)

    async def aedit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """Асинхронная правка."""
        return await self._target().aedit(file_path, old_string, new_string, replace_all)

    async def adelete(self, file_path: str) -> DeleteResult:
        """Асинхронное удаление."""
        return await self._target().adelete(file_path)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Асинхронная загрузка."""
        return await self._target().aupload_files(files)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Асинхронное скачивание."""
        return await self._target().adownload_files(paths)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:  # noqa: ASYNC109
        """Асинхронный execute с тем же fallback-контрактом."""
        target, is_sandbox = self._resolve()
        if not is_sandbox:
            return ExecuteResponse(output=_VFS_EXECUTE_DISABLED, exit_code=1, truncated=False)
        sandbox = cast('SandboxBackendProtocol', target)
        if timeout is None:
            return await sandbox.aexecute(command)
        return await sandbox.aexecute(command, timeout=timeout)

    # --- BaseSandbox: явно отключаем capture-offload на обёртке ---

    enable_capture_offload = False

    def __getattr__(self, name: str) -> Any:
        """Неизвестные атрибуты не проксируем: опечатка должна падать явно."""
        raise AttributeError(name)
