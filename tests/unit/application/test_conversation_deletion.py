"""Тесты удаления разговора владельцем (`DeleteConversationUseCase`).

Проверяется политика сценария, а не только SQL: чужой разговор не
подтверждается, активный запуск блокирует удаление, повтор и отсутствие
идентификатора дают успех, а tombstone не даёт восстановить удалённый чат.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
)

from src.application.conversations.deletion import DeleteConversationUseCase
from src.application.conversations.dto import (
    ConversationDeleteStatus,
    ConversationDeletionOutcome,
    ConversationRecord,
)
from src.application.errors import BusyError, InvalidCommandError, NotFoundError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.infrastructure.persistence import PostgresConversationRepository

_OWNER = 'user-a'
_STRANGER = 'user-b'
_NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


class _SpyConversations(InMemoryConversationRepository):
    """Хранилище, которое считает вызовы `delete`.

    Отдельный двойник вместо `Mock`: тесты проверяют и ранний отказ (адаптер не
    вызван), и гонку (адаптер вернул `active_run` уже после проверки).
    """

    def __init__(self) -> None:
        super().__init__()
        self.delete_calls: list[tuple[str, str]] = []
        self.forced_status: ConversationDeleteStatus | None = None

    async def delete(self, *, conversation_id: str, user_id: str, now: datetime) -> ConversationDeletionOutcome:
        """Записать вызов и, если задан, вернуть заранее выбранный статус."""
        self.delete_calls.append((conversation_id, user_id))
        if self.forced_status is not None:
            return ConversationDeletionOutcome(self.forced_status)
        return await super().delete(conversation_id=conversation_id, user_id=user_id, now=now)


def _stack() -> tuple[DeleteConversationUseCase, _SpyConversations, InMemoryRunRepository]:
    """Собрать сценарий поверх in-memory хранилищ с общим tombstone-контуром."""
    conversations = _SpyConversations()
    runs = InMemoryRunRepository(conversations=conversations)
    conversations.attach_runs(runs)
    use_case = DeleteConversationUseCase(conversations=conversations, runs=runs, clock=lambda: _NOW)
    return use_case, conversations, runs


async def _seed(conversations: _SpyConversations, *, conversation_id: str = 'conv-1', user_id: str = _OWNER) -> None:
    """Создать разговор владельца."""
    await conversations.upsert(
        ConversationRecord(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=conversation_id,
            agent_id='assistant',
            title='Первый ход',
        ),
        now=_NOW,
    )


async def _seed_run(runs: InMemoryRunRepository, *, conversation_id: str = 'conv-1', status: RunStatus) -> str:
    """Создать запуск разговора с указанным статусом."""
    record = await runs.create(
        _run_record(conversation_id=conversation_id, status=status),
    )
    return record.run_id


def _run_record(*, conversation_id: str = 'conv-1', status: RunStatus) -> RunRecord:
    """Собрать запись запуска для теста."""
    return RunRecord(
        run_id=f'run-{status.value}-{conversation_id}',
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=_OWNER,
        agent_id='assistant',
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _conversation_row() -> dict[str, Any]:
    """Строка `app.conversations`, которую вернёт фейковый курсор."""
    return {
        'conversation_id': 'conv-1',
        'user_id': _OWNER,
        'thread_id': 'conv-1',
        'agent_id': 'assistant',
        'title': 'Первый ход',
        'created_at': _NOW,
        'updated_at': _NOW,
    }


class _DeleteCursor:
    """Курсор, отвечающий на запросы `get`/`delete` живого разговора.

    Транзакционная семантика здесь не проверяется: тест фиксирует уровень лога
    на двух слоях одного удаления, а SQL-сценарий покрыт integration-тестами.
    """

    def __init__(self) -> None:
        self.last_sql = ''

    async def execute(self, sql: str, params: object = None) -> None:
        self.last_sql = sql

    async def fetchone(self) -> dict[str, Any] | None:
        if 'FROM app.deleted_conversations' in self.last_sql:
            return None
        if 'FOR UPDATE' in self.last_sql or 'deleted_at IS NULL' in self.last_sql:
            return _conversation_row()
        if 'status = ANY' in self.last_sql:
            return None
        return None

    async def fetchall(self) -> list[dict[str, Any]]:
        if 'SELECT thread_id FROM app.runs' in self.last_sql:
            return [{'thread_id': 'conv-1'}]
        return []

    async def __aenter__(self) -> _DeleteCursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _DeleteTransaction:
    """Пустая транзакция: `delete` открывает её контекстным менеджером."""

    async def __aenter__(self) -> _DeleteTransaction:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _DeleteConnection:
    """Соединение с одним курсором для сценария удаления."""

    def __init__(self) -> None:
        self.cursor_obj = _DeleteCursor()

    def cursor(self) -> _DeleteCursor:
        return self.cursor_obj

    def transaction(self) -> _DeleteTransaction:
        return _DeleteTransaction()


async def test_owner_hides_conversation_and_keeps_content_until_purge() -> None:
    """Владелец скрывает чат: содержимое остаётся до retention (неделя)."""
    use_case, conversations, runs = _stack()
    await _seed(conversations)
    run_id = await _seed_run(runs, status=RunStatus.COMPLETED)

    result = await use_case.execute(user_id=_OWNER, conversation_id='conv-1')

    assert result.deleted is True
    assert result.already_deleted is False
    assert result.status is ConversationDeleteStatus.DELETED
    assert result.runs_deleted == 0
    assert conversations.delete_calls == [('conv-1', _OWNER)]
    assert await conversations.get('conv-1') is None
    # Мягкое удаление: запуск и сообщения физически живы до purge, иначе
    # восстановление по запросу поддержки было бы невозможно.
    assert await runs.get(run_id) is not None


async def test_other_user_gets_not_found_without_side_effects() -> None:
    """Чужой разговор не подтверждаем: `NotFoundError`, адаптер не вызван."""
    use_case, conversations, _runs = _stack()
    await _seed(conversations)

    with pytest.raises(NotFoundError):
        await use_case.execute(user_id=_STRANGER, conversation_id='conv-1')

    assert conversations.delete_calls == []
    assert await conversations.get('conv-1') is not None


async def test_empty_identifiers_are_rejected() -> None:
    """Пустой разговор или владелец — команда не проходит валидацию."""
    use_case, conversations, _runs = _stack()

    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id=_OWNER, conversation_id='   ')
    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id=' ', conversation_id='conv-1')

    assert conversations.delete_calls == []


@pytest.mark.parametrize(
    'status',
    [RunStatus.ACCEPTED, RunStatus.RUNNING, RunStatus.AWAITING_DECISION],
)
async def test_active_run_blocks_deletion(status: RunStatus) -> None:
    """Активный запуск — `BusyError` с `run_id`, содержимое не тронуто."""
    use_case, conversations, runs = _stack()
    await _seed(conversations)
    run_id = await _seed_run(runs, status=status)

    with pytest.raises(BusyError) as error:
        await use_case.execute(user_id=_OWNER, conversation_id='conv-1')

    assert error.value.details.get('run_id') == run_id
    assert conversations.delete_calls == []
    assert await conversations.get('conv-1') is not None


async def test_repeated_deletion_is_success() -> None:
    """Повторное удаление — успех без второй мутации."""
    use_case, conversations, _runs = _stack()
    await _seed(conversations)

    first = await use_case.execute(user_id=_OWNER, conversation_id='conv-1')
    second = await use_case.execute(user_id=_OWNER, conversation_id='conv-1')

    assert first.deleted is True
    assert second.deleted is False
    assert second.already_deleted is True
    assert second.status is ConversationDeleteStatus.ALREADY_DELETED


async def test_absent_conversation_is_success() -> None:
    """Отсутствующий разговор — успех без раскрытия существования."""
    use_case, conversations, _runs = _stack()

    result = await use_case.execute(user_id=_OWNER, conversation_id='conv-unknown')

    assert result.deleted is False
    assert result.already_deleted is False
    assert result.status is ConversationDeleteStatus.ABSENT
    assert conversations.delete_calls == [('conv-unknown', _OWNER)]


async def test_active_run_detected_by_adapter_raises_busy() -> None:
    """Гонка: адаптер увидел активный запуск — это отказ, а не успех."""
    use_case, conversations, _runs = _stack()
    await _seed(conversations)
    conversations.forced_status = ConversationDeleteStatus.ACTIVE_RUN

    with pytest.raises(BusyError):
        await use_case.execute(user_id=_OWNER, conversation_id='conv-1')


async def test_tombstone_prevents_resurrection_by_late_write() -> None:
    """Запоздалая запись в удалённый разговор отклоняется, а не создаёт его.

    Сценарий «старая вкладка отправила ход после удаления»: без tombstone
    `upsert` создал бы разговор заново, и удалённый чат вернулся бы в список.
    """
    use_case, conversations, runs = _stack()
    await _seed(conversations)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)

    await use_case.execute(user_id=_OWNER, conversation_id='conv-1')

    with pytest.raises(NotFoundError):
        await conversations.upsert(
            ConversationRecord(conversation_id='conv-1', user_id=_OWNER, thread_id='conv-1'),
            now=_NOW,
        )
    with pytest.raises(NotFoundError):
        await runs.accept_with_input(run=_run_record(conversation_id='conv-1', status=RunStatus.ACCEPTED), prompt='hi')

    assert await conversations.get('conv-1') is None
    assert await runs.list_for_user(user_id=_OWNER) == ()


async def test_other_conversations_and_runs_stay_intact() -> None:
    """Удаление A скрывает только A; sentinel-данные B не меняются."""
    use_case, conversations, runs = _stack()
    await _seed(conversations, conversation_id='conv-a')
    await _seed(conversations, conversation_id='conv-b')
    run_a = await _seed_run(runs, conversation_id='conv-a', status=RunStatus.COMPLETED)
    run_b = await _seed_run(runs, conversation_id='conv-b', status=RunStatus.COMPLETED)

    await use_case.execute(user_id=_OWNER, conversation_id='conv-a')

    assert await conversations.get('conv-a') is None
    assert await conversations.get('conv-b') is not None
    # Запуск удалённого разговора тоже скрыт от пользовательских чтений списка,
    # но физически жив до purge; чужой запуск не тронут.
    assert await runs.get(run_a) is not None
    assert await runs.get(run_b) is not None


async def test_single_deletion_writes_one_info_record(caplog: pytest.LogCaptureFixture) -> None:
    """Хранилище не дублирует INFO: одно удаление даёт одну запись на границе use case."""
    # Arrange: реальный адаптер поверх фейкового соединения и in-memory run store.
    connection = _DeleteConnection()
    conversations = PostgresConversationRepository(pool=cast('Any', None), conn=cast('Any', connection))
    use_case = DeleteConversationUseCase(conversations=conversations, runs=InMemoryRunRepository(), clock=lambda: _NOW)

    # Act: одно удаление владельцем.
    with caplog.at_level(logging.INFO):
        result = await use_case.execute(user_id=_OWNER, conversation_id='conv-1')

    # Assert: INFO только у сценария, не у store; store пишет ту же деталь на DEBUG.
    assert result.deleted is True
    info_records = [record for record in caplog.records if record.levelno == logging.INFO]
    assert [record.getMessage() for record in info_records] == ['разговор удалён']
