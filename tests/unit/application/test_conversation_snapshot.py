# mypy: disable-error-code="no-untyped-def,arg-type"
"""Тесты согласованного открытия разговора (`GetConversationSnapshotQuery`).

Запрос валидирует пагинацию до обращения к read-модели и маппит недоступный
разговор в единый `NotFoundError`; сборку частей снимка проверяет адаптер.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.read_models import ConversationSnapshot
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.errors import InvalidCommandError, NotFoundError


def _snapshot() -> ConversationSnapshot:
    """Минимальный снимок с одной страницей истории."""
    conversation = ConversationRecord(
        conversation_id='c-1',
        user_id='u-1',
        thread_id='c-1',
        title='Разговор',
        created_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        updated_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
    )
    message = MessageRecord(
        conversation_id='c-1',
        message_id='m-1',
        run_id='r-1',
        role='user',
        content='Привет',
        seq=1,
        created_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
    )
    return ConversationSnapshot(
        conversation=conversation,
        messages=(message,),
        has_more_messages=False,
        next_before_seq=None,
        message_seq=1,
        active_run=None,
        latest_run=None,
        events=(),
        next_seq=-1,
        pending_proposals=(),
        queue_count=0,
    )


class _FakeReadModel:
    """Read-модель, возвращающая заданный снимок или `None`."""

    def __init__(self, snapshot: ConversationSnapshot | None) -> None:
        self._snapshot = snapshot
        self.calls: list[dict[str, object]] = []

    async def read_snapshot(self, **kwargs: object) -> ConversationSnapshot | None:
        self.calls.append(kwargs)
        return self._snapshot


@pytest.mark.parametrize(
    ('message_limit', 'event_limit', 'after_seq'),
    [(0, 200, -1), (201, 200, -1), (50, -1, -1), (50, 1001, -1), (50, 200, -2)],
)
async def test_snapshot_validates_limits_and_cursor(
    message_limit: int,
    event_limit: int,
    after_seq: int,
) -> None:
    """Выход за диапазоны `message_limit`/`event_limit`/`after_seq` — 422."""
    query = GetConversationSnapshotQuery(read_model=_FakeReadModel(_snapshot()))

    with pytest.raises(InvalidCommandError) as exc_info:
        await query.execute(
            conversation_id='c-1',
            actor_user_id='u-1',
            message_limit=message_limit,
            event_limit=event_limit,
            after_seq=after_seq,
        )

    assert exc_info.value.code == 'invalid_command'
    assert exc_info.value.details.get('reason') == 'invalid_pagination'


async def test_snapshot_unknown_foreign_tombstone_raise_not_found() -> None:
    """Недоступный разговор (чужой/tombstone/нет) — единый `NotFoundError`."""
    query = GetConversationSnapshotQuery(read_model=_FakeReadModel(None))

    with pytest.raises(NotFoundError):
        await query.execute(conversation_id='c-x', actor_user_id='u-1')


async def test_snapshot_returns_read_model_payload() -> None:
    """Запрос отдаёт снимок read-модели и передаёт параметры пагинации."""
    read_model = _FakeReadModel(_snapshot())
    query = GetConversationSnapshotQuery(read_model=read_model)

    result = await query.execute(
        conversation_id='c-1',
        actor_user_id='u-1',
        message_limit=10,
        event_limit=20,
        after_seq=3,
    )

    assert result.messages[0].message_id == 'm-1'
    assert result.message_seq == 1
    assert read_model.calls[0]['message_limit'] == 10
    assert read_model.calls[0]['event_limit'] == 20
    assert read_model.calls[0]['after_seq'] == 3
