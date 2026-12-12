"""Очередь сообщений запуска: постановка, лимиты, «сейчас» и история."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)

from src.application.conversations.history import ConversationHistoryService
from src.application.errors import ForbiddenError, InvalidCommandError
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.queue import (
    MAX_QUEUED_MESSAGES,
    EnqueueRunMessageCommand,
    EnqueueRunMessageUseCase,
    ListRunQueueQuery,
    RequestSteerCommand,
    RequestSteerUseCase,
)

_USER = 'usr_1'
_NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


class _Clock:
    """Детерминированные часы."""

    def __call__(self) -> datetime:
        """Вернуть фиксированное время."""
        return _NOW


def _stack() -> tuple[RunCoordinator, InMemoryRunMessageQueue, EnqueueRunMessageUseCase, ConversationHistoryService]:
    """Собрать координатор, очередь, сценарий и историю в памяти."""
    conversations = InMemoryConversationRepository()
    coordinator = RunCoordinator(
        runs=InMemoryRunRepository(),
        events=InMemoryRunEventStore(),
        clock=_Clock(),
        lease_seconds=30.0,
    )
    queue = InMemoryRunMessageQueue()
    history = ConversationHistoryService(conversations=conversations, clock=_Clock())
    use_case = EnqueueRunMessageUseCase(runs=coordinator, queue=queue, history=history, clock=_Clock())
    return coordinator, queue, use_case, history


async def _running(coordinator: RunCoordinator, *, conversation_id: str = 'conv-1') -> Any:
    """Создать запуск и захватить его worker'ом (статус `running`)."""
    record = await coordinator.accept(
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=_USER,
        agent_id='assistant',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери резюме')
    claimed = await coordinator.claim(record.run_id, worker_id='worker-a')
    assert claimed is not None
    return claimed


async def test_enqueue_writes_queue_and_history() -> None:
    """Сообщение сразу в очереди и в истории, с одним message_id."""
    # Arrange
    coordinator, queue, use_case, history = _stack()
    run = await _running(coordinator)

    # Act
    message = await use_case.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='  добавь Python  ', idempotency_key='k1')
    )

    # Assert
    assert message.content == 'добавь Python'
    assert await queue.count_pending(run.run_id) == 1
    stored = await history.message_for_run(run.run_id, role='user')
    assert stored is not None
    assert stored.message_id == message.message_id
    assert stored.content == 'добавь Python'


async def test_queue_accepts_three_and_rejects_fourth() -> None:
    """Очередь ограничена тремя сообщениями на запуск."""
    # Arrange
    coordinator, _, use_case, _ = _stack()
    run = await _running(coordinator)
    for index in range(MAX_QUEUED_MESSAGES):
        await use_case.execute(
            EnqueueRunMessageCommand(
                user_id=_USER, run_id=run.run_id, content=f'msg {index}', idempotency_key=f'k{index}'
            )
        )

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='Очередь заполнена'):
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='fourth', idempotency_key='k4')
        )


async def test_enqueue_requires_owner() -> None:
    """Писать в чужой запуск нельзя."""
    # Arrange
    coordinator, _, use_case, _ = _stack()
    run = await _running(coordinator)

    # Act / Assert
    with pytest.raises(ForbiddenError):
        await use_case.execute(
            EnqueueRunMessageCommand(user_id='usr_other', run_id=run.run_id, content='x', idempotency_key='k')
        )


async def test_enqueue_rejects_terminal_run() -> None:
    """Завершённый запуск сообщений не принимает."""
    # Arrange
    coordinator, _, use_case, _ = _stack()
    run = await _running(coordinator)
    await coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='не принимает'):
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='x', idempotency_key='k')
        )


async def test_enqueue_is_idempotent_by_key() -> None:
    """Повтор ключа возвращает то же сообщение и не дублирует очередь."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='once', idempotency_key='same')

    # Act
    first = await use_case.execute(command)
    second = await use_case.execute(command)

    # Assert
    assert first.message_id == second.message_id
    assert await queue.count_pending(run.run_id) == 1


async def test_repeat_with_full_queue_returns_existing_message() -> None:
    """Повтор ключа идемпотентен даже при заполненной очереди."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    first_command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='первое', idempotency_key='k1')
    first = await use_case.execute(first_command)
    for index in range(1, MAX_QUEUED_MESSAGES):
        await use_case.execute(
            EnqueueRunMessageCommand(
                user_id=_USER, run_id=run.run_id, content=f'msg {index}', idempotency_key=f'extra{index}'
            )
        )

    # Act
    repeated = await use_case.execute(first_command)

    # Assert
    assert repeated.message_id == first.message_id
    assert await queue.count_pending(run.run_id) == MAX_QUEUED_MESSAGES


async def test_repeat_key_after_redaction_is_rejected() -> None:
    """После обнуления текста повтор ключа не выдаёт `[redacted]` за исходный ввод."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='секрет', idempotency_key='same')
    await use_case.execute(command)

    # Act
    await queue.cancel_pending(run.run_id, now=_NOW)

    # Assert
    with pytest.raises(InvalidCommandError, match='уже обработано'):
        await use_case.execute(command)


async def test_parallel_enqueue_respects_limit() -> None:
    """Две параллельные постановки не обходят предел: лимит атомарен."""
    import asyncio  # noqa: PLC0415 - ленивый импорт на тестовом пути

    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    for index in range(MAX_QUEUED_MESSAGES - 1):
        await use_case.execute(
            EnqueueRunMessageCommand(
                user_id=_USER, run_id=run.run_id, content=f'msg {index}', idempotency_key=f'k{index}'
            )
        )

    async def _enqueue(key: str) -> Any:
        return await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content=key, idempotency_key=key)
        )

    # Act
    results = await asyncio.gather(_enqueue('a'), _enqueue('b'), return_exceptions=True)

    # Assert
    assert sum(1 for item in results if not isinstance(item, BaseException)) == 1
    rejected = [item for item in results if isinstance(item, BaseException)]
    assert len(rejected) == 1
    assert isinstance(rejected[0], InvalidCommandError)
    assert await queue.count_pending(run.run_id) == MAX_QUEUED_MESSAGES


async def test_request_steer_only_for_running() -> None:
    """На паузе HITL «сейчас» недоступно: сначала решение по карточке."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    await use_case.execute(EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='x', idempotency_key='k'))
    await coordinator.finish(run.run_id, status=RunStatus.AWAITING_DECISION, worker_id='worker-a')

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='только во время выполнения'):
        await RequestSteerUseCase(runs=coordinator, queue=queue).execute(
            RequestSteerCommand(user_id=_USER, run_id=run.run_id)
        )


async def test_request_steer_sets_flag_for_running() -> None:
    """Во время выполнения флаг выставляется, очередь не пуста."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    await use_case.execute(EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='x', idempotency_key='k'))

    # Act
    requested = await RequestSteerUseCase(runs=coordinator, queue=queue).execute(
        RequestSteerCommand(user_id=_USER, run_id=run.run_id)
    )

    # Assert
    assert requested is True
    assert await coordinator.is_steer_requested(run.run_id) is True


async def test_list_queue_requires_owner() -> None:
    """Очередь читается только владельцем."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    await use_case.execute(EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='x', idempotency_key='k'))

    # Act / Assert
    with pytest.raises(ForbiddenError):
        await ListRunQueueQuery(runs=coordinator, queue=queue).execute(run_id=run.run_id, actor_user_id='usr_other')
    pending = await ListRunQueueQuery(runs=coordinator, queue=queue).execute(run_id=run.run_id, actor_user_id=_USER)
    assert [item.content for item in pending] == ['x']
