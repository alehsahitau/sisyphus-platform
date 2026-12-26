# ty: ignore[invalid-argument-type]
"""Тесты read-модели поиска разговоров по названию.

PostgreSQL-адаптер проверяется по SQL-контракту на фейковом пуле (owner-scoped
`WHERE`, `deleted_at`, `ILIKE ... ESCAPE`, порядок и лимит); in-memory двойник —
на семантике выдачи: чужой/удалённый не видны, `chat` и `research` входят,
подстрока и экранированные `%`/`_` ищутся буквально.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from src.application.conversations.dto import ConversationRecord
from src.application.conversations.search import SessionSearchService
from src.infrastructure.persistence.conversations.conversation_read_model_postgres import (
    PostgresConversationReadModel,
)
from tests.support.storage import (
    InMemoryConversationReadModel,
    InMemoryConversationRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


class _RowsCursor:
    """Курсор, возвращающий заранее заданные строки."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def fetchall(self) -> list[dict[str, Any]]:
        return self._rows


class _RecordingConnection:
    """Соединение, запоминающее SQL и параметры запроса."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.commands: list[tuple[str, tuple[Any, ...] | None]] = []

    async def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> _RowsCursor:
        self.commands.append((sql, params))
        return _RowsCursor(self._rows)

    async def __aenter__(self) -> _RecordingConnection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _RecordingPool:
    """Пул с одним записывающим соединением."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.conn = _RecordingConnection(rows)

    def connection(self) -> _RecordingConnection:
        return self.conn


async def test_postgres_search_sql_is_owner_scoped_deleted_filtered_and_escaped() -> None:
    """SQL фильтрует владельца/tombstone/виды, применяет ESCAPE и возвращает хиты."""
    # Arrange
    rows = [
        {
            'conversation_id': 'conv-1',
            'title': 'Скидка 50% на курс',
            'updated_at': _NOW,
            'conversation_kind': 'research',
        }
    ]
    pool = _RecordingPool(rows)
    read_model = PostgresConversationReadModel(pool=pool)
    pattern = r'%50\%%'

    # Act
    hits = await read_model.search_conversations_by_title(user_id='u-1', title_pattern=pattern, limit=5)

    # Assert
    assert len(hits) == 1
    assert hits[0].conversation_id == 'conv-1'
    assert hits[0].title == 'Скидка 50% на курс'
    assert hits[0].updated_at == _NOW
    assert hits[0].conversation_kind == 'research'
    assert len(pool.conn.commands) == 1
    sql, params = pool.conn.commands[0]
    normalized = ' '.join(sql.split())
    assert 'c.user_id = %s' in normalized
    assert 'c.deleted_at IS NULL' in normalized
    assert "c.conversation_kind IN ('chat', 'research')" in normalized
    assert "c.title ILIKE %s ESCAPE '\\'" in normalized
    assert 'ORDER BY c.updated_at DESC, c.conversation_id DESC' in normalized
    assert 'LIMIT %s' in normalized
    assert params == ('u-1', pattern, 5)


def _read_model_with_seed(
    *,
    conversations: InMemoryConversationRepository,
) -> InMemoryConversationReadModel:
    """Собрать in-memory read-модель с минимальными портами."""
    runs = InMemoryRunRepository()
    proposals = InMemoryProposalRepository()
    events = InMemoryRunEventStore(runs=runs)
    queue = InMemoryRunMessageQueue()
    return InMemoryConversationReadModel(
        conversations=conversations,
        runs=runs,
        proposals=proposals,
        events=events,
        run_messages=queue,
    )


async def _seed(conversations: InMemoryConversationRepository) -> None:
    """Создать разговоры владельца A (chat/research/удалённый) и владельца B."""
    records = (
        ('a-chat', 'u-a', 'Отчёт backend', 'chat', _NOW),
        ('a-research', 'u-a', 'Исследование ОТЧЁТ', 'research', _NOW + timedelta(minutes=1)),
        ('a-deleted', 'u-a', 'Удалённый отчёт', 'chat', _NOW + timedelta(minutes=2)),
        ('b-chat', 'u-b', 'Отчёт чужого', 'chat', _NOW + timedelta(minutes=3)),
    )
    for conversation_id, user_id, title, kind, moment in records:
        await conversations.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id=user_id,
                thread_id=conversation_id,
                title=title,
                conversation_kind=kind,
                created_at=moment,
                updated_at=moment,
            ),
            now=moment,
        )
    await conversations.delete(conversation_id='a-deleted', user_id='u-a', now=_NOW)


async def test_in_memory_search_includes_chat_and_research_excludes_foreign_and_deleted() -> None:
    """A видит свои chat и research по подстроке; удалённый и чужой не попадают."""
    # Arrange
    conversations = InMemoryConversationRepository()
    await _seed(conversations)
    read_model = _read_model_with_seed(conversations=conversations)
    service = SessionSearchService(read_model=read_model)

    # Act
    hits_a = await service.search(user_id='u-a', query='отчёт')
    hits_b = await service.search(user_id='u-b', query='отчёт')

    # Assert
    assert [(hit.conversation_id, hit.conversation_kind) for hit in hits_a] == [
        ('a-research', 'research'),
        ('a-chat', 'chat'),
    ]
    assert [hit.conversation_id for hit in hits_b] == ['b-chat']


async def test_in_memory_search_escapes_percent_and_underscore_literally() -> None:
    """Экранированные `%` и `_` ищутся как символы, а не как wildcard."""
    # Arrange
    conversations = InMemoryConversationRepository()
    for conversation_id, title in (
        ('percent-literal', 'Скидка 50% на курс'),
        ('percent-wildcard', 'Скидка 509 на курс'),
        ('underscore-literal', 'Маршрут a_b'),
        ('underscore-wildcard', 'Маршрут axb'),
    ):
        await conversations.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id='u-a',
                thread_id=conversation_id,
                title=title,
                created_at=_NOW,
                updated_at=_NOW,
            ),
            now=_NOW,
        )
    read_model = _read_model_with_seed(conversations=conversations)
    service = SessionSearchService(read_model=read_model)

    # Act
    percent_hits = await service.search(user_id='u-a', query='50%')
    underscore_hits = await service.search(user_id='u-a', query='a_b')

    # Assert
    assert [hit.conversation_id for hit in percent_hits] == ['percent-literal']
    assert [hit.conversation_id for hit in underscore_hits] == ['underscore-literal']
