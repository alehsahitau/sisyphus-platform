"""Разрешение workspace и координация записи для исполнителя запусков.

Модуль держит привязку `RunRequest`/`ResumeRequest` к workspace родительского
разговора или `TaskScope` фоновой задачи, захват эксклюзивного писателя и
привязку ContextVar на время графового стрима. Отделение от `executor.py`
сохраняет нормализатор событий компактным, не меняя поведение исполнителя.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.infrastructure.agent_runtime.stream_helpers import _set_span_error, _set_span_status
from src.infrastructure.agent_runtime.task_workspace import (
    SubagentExclusiveWriterResolverPort,
    build_workspace_binding,
)
from src.infrastructure.logging import get_logger
from src.infrastructure.sandbox.context import workspace_scope
from src.infrastructure.sandbox.task_scope import bind_task_scope
from src.infrastructure.sandbox.workspace_guard import (
    WORKSPACE_BUSY_CODE,
    WORKSPACE_BUSY_USER_MESSAGE,
    InMemoryWorkspaceWriteGuard,
    PinnedWorkspaceWriteGuard,
    bind_workspace_write_guard,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from contextlib import ExitStack

    from src.infrastructure.agent_runtime.task_workspace import (
        SubagentTaskScopeResolverPort,
        WorkspaceBinding,
    )
    from src.infrastructure.sandbox.contracts import SandboxUnavailableError
    from src.infrastructure.sandbox.workspace_guard import WorkspaceWriteGuardPort

__all__ = [
    'SANDBOX_UNAVAILABLE_CODE',
    'SANDBOX_UNAVAILABLE_MESSAGE',
    'ExecutorWorkspace',
    'sandbox_unavailable_event',
    'terminal_failure_event',
]

_log = get_logger(__name__)

#: Код отказа фоновой задачи при недоступном workspace/sandbox.
SANDBOX_UNAVAILABLE_CODE = 'sandbox_unavailable'

#: Безопасный текст отказа того же сценария.
SANDBOX_UNAVAILABLE_MESSAGE = 'Рабочее пространство фоновой задачи недоступно. Повторите попытку позже.'


def terminal_failure_event(
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> RuntimeEvent:
    """Собрать терминальный отказ с машинным кодом ошибки."""
    error: dict[str, Any] = {'code': code, 'message': message}
    if details:
        error['details'] = details
    _set_span_error(code)
    _set_span_status(RunStatus.FAILED.value)
    return RuntimeEvent(
        EventKind.RUN_TERMINAL,
        {'status': RunStatus.FAILED.value, 'error': error},
    )


def sandbox_unavailable_event(
    exc: SandboxUnavailableError,
    *,
    run_id: str,
    conversation_id: str,
    user_id: str,
) -> RuntimeEvent:
    """Залогировать недоступный sandbox фоновой задачи и вернуть `sandbox_unavailable`."""
    _log.warning(
        'sandbox недоступен для фоновой задачи',
        extra={
            'run_id': run_id,
            'conversation_id': conversation_id,
            'user_id': user_id,
            'code': SANDBOX_UNAVAILABLE_CODE,
            'error_type': type(exc).__name__,
        },
    )
    return terminal_failure_event(code=SANDBOX_UNAVAILABLE_CODE, message=SANDBOX_UNAVAILABLE_MESSAGE)


class ExecutorWorkspace:
    """Резолвер workspace запуска, guard эксклюзивной записи и привязка scope."""

    def __init__(
        self,
        *,
        task_scope_resolver: SubagentTaskScopeResolverPort | None = None,
        task_workspace_dir: str = '/workspace',
        write_guard: WorkspaceWriteGuardPort | None = None,
    ) -> None:
        """Запомнить порты workspace-ограничений; без guard используется in-memory."""
        self._task_scope_resolver = task_scope_resolver
        self._task_workspace_dir = (task_workspace_dir or '').strip() or '/workspace'
        self._write_guard = write_guard or InMemoryWorkspaceWriteGuard()

    def default_binding(self, *, conversation_id: str, user_id: str) -> WorkspaceBinding:
        """Собрать привязку обычного запуска без задачи и pin-а писателя."""
        return build_workspace_binding(conversation_id=conversation_id, user_id=user_id)

    @asynccontextmanager
    async def session(self, request: Any) -> AsyncGenerator[RuntimeEvent | WorkspaceBinding]:
        """Разрешить binding и занять эксклюзивную запись на время исполнения."""
        outcome = await self.binding_for(request)
        if isinstance(outcome, RuntimeEvent):
            yield outcome
            return
        busy = self.acquire_exclusive_writer(
            outcome,
            run_id=str(getattr(request, 'run_id', '') or ''),
            user_id=str(getattr(request, 'user_id', '') or ''),
        )
        if busy is not None:
            yield busy
            return
        try:
            yield outcome
        finally:
            self.release_exclusive_writer(outcome)

    async def binding_for(self, request: Any) -> WorkspaceBinding | RuntimeEvent:
        """Определить workspace запуска; subagent без задачи отклоняется fail-closed."""
        execution_class = str(getattr(request, 'execution_class', '') or '')
        is_subagent = execution_class == 'subagent'
        user_id = str(getattr(request, 'user_id', '') or '').strip()
        conversation_id = str(getattr(request, 'conversation_id', '') or '').strip()
        run_id = str(getattr(request, 'run_id', '') or '').strip()
        task = None
        if self._task_scope_resolver is not None:
            try:
                task = await self._task_scope_resolver.resolve_task(
                    run_id=run_id,
                    task_conversation_id=conversation_id,
                    user_id=user_id,
                )
            except Exception as exc:  # noqa: BLE001 - сбой резолвера не должен подменять scope
                if is_subagent:
                    _log.error(
                        'не удалось определить workspace фоновой задачи',
                        extra={
                            'run_id': run_id,
                            'conversation_id': conversation_id,
                            'user_id': user_id,
                            'code': SANDBOX_UNAVAILABLE_CODE,
                            'error_type': type(exc).__name__,
                        },
                        exc_info=True,
                    )
                    return terminal_failure_event(
                        code=SANDBOX_UNAVAILABLE_CODE,
                        message=SANDBOX_UNAVAILABLE_MESSAGE,
                    )
                _log.warning(
                    'резолвер workspace задачи недоступен для обычного запуска',
                    extra={
                        'run_id': run_id,
                        'conversation_id': conversation_id,
                        'error_type': type(exc).__name__,
                    },
                )
                task = None
        if task is None:
            if is_subagent:
                reason = 'resolver_unavailable' if self._task_scope_resolver is None else 'task_not_found'
                _log.warning(
                    'workspace фоновой задачи не найден: запуск отклонён',
                    extra={
                        'run_id': run_id,
                        'conversation_id': conversation_id,
                        'user_id': user_id,
                        'code': SANDBOX_UNAVAILABLE_CODE,
                        'reason': reason,
                    },
                )
                return terminal_failure_event(
                    code=SANDBOX_UNAVAILABLE_CODE,
                    message=SANDBOX_UNAVAILABLE_MESSAGE,
                    details={'reason': reason},
                )
            pinned = await self.active_exclusive_writer(
                user_id=user_id,
                parent_conversation_id=conversation_id,
                run_id=run_id,
            )
            return build_workspace_binding(
                conversation_id=conversation_id,
                user_id=user_id,
                exclusive_writer_task_id=pinned,
            )
        try:
            binding = build_workspace_binding(
                conversation_id=conversation_id,
                user_id=user_id,
                task=task,
                workspace_dir=self._task_workspace_dir,
            )
        except ValueError as exc:
            _log.error(
                'не удалось собрать workspace scope фоновой задачи',
                extra={
                    'run_id': run_id,
                    'conversation_id': conversation_id,
                    'code': SANDBOX_UNAVAILABLE_CODE,
                    'error_type': type(exc).__name__,
                },
            )
            return terminal_failure_event(
                code=SANDBOX_UNAVAILABLE_CODE,
                message=SANDBOX_UNAVAILABLE_MESSAGE,
            )
        if binding.is_exclusive:
            other = await self.active_exclusive_writer(
                user_id=user_id,
                parent_conversation_id=binding.conversation_id,
                exclude_task_id=task.task_id,
                run_id=run_id,
            )
            if other is not None:
                _log.warning(
                    'эксклюзивный писатель разговора уже активен',
                    extra={
                        'run_id': run_id,
                        'conversation_id': binding.conversation_id,
                        'task_id': task.task_id,
                        'code': WORKSPACE_BUSY_CODE,
                    },
                )
                return terminal_failure_event(
                    code=WORKSPACE_BUSY_CODE,
                    message=WORKSPACE_BUSY_USER_MESSAGE,
                )
        return binding

    async def active_exclusive_writer(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        exclude_task_id: str = '',
        run_id: str = '',
    ) -> str | None:
        """Спросить хранилище задач об активном эксклюзивном писателе разговора."""
        resolver = self._task_scope_resolver
        if resolver is None or not isinstance(resolver, SubagentExclusiveWriterResolverPort):
            return None
        try:
            return await resolver.active_exclusive_writer(
                user_id=user_id,
                parent_conversation_id=parent_conversation_id,
                exclude_task_id=exclude_task_id,
            )
        except Exception as exc:  # noqa: BLE001 - сбой проверки не отменяет in-memory guard
            _log.warning(
                'не удалось проверить активного эксклюзивного писателя',
                extra={
                    'run_id': run_id,
                    'conversation_id': parent_conversation_id,
                    'error_type': type(exc).__name__,
                },
            )
            return None

    def acquire_exclusive_writer(
        self,
        binding: WorkspaceBinding,
        *,
        run_id: str,
        user_id: str,
    ) -> RuntimeEvent | None:
        """Занять эксклюзивную запись разговора либо вернуть отказ `workspace_busy`."""
        scope = binding.task_scope
        if scope is None or not binding.is_exclusive:
            return None
        if self._write_guard.try_acquire_exclusive(binding.conversation_id, scope.task_id):
            return None
        _log.warning(
            'эксклюзивный писатель разговора уже активен',
            extra={
                'run_id': run_id,
                'conversation_id': binding.conversation_id,
                'user_id': user_id,
                'task_id': scope.task_id,
                'code': WORKSPACE_BUSY_CODE,
            },
        )
        return terminal_failure_event(code=WORKSPACE_BUSY_CODE, message=WORKSPACE_BUSY_USER_MESSAGE)

    def release_exclusive_writer(self, binding: WorkspaceBinding) -> None:
        """Освободить эксклюзивную запись, если запуск её занимал."""
        scope = binding.task_scope
        if scope is not None and binding.is_exclusive:
            self._write_guard.release_exclusive(binding.conversation_id, scope.task_id)

    def bind_execution(self, stack: ExitStack, binding: WorkspaceBinding, user_id: str) -> None:
        """Привязать workspace, task scope и guard записи к контексту исполнения."""
        stack.enter_context(workspace_scope(binding.conversation_id, binding.user_id or user_id))
        if binding.task_scope is not None:
            stack.enter_context(bind_task_scope(binding.task_scope))
        guard: WorkspaceWriteGuardPort = self._write_guard
        if binding.exclusive_writer_task_id and binding.task_scope is None:
            guard = PinnedWorkspaceWriteGuard(
                self._write_guard,
                parent_conversation_id=binding.conversation_id,
                writer_task_id=binding.exclusive_writer_task_id,
            )
        stack.enter_context(bind_workspace_write_guard(guard))
