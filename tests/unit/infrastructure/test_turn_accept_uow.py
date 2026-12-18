"""Транзакция приёма на in-memory двойниках: откат и успешная фиксация."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.runs.dto import RunRecord
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

if TYPE_CHECKING:
    from src.application.runs.ports import TurnAcceptContext

_NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
_CONVERSATION = 'conv-1'
_RUN = 'run-1'


async def _seed(tx: TurnAcceptContext) -> None:
    """Записать разговор, сообщение, запуск и вход в транзакции."""
    await tx.conversations.upsert(
        ConversationRecord(
            conversation_id=_CONVERSATION,
            user_id='usr_1',
            thread_id=_CONVERSATION,
            title='Первый вопрос',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await tx.conversations.append(
        MessageRecord(
            conversation_id=_CONVERSATION,
            message_id=f'{_RUN}:user',
            run_id=_RUN,
            role='user',
            content='Разбери задачу',
            created_at=_NOW,
        ),
        now=_NOW,
    )
    await tx.runs.accept_with_input(
        run=RunRecord(
            run_id=_RUN,
            conversation_id=_CONVERSATION,
            thread_id=_CONVERSATION,
            user_id='usr_1',
            agent_id='agent',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        prompt='Разбери задачу',
    )


async def _seed_then_raise(uow: InMemoryTurnAcceptUnitOfWork) -> None:
    """Записать всё и упасть: проверка отката."""
    async with uow.begin() as tx:
        await _seed(tx)
        raise RuntimeError('append failed')


async def test_inmemory_uow_rolls_back_run_input_conversation_and_message() -> None:
    """Исключение внутри транзакции восстанавливает все хранилища."""
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs)

    with pytest.raises(RuntimeError):
        await _seed_then_raise(uow)

    assert await conversations.get(_CONVERSATION) is None
    assert await conversations.list_messages(_CONVERSATION, limit=10) == ()
    assert await runs.get(_RUN) is None
    assert await runs.get_input(_RUN) is None


async def test_inmemory_uow_keeps_writes_on_success() -> None:
    """Успешный выход фиксирует разговор, сообщение, запуск и вход."""
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository()
    uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs)

    async with uow.begin() as tx:
        await _seed(tx)

    assert await conversations.get(_CONVERSATION) is not None
    assert len(await conversations.list_messages(_CONVERSATION, limit=10)) == 1
    assert await runs.get(_RUN) is not None
    assert await runs.get_input(_RUN) == 'Разбери задачу'
