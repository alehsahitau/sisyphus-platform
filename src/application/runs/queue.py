"""Очередь сообщений внутри активного запуска: постановка, «сейчас», отмена.

Правила:
    * очередь — до трёх сообщений на запуск: больше не влезает в один ход
      осмысленно и раздувает контекст;
    * сообщение сразу пишется в историю (пользователь видит свой текст), но в
      граф попадает только при доставке;
    * доставка идемпотентна по `message_id`: повтор не создаёт второй ход;
    * «доставить сейчас» разрешено только для `running`: на паузе HITL сначала
      принимается решение, иначе мы молча отклонили бы side effect.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.events import RunStatus
from src.application.runs.dto import QueuedRunMessage

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.history import ConversationHistoryService
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.ports import RunMessageQueuePort

__all__ = [
    'MAX_QUEUED_MESSAGES',
    'MAX_QUEUED_MESSAGE_CHARS',
    'EnqueueRunMessageCommand',
    'EnqueueRunMessageUseCase',
    'ListRunQueueQuery',
    'RequestSteerCommand',
    'RequestSteerUseCase',
]

#: Предел очереди на один запуск.
MAX_QUEUED_MESSAGES = 3

#: Предел текста одного сообщения очереди.
MAX_QUEUED_MESSAGE_CHARS = 4000

#: Статусы, при которых сообщение имеет смысл ставить в очередь.
_QUEUEABLE_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.AWAITING_DECISION})


@dataclass(frozen=True, slots=True)
class EnqueueRunMessageCommand:
    """Поставить сообщение в очередь запуска."""

    user_id: str
    run_id: str
    content: str
    idempotency_key: str = ''


@dataclass(frozen=True, slots=True)
class RequestSteerCommand:
    """Доставить очередь немедленно, прервав текущий ход."""

    user_id: str
    run_id: str


class EnqueueRunMessageUseCase:
    """Проверить владельца и лимиты, сохранить сообщение и запись в истории."""

    def __init__(
        self,
        *,
        runs: RunCoordinator,
        queue: RunMessageQueuePort,
        history: ConversationHistoryService,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            runs: Координатор запуска (владение и статус).
            queue: Durable-очередь сообщений.
            history: Запись хода пользователя в историю разговора.
            clock: Источник времени.
            id_factory: Генератор `message_id`.
        """
        self._runs = runs
        self._queue = queue
        self._history = history
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    async def execute(self, command: EnqueueRunMessageCommand) -> QueuedRunMessage:
        """Поставить сообщение в очередь.

        Raises:
            NotFoundError: Запуск не найден.
            ForbiddenError: Запуск принадлежит другому пользователю.
            InvalidCommandError: Запуск неактивен, текст пуст/длинен или очередь полна.
        """
        run = await self._runs.get(command.run_id)
        if run is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': command.run_id})
        if run.user_id != command.user_id:
            raise ForbiddenError('Писать в запуск может только его владелец.')
        if run.status not in _QUEUEABLE_STATUSES:
            raise InvalidCommandError('Запуск не принимает сообщения: он уже завершён или ещё не начат.')
        text = command.content.strip()
        if not text:
            raise InvalidCommandError('Пустое сообщение не ставится в очередь.')
        if len(text) > MAX_QUEUED_MESSAGE_CHARS:
            raise InvalidCommandError(f'Сообщение длиннее {MAX_QUEUED_MESSAGE_CHARS} символов: сократите его.')
        message_id = self._id_factory()
        stored = await self._queue.enqueue(
            QueuedRunMessage(
                message_id=message_id,
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                user_id=command.user_id,
                content=text,
                created_at=self._clock(),
            ),
            idempotency_key=command.idempotency_key.strip() or message_id,
            limit=MAX_QUEUED_MESSAGES,
        )
        await self._history.record_user_message(
            conversation_id=run.conversation_id,
            user_id=run.user_id,
            thread_id=run.thread_id,
            agent_id=run.agent_id,
            run_id=run.run_id,
            content=stored.content,
            message_id=stored.message_id,
        )
        return stored


class RequestSteerUseCase:
    """Выставить durable-флаг немедленной доставки."""

    def __init__(self, *, runs: RunCoordinator, queue: RunMessageQueuePort) -> None:
        """Собрать сценарий."""
        self._runs = runs
        self._queue = queue

    async def execute(self, command: RequestSteerCommand) -> bool:
        """Попросить worker прервать ход и влить очередь.

        Raises:
            NotFoundError: Запуск не найден.
            ForbiddenError: Запуск принадлежит другому пользователю.
            InvalidCommandError: Запуск не `running` или очередь пуста.
        """
        run = await self._runs.get(command.run_id)
        if run is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': command.run_id})
        if run.user_id != command.user_id:
            raise ForbiddenError('Управлять доставкой может только владелец запуска.')
        if run.status is not RunStatus.RUNNING:
            raise InvalidCommandError('Доставить сейчас можно только во время выполнения.')
        if await self._queue.count_pending(run.run_id) == 0:
            raise InvalidCommandError('Очередь пуста.')
        return await self._runs.request_steer(run.run_id)


class ListRunQueueQuery:
    """Очередь запуска для UI (только владельцу)."""

    def __init__(self, *, runs: RunCoordinator, queue: RunMessageQueuePort) -> None:
        """Собрать запрос."""
        self._runs = runs
        self._queue = queue

    async def execute(self, *, run_id: str, actor_user_id: str) -> tuple[QueuedRunMessage, ...]:
        """Вернуть недоставленные сообщения в порядке поступления.

        Raises:
            NotFoundError: Запуск не найден.
            ForbiddenError: Запуск принадлежит другому пользователю.
        """
        run = await self._runs.get(run_id)
        if run is None:
            raise NotFoundError('Запуск не найден.', details={'run_id': run_id})
        if run.user_id != actor_user_id:
            raise ForbiddenError('Очередь запуска доступна только владельцу.')
        return await self._queue.list_pending(run_id, limit=MAX_QUEUED_MESSAGES)
