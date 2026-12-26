"""Очередь сообщений запуска: постановка, лимиты, «сейчас» и история."""

from __future__ import annotations

import logging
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
from src.application.errors import ForbiddenError, IdempotencyConflictError, InvalidCommandError
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.queue import (
    MAX_QUEUED_MESSAGE_CHARS,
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


class _FailingHistory(ConversationHistoryService):
    """История, запись которой падает: сообщение очереди не должно остаться без хода."""

    async def record_user_message(self, **kwargs: Any) -> Any:
        del kwargs
        raise RuntimeError('history down')


def _stack(
    *,
    failing_history: bool = False,
) -> tuple[RunCoordinator, InMemoryRunMessageQueue, EnqueueRunMessageUseCase, ConversationHistoryService]:
    """Собрать координатор, очередь, сценарий и историю в памяти."""
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=_Clock(),
        lease_seconds=30.0,
    )
    queue = InMemoryRunMessageQueue(conversations=conversations, runs=runs)
    history: ConversationHistoryService = (
        _FailingHistory(conversations=conversations, clock=_Clock())
        if failing_history
        else ConversationHistoryService(conversations=conversations, clock=_Clock())
    )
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
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу')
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


async def test_enqueue_history_failure_rolls_back_queue_message() -> None:
    """Сбой записи истории откатывает постановку в очередь: сообщения-сироты нет."""
    # Arrange
    coordinator, queue, use_case, _history = _stack(failing_history=True)
    run = await _running(coordinator)

    # Act / Assert
    with pytest.raises(RuntimeError, match='history down'):
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='уточнение', idempotency_key='k1')
        )
    assert await queue.count_pending(run.run_id) == 0


async def test_enqueue_repeat_after_run_closed_returns_existing_message() -> None:
    """Повтор ключа возвращает принятое сообщение даже после закрытия запуска."""
    # Arrange
    coordinator, _queue, use_case, _ = _stack()
    run = await _running(coordinator)
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='успел', idempotency_key='same')
    first = await use_case.execute(command)
    await coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')

    # Act
    repeated = await use_case.execute(command)

    # Assert
    assert repeated.message_id == first.message_id
    assert repeated.content == 'успел'


async def test_enqueue_same_key_with_other_content_conflicts() -> None:
    """Тот же ключ с другим текстом — конфликт, а не возврат чужого сообщения."""
    # Arrange
    coordinator, queue, use_case, history = _stack()
    run = await _running(coordinator)
    await use_case.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='первое', idempotency_key='same')
    )

    # Act / Assert
    with pytest.raises(IdempotencyConflictError):
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='второе', idempotency_key='same')
        )
    assert await queue.count_pending(run.run_id) == 1
    stored = await history.message_for_run(run.run_id, role='user')
    assert stored is not None
    assert stored.content == 'первое'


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


async def test_find_by_idempotency_returns_message_and_rejects_redacted() -> None:
    """Поиск по ключу возвращает сообщение, а после redaction — отказ."""
    # Arrange
    coordinator, queue, use_case, _history = _stack()
    run = await _running(coordinator)
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='уточнение', idempotency_key='same')
    stored = await use_case.execute(command)

    # Act / Assert
    found = await queue.find_by_idempotency(run.run_id, 'same')
    assert found is not None
    assert found.message_id == stored.message_id
    assert await queue.find_by_idempotency(run.run_id, 'missing') is None
    await queue.cancel_pending(run.run_id, now=_NOW)
    with pytest.raises(InvalidCommandError, match='уже обработано'):
        await queue.find_by_idempotency(run.run_id, 'same')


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


async def test_queue_full_rejection_carries_reason_and_limit() -> None:
    """Переполнение несёт машинную причину и предел для клиентского перевода."""
    # Arrange
    coordinator, _queue, use_case, _ = _stack()
    run = await _running(coordinator)
    for index in range(MAX_QUEUED_MESSAGES):
        await use_case.execute(
            EnqueueRunMessageCommand(
                user_id=_USER, run_id=run.run_id, content=f'msg {index}', idempotency_key=f'k{index}'
            )
        )

    # Act
    with pytest.raises(InvalidCommandError) as caught:
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='fourth', idempotency_key='k-last')
        )

    # Assert
    assert caught.value.details == {'reason': 'queue_full', 'limit': MAX_QUEUED_MESSAGES}


async def test_terminal_run_rejection_carries_status() -> None:
    """Терминальный запуск: причина `run_closed` и фактический статус."""
    # Arrange
    coordinator, _queue, use_case, _ = _stack()
    run = await _running(coordinator)
    await coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')

    # Act
    with pytest.raises(InvalidCommandError) as caught:
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='x', idempotency_key='k')
        )

    # Assert
    assert caught.value.details == {'reason': 'run_closed', 'status': 'completed'}


async def test_empty_message_rejection_carries_reason() -> None:
    """Пустой текст отклоняется с причиной `empty_text`."""
    # Arrange
    coordinator, _queue, use_case, _ = _stack()
    run = await _running(coordinator)

    # Act
    with pytest.raises(InvalidCommandError) as caught:
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='   ', idempotency_key='k')
        )

    # Assert
    assert caught.value.details == {'reason': 'empty_text'}


async def test_oversized_message_rejection_carries_limit() -> None:
    """Длинный текст: причина `text_too_long` и предел."""
    # Arrange
    coordinator, _queue, use_case, _ = _stack()
    run = await _running(coordinator)

    # Act
    with pytest.raises(InvalidCommandError) as caught:
        await use_case.execute(
            EnqueueRunMessageCommand(
                user_id=_USER,
                run_id=run.run_id,
                content='x' * (MAX_QUEUED_MESSAGE_CHARS + 1),
                idempotency_key='k',
            )
        )

    # Assert
    assert caught.value.details == {'reason': 'text_too_long', 'limit': MAX_QUEUED_MESSAGE_CHARS}


@pytest.mark.parametrize(
    ('status', 'reason'),
    [
        (RunStatus.AWAITING_DECISION, 'not_running'),
        (RunStatus.RUNNING, 'queue_empty'),
    ],
)
async def test_steer_rejection_carries_reason(status: RunStatus, reason: str) -> None:
    """Steer отвечает машинной причиной: не тот статус или пустая очередь."""
    # Arrange
    coordinator, queue, use_case, _ = _stack()
    run = await _running(coordinator)
    if status is RunStatus.AWAITING_DECISION:
        await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='x', idempotency_key='k')
        )
        await coordinator.finish(run.run_id, status=status, worker_id='worker-a')

    # Act
    with pytest.raises(InvalidCommandError) as caught:
        await RequestSteerUseCase(runs=coordinator, queue=queue).execute(
            RequestSteerCommand(user_id=_USER, run_id=run.run_id)
        )

    # Assert
    assert caught.value.details['reason'] == reason


async def test_enqueue_logs_message_without_text(caplog: pytest.LogCaptureFixture) -> None:
    """Постановка пишет INFO с идентификаторами, но без текста сообщения."""
    # Arrange
    coordinator, _queue, use_case, _ = _stack()
    run = await _running(coordinator)

    # Act
    with caplog.at_level(logging.INFO, logger='src.application.runs.queue'):
        message = await use_case.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='секретный текст', idempotency_key='k')
        )

    # Assert
    records = [item for item in caplog.records if item.getMessage() == 'очередь: сообщение поставлено']
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].__dict__['run_id'] == run.run_id
    assert records[0].__dict__['message_id'] == message.message_id
    assert 'секретный текст' not in caplog.text
