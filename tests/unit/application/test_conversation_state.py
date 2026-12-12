# mypy: disable-error-code="no-untyped-def,arg-type"
"""Тесты композитного состояния разговора для live-sync (`GetConversationStateQuery`).

Запрос только проверяет вход и маппит «нет разговора» в единый отказ: семантику
pending/queue собирает read-модель, поэтому здесь фиксируется контракт полей и
`NotFoundError` для tombstone/чужого/неизвестного.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.application.conversations.dto import ConversationState, RunRef
from src.application.conversations.state import GetConversationStateQuery
from src.application.errors import InvalidCommandError, NotFoundError
from src.application.events import RunStatus


class _FakeReadModel:
    """Read-модель с готовым ответом; `None` — разговор недоступен."""

    def __init__(self, state: ConversationState | None) -> None:
        self._state = state

    async def read_state(self, *, conversation_id: str, actor_user_id: str) -> ConversationState | None:
        return self._state


def _state(**overrides: object) -> ConversationState:
    """Собрать состояние с детерминированными значениями."""
    base = {
        'conversation_id': 'c-1',
        'message_seq': 12,
        'updated_at': datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        'deleted': False,
        'active_run': RunRef(run_id='r-1', status=RunStatus.AWAITING_DECISION),
        'latest_run': RunRef(run_id='r-1', status=RunStatus.AWAITING_DECISION),
        'pending_proposal_ids': ('p-1', 'p-2'),
        'queue_count': 1,
    }
    base.update(overrides)
    return ConversationState(**base)


async def test_state_reports_active_and_latest_run() -> None:
    """Успешный ответ содержит active и latest ссылки и позицию истории."""
    query = GetConversationStateQuery(read_model=_FakeReadModel(_state()))

    result = await query.execute(conversation_id='c-1', actor_user_id='u-1')

    assert result.active_run == RunRef(run_id='r-1', status=RunStatus.AWAITING_DECISION)
    assert result.latest_run == RunRef(run_id='r-1', status=RunStatus.AWAITING_DECISION)
    assert result.message_seq == 12
    assert result.pending_proposal_ids == ('p-1', 'p-2')
    assert result.queue_count == 1


async def test_state_latest_run_after_terminal() -> None:
    """После терминального запуска `active_run` пуст, но `latest_run` заполнен."""
    query = GetConversationStateQuery(
        read_model=_FakeReadModel(
            _state(
                active_run=None,
                latest_run=RunRef(run_id='r-9', status=RunStatus.COMPLETED),
                pending_proposal_ids=(),
                queue_count=0,
            )
        )
    )

    result = await query.execute(conversation_id='c-1', actor_user_id='u-1')

    assert result.active_run is None
    assert result.latest_run == RunRef(run_id='r-9', status=RunStatus.COMPLETED)


@pytest.mark.parametrize(('conversation_id', 'actor_user_id'), [('', 'u-1'), ('c-1', ''), ('   ', 'u-1')])
async def test_state_rejects_empty_identifiers(conversation_id: str, actor_user_id: str) -> None:
    """Пустые идентификаторы — `InvalidCommandError` до чтения."""
    query = GetConversationStateQuery(read_model=_FakeReadModel(_state()))

    with pytest.raises(InvalidCommandError):
        await query.execute(conversation_id=conversation_id, actor_user_id=actor_user_id)


async def test_state_unknown_foreign_tombstone_raise_not_found() -> None:
    """Неизвестный, чужой и tombstone неразличимы: единый `NotFoundError`."""
    query = GetConversationStateQuery(read_model=_FakeReadModel(None))

    with pytest.raises(NotFoundError) as exc_info:
        await query.execute(conversation_id='c-foreign', actor_user_id='u-1')

    assert exc_info.value.code == 'not_found'
