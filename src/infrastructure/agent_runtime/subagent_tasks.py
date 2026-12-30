"""Durable-адаптер порта фоновых задач поверх use cases и PostgreSQL.

Идентичность (`user_id`, разговор, `run_id`, `worker_id`, `attempt`) берётся
только из серверного run-контекста: `configurable` графа либо `ContextVar`,
который выставляет worker/тест. Вне активного запуска инструменты получают
`delegation_disabled`, а `pending_outcomes` возвращает пустой кортеж
(fail-closed). Аргументов идентичности в порте и инструментах нет.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NoReturn

from src.agent_core.agents.async_subagents import (
    SubagentTaskError,
    TaskHandle,
    TaskOutcome,
    TaskSnapshot,
)
from src.application.errors import (
    ApplicationError,
    BusyError,
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
    TurnAcceptWriteError,
    VersionConflictError,
)
from src.application.subagent_tasks.dto import (
    CancelSubagentTaskCommand,
    StartSubagentTaskCommand,
    UpdateSubagentTaskCommand,
)
from src.domain.subagent_task import SubagentCancelSource, SubagentTaskStatus
from src.infrastructure.logging import current_log_context, get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from src.application.subagent_tasks.cancel import CancelSubagentTaskUseCase
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from src.application.subagent_tasks.queries import (
        GetSubagentTaskQuery,
        GetSubagentTaskResultQuery,
        ListSubagentTasksQuery,
    )
    from src.application.subagent_tasks.start import StartSubagentTaskUseCase
    from src.application.subagent_tasks.update import UpdateSubagentTaskUseCase

__all__ = [
    'DurableSubagentTaskAdapter',
    'RunContext',
    'bind_subagent_run_context',
    'current_subagent_run_context',
    'reset_subagent_run_context',
    'resolve_run_context',
    'subagent_run_context_scope',
]

_log = get_logger(__name__)

#: Публичные статусы модели/UI → хранимый статус задачи.
_PUBLIC_STATUS_TO_STORED: dict[str, SubagentTaskStatus] = {
    'pending': SubagentTaskStatus.ACTIVE,
    'running': SubagentTaskStatus.ACTIVE,
    'cancelling': SubagentTaskStatus.ACTIVE,
    'success': SubagentTaskStatus.SUCCEEDED,
    'error': SubagentTaskStatus.FAILED,
    'cancelled': SubagentTaskStatus.CANCELLED,
    'timeout': SubagentTaskStatus.EXPIRED,
}
_STORED_STATUS_NAMES: dict[str, SubagentTaskStatus] = {status.value: status for status in SubagentTaskStatus}


@dataclass(frozen=True, slots=True)
class RunContext:
    """Серверный контекст запуска, из которого действуют инструменты задач.

    Attributes:
        user_id: Владелец из проверенного principal.
        conversation_id: Родительский разговор (`thread_id`).
        run_id: Текущий запуск родителя.
        worker_id: Процесс, удерживающий lease родительского запуска.
        attempt: Номер попытки lease для fencing.
    """

    user_id: str
    conversation_id: str
    run_id: str = ''
    worker_id: str = ''
    attempt: int = 0


_CURRENT_RUN_CONTEXT: ContextVar[RunContext | None] = ContextVar(
    'sisyphus_subagent_run_context',
    default=None,
)


def current_subagent_run_context() -> RunContext | None:
    """Вернуть явно привязанный контекст запуска либо `None`."""
    return _CURRENT_RUN_CONTEXT.get()


def bind_subagent_run_context(context: RunContext | None) -> RunContext | None:
    """Привязать контекст и вернуть previous-value для восстановления."""
    previous = _CURRENT_RUN_CONTEXT.get()
    _CURRENT_RUN_CONTEXT.set(context)
    return previous


def reset_subagent_run_context(previous: RunContext | None) -> None:
    """Восстановить previous-value; token-reset не переживает смену Context."""
    _CURRENT_RUN_CONTEXT.set(previous)


@contextmanager
def subagent_run_context_scope(context: RunContext | None) -> Generator[None]:
    """Временно привязать серверный run-контекст для адаптера и тестов."""
    previous = bind_subagent_run_context(context)
    try:
        yield
    finally:
        reset_subagent_run_context(previous)


def resolve_run_context() -> RunContext | None:
    """Собрать контекст из `ContextVar`, `configurable` графа или лог-контекста.

    `worker_id`/`attempt` в production приходят из `log_context`, который
    выставляет `RunWorker.run_scope`; в тестах и при явной проводке их можно
    передать через `configurable` или `subagent_run_context_scope`.
    """
    bound = _CURRENT_RUN_CONTEXT.get()
    if bound is not None:
        return bound
    configurable = _graph_configurable()
    user_id = _text(configurable.get('user_id'))
    conversation_id = _text(configurable.get('conversation_id')) or _text(configurable.get('thread_id'))
    run_id = _text(configurable.get('run_id'))
    worker_id = _text(configurable.get('worker_id'))
    attempt = _attempt(configurable.get('attempt'))
    if not worker_id or attempt < 1:
        log_ctx = current_log_context()
        worker_id = worker_id or _text(log_ctx.get('worker_id'))
        if attempt < 1:
            attempt = _attempt(log_ctx.get('attempt'))
    if not (user_id or conversation_id or run_id):
        return None
    return RunContext(
        user_id=user_id,
        conversation_id=conversation_id,
        run_id=run_id,
        worker_id=worker_id,
        attempt=attempt,
    )


def _graph_configurable() -> dict[str, Any]:
    """Прочитать `configurable` текущего графа; вне графа — пустой словарь."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути инструмента
    except Exception:  # noqa: BLE001 - вне графа контекста нет
        return {}
    try:
        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа контекста нет
        return {}
    if not isinstance(config, Mapping):
        return {}
    configurable = config.get('configurable')
    return dict(configurable) if isinstance(configurable, Mapping) else {}


def _text(value: Any) -> str:
    """Привести значение к непустой строке."""
    return str(value or '').strip()


def _attempt(value: Any) -> int:
    """Разобрать номер попытки; `bool` и мусор означают 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if value >= 1 else 0
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed >= 1 else 0
    return 0


class DurableSubagentTaskAdapter:
    """Реализация `SubagentTaskPort` поверх use cases жизненного цикла задач."""

    def __init__(  # noqa: PLR0913 - явный DI сценариев и хранилища
        self,
        *,
        start: StartSubagentTaskUseCase,
        update: UpdateSubagentTaskUseCase,
        cancel: CancelSubagentTaskUseCase,
        list_query: ListSubagentTasksQuery,
        get_query: GetSubagentTaskQuery,
        result_query: GetSubagentTaskResultQuery,
        tasks: SubagentTaskRepositoryPort,
        clock: Callable[[], datetime] | None = None,
        run_context_provider: Callable[[], RunContext | None] | None = None,
    ) -> None:
        """Собрать адаптер.

        Args:
            start: Приём новой фоновой задачи.
            update: Уточнение существующей задачи.
            cancel: Отмена задачи моделью.
            list_query: Список задач разговора.
            get_query: Карточка задачи с выдержкой результата.
            result_query: Фрагмент результата по offset.
            tasks: Хранилище задач для owner/conversation-проверок и ACK.
            clock: Источник времени для ACK.
            run_context_provider: Источник серверного контекста; по умолчанию
                `resolve_run_context`.
        """
        self._start = start
        self._update = update
        self._cancel = cancel
        self._list_query = list_query
        self._get_query = get_query
        self._result_query = result_query
        self._tasks = tasks
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._run_context_provider = run_context_provider or resolve_run_context

    async def start(self, *, agent: str, instruction: str, tool_call_id: str) -> TaskHandle:
        """Принять задачу от имени текущего родительского запуска."""
        context = self._require_context(require_lease=True)
        command = StartSubagentTaskCommand(
            user_id=context.user_id,
            parent_conversation_id=context.conversation_id,
            parent_run_id=context.run_id,
            worker_id=context.worker_id,
            attempt=context.attempt,
            agent_name=agent,
            instruction=instruction,
            tool_call_id=tool_call_id,
        )
        try:
            result = await self._start.execute(command)
        except SubagentTaskError:
            raise
        except Exception as exc:  # noqa: BLE001 - ожидаемые ошибки переводятся, прочие пробрасываются
            _raise_translated(exc)
        return TaskHandle(
            task_id=result.task.task_id,
            status=result.task.public_status,
            generation=result.task.generation,
            queued=result.queued,
        )

    async def check(self, *, task_id: str, offset: int) -> TaskSnapshot:
        """Вернуть статус и фрагмент результата задачи текущего разговора."""
        context = self._require_context()
        try:
            task = await self._tasks.get_for_user(user_id=context.user_id, task_id=task_id)
            if task is None or task.parent_conversation_id != context.conversation_id:
                raise SubagentTaskError(
                    'not_found',
                    'Фоновая задача не найдена.',
                    next_action='Проверь список задач через list_async_tasks.',
                )
            result = await self._result_query.execute(
                user_id=context.user_id,
                task_id=task_id,
                offset=offset,
            )
        except SubagentTaskError:
            raise
        except Exception as exc:  # noqa: BLE001 - ожидаемые ошибки переводятся, прочие пробрасываются
            _raise_translated(exc)
        return TaskSnapshot(
            task_id=task.task_id,
            agent_name=task.agent_name,
            title=task.title,
            status=result.public_status,
            generation=task.generation,
            result_text=result.text,
            next_offset=result.next_offset,
            caveat=result.caveat,
            error_code=result.error_code,
        )

    async def update(self, *, task_id: str, instruction: str, tool_call_id: str) -> TaskHandle:
        """Добавить поколение инструкции задаче текущего разговора."""
        context = self._require_context(require_lease=True)
        command = UpdateSubagentTaskCommand(
            user_id=context.user_id,
            parent_conversation_id=context.conversation_id,
            parent_run_id=context.run_id,
            worker_id=context.worker_id,
            attempt=context.attempt,
            task_id=task_id,
            instruction=instruction,
            tool_call_id=tool_call_id,
        )
        try:
            result = await self._update.execute(command)
        except SubagentTaskError:
            raise
        except Exception as exc:  # noqa: BLE001 - ожидаемые ошибки переводятся, прочие пробрасываются
            _raise_translated(exc)
        return TaskHandle(
            task_id=result.task.task_id,
            status=result.task.public_status,
            generation=result.task.generation,
            queued=result.queued,
        )

    async def cancel(self, *, task_id: str) -> TaskSnapshot:
        """Отменить задачу моделью; чужая задача неотличима от отсутствующей."""
        context = self._require_context()
        try:
            task = await self._tasks.get_for_user(user_id=context.user_id, task_id=task_id)
            if task is None or task.parent_conversation_id != context.conversation_id:
                raise SubagentTaskError(
                    'not_found',
                    'Фоновая задача не найдена.',
                    next_action='Проверь список задач через list_async_tasks.',
                )
            result = await self._cancel.execute(
                CancelSubagentTaskCommand(
                    actor_user_id=context.user_id,
                    task_id=task_id,
                    source=SubagentCancelSource.MODEL,
                )
            )
        except SubagentTaskError:
            raise
        except Exception as exc:  # noqa: BLE001 - ожидаемые ошибки переводятся, прочие пробрасываются
            _raise_translated(exc)
        view = result.task
        return TaskSnapshot(
            task_id=view.task_id,
            agent_name=view.agent_name,
            title=view.title,
            status=view.public_status,
            generation=view.generation,
            caveat=view.caveat,
            error_code=view.error_code,
        )

    async def list(self, *, status: str | None) -> tuple[TaskSnapshot, ...]:
        """Вернуть до 20 задач текущего разговора без текстов результатов."""
        context = self._require_context()
        stored_status, public_filter = _parse_status_filter(status)
        try:
            views = await self._list_query.execute(
                user_id=context.user_id,
                parent_conversation_id=context.conversation_id,
                status=stored_status,
                limit=100 if public_filter is not None else 20,
            )
        except SubagentTaskError:
            raise
        except Exception as exc:  # noqa: BLE001 - ожидаемые ошибки переводятся, прочие пробрасываются
            _raise_translated(exc)
        if public_filter is not None:
            views = tuple(view for view in views if view.public_status == public_filter)
        return tuple(
            TaskSnapshot(
                task_id=view.task_id,
                agent_name=view.agent_name,
                title=view.title,
                status=view.public_status,
                generation=view.generation,
                caveat=view.caveat,
                error_code=view.error_code,
            )
            for view in views[:20]
        )

    async def pending_outcomes(self, *, limit: int) -> tuple[TaskOutcome, ...]:
        """Вернуть готовые недоставленные исходы текущего разговора."""
        context = self._run_context_provider()
        if context is None or not context.user_id or not context.conversation_id or not context.run_id:
            return ()
        tasks = await self._tasks.list_undelivered(
            parent_conversation_id=context.conversation_id,
            limit=max(1, int(limit)),
        )
        outcomes: list[TaskOutcome] = []
        for task in tasks:
            if task.user_id != context.user_id:
                continue
            try:
                view = await self._get_query.execute(user_id=context.user_id, task_id=task.task_id)
            except NotFoundError:  # observability noqa L2: задача удалена конкурентно, исход пропускается
                continue
            outcomes.append(
                TaskOutcome(
                    task_id=view.task_id,
                    generation=view.generation,
                    agent_name=view.agent_name,
                    title=view.title,
                    status=view.public_status,
                    caveat=view.caveat,
                    error_code=view.error_code,
                    result_excerpt=view.result_excerpt,
                )
            )
        return tuple(outcomes)

    async def acknowledge(self, *, deliveries: Mapping[str, int]) -> None:
        """Монотонно подтвердить доставку поколений в БД."""
        if not deliveries:
            return
        context = self._run_context_provider()
        if context is None or not context.user_id or not context.conversation_id or not context.run_id:
            return
        await self._tasks.acknowledge_deliveries(
            user_id=context.user_id,
            parent_conversation_id=context.conversation_id,
            deliveries=dict(deliveries),
            now=self._clock(),
        )

    def _require_context(self, *, require_lease: bool = False) -> RunContext:
        """Вернуть контекст запуска либо fail-closed отказ `delegation_disabled`."""
        context = self._run_context_provider()
        if context is None or not context.user_id or not context.conversation_id or not context.run_id:
            raise _disabled_error()
        if require_lease and (not context.worker_id or context.attempt < 1):
            raise _disabled_error()
        return context


def _disabled_error() -> SubagentTaskError:
    """Отказ вне активного run-контекста."""
    return SubagentTaskError(
        'delegation_disabled',
        'Фоновое делегирование недоступно вне активного запуска.',
        next_action='Продолжи обычный ответ без фоновых задач.',
    )


def _parse_status_filter(raw: str | None) -> tuple[SubagentTaskStatus | None, str | None]:
    """Разобрать фильтр статуса: публичное имя модели или хранимое значение."""
    if raw is None:
        return None, None
    value = raw.strip().lower()
    if not value:
        return None, None
    if value in _STORED_STATUS_NAMES:
        return _STORED_STATUS_NAMES[value], None
    if value in _PUBLIC_STATUS_TO_STORED:
        return _PUBLIC_STATUS_TO_STORED[value], value
    raise SubagentTaskError(
        'invalid_request',
        'Неизвестный фильтр статуса фоновых задач.',
        next_action='Используй pending, running, cancelling, success, error, cancelled или timeout.',
    )


def _raise_translated(exc: Exception) -> NoReturn:
    """Перевести ожидаемую ошибку приложения в `SubagentTaskError`; иначе пробросить."""
    translated = _translate_error(exc)
    if translated is None:
        raise exc
    raise translated from exc


def _translate_error(exc: Exception) -> SubagentTaskError | None:  # noqa: C901, PLR0911, PLR0912 - явная таблица кодов
    """Сопоставить типизированную ошибку приложения структурному отказу порта."""
    if isinstance(exc, SubagentTaskError):
        return exc
    if isinstance(exc, NotFoundError):
        return SubagentTaskError(
            'not_found',
            'Фоновая задача не найдена.',
            next_action='Проверь список задач через list_async_tasks.',
        )
    if isinstance(exc, BusyError):
        reason = str(exc.details.get('reason') or 'workspace_busy')
        if reason == 'workspace_busy':
            return SubagentTaskError(
                'workspace_busy',
                exc.message,
                next_action='Дождись завершения эксклюзивного воркера или отмени его через cancel_async_task.',
            )
        return SubagentTaskError('invalid_request', exc.message, next_action='Проверь аргументы вызова.')
    if isinstance(exc, ForbiddenError):
        return SubagentTaskError(
            'delegation_disabled',
            'Фоновая задача доступна только из активного запуска.',
            next_action='Начни новый ход и повтори запуск.',
        )
    if isinstance(exc, InvalidCommandError):
        reason = str(exc.details.get('reason') or '')
        if reason == 'limit_reached':
            return SubagentTaskError(
                'limit_reached',
                exc.message,
                next_action='Дождись завершения активной задачи или отмени её через cancel_async_task.',
            )
        if reason == 'delegation_disabled':
            return SubagentTaskError(
                'delegation_disabled',
                exc.message,
                next_action='Продолжи обычный ответ без фоновых задач.',
            )
        if reason == 'unknown_agent':
            return SubagentTaskError(
                'delegation_disabled',
                'Неизвестный тип фоновой задачи.',
                next_action='Укажи один из доступных типов воркеров.',
            )
        if reason == 'sandbox_unavailable':
            return SubagentTaskError(
                'sandbox_unavailable',
                exc.message,
                next_action='Повтори позже или выбери другой тип задачи.',
            )
        if reason == 'cancelling':
            return SubagentTaskError(
                'invalid_request',
                exc.message,
                next_action='Дождись завершения отмены.',
            )
        return SubagentTaskError('invalid_request', exc.message, next_action='Проверь аргументы вызова.')
    if isinstance(exc, IdempotencyConflictError):
        return SubagentTaskError(
            'invalid_request',
            'Вызов инструмента уже связан с другой задачей.',
            next_action='Повтори с тем же содержимым или новым вызовом.',
        )
    if isinstance(exc, VersionConflictError):
        return SubagentTaskError(
            'invalid_request',
            'Задача изменилась конкурентно.',
            next_action='Повтори вызов.',
        )
    if isinstance(exc, TurnAcceptWriteError):
        return SubagentTaskError(
            'unavailable',
            'Не удалось сохранить фоновую задачу.',
            next_action='Повтори позже.',
        )
    if isinstance(exc, ApplicationError):
        return SubagentTaskError('unavailable', exc.message, next_action='Повтори позже.')
    if isinstance(exc, ValueError):
        return SubagentTaskError(
            'invalid_request',
            'Некорректные аргументы фоновой задачи.',
            next_action='Проверь аргументы вызова.',
        )
    return None
