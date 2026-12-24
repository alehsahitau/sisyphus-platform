"""Контракт SQL и маппинга веток разговоров в PostgreSQL-адаптерах."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from src.application.conversations.dto import ConversationForkRecord, ConversationForkView
from src.application.errors import IdempotencyConflictError
from src.infrastructure.persistence.conversations.fork_store_postgres import select_fork_view
from src.infrastructure.persistence.conversations.history_store_postgres import PostgresConversationRepository

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
_ROW = {
    'conversation_id': 'fork-1',
    'source_conversation_id': 'conv-source',
    'source_run_id': 'run-source',
    'source_title': 'Исходный',
    'source_excerpt': 'Ответ',
    'context_messages': [{'role': 'user', 'content': 'Вопрос'}, {'role': 'assistant', 'content': 'Ответ'}],
    'idempotency_key': 'fork-key',
    'run_id': 'run-fork',
    'created_at': _NOW,
}


class _Cursor:
    """Курсор с заранее заданными строками и журналом SQL/параметров."""

    def __init__(self, rows: list[dict[str, Any] | None] | None = None) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._rows = list(rows or [])

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> dict[str, Any] | None:
        return self._rows.pop(0) if self._rows else None

    async def fetchall(self) -> list[dict[str, Any]]:
        return []


class _Transaction:
    async def __aenter__(self) -> _Transaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Transaction:
        return _Transaction()

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def _repository(cursor: _Cursor) -> PostgresConversationRepository:
    return PostgresConversationRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]


async def test_fork_repository_reads_and_maps_record() -> None:
    """`get_fork`/`get_fork_by_idempotency` читают таблицу и разбирают JSON-контекст."""
    cursor = _Cursor(rows=[_ROW, {**_ROW, 'context_messages': '[{"role": "user", "content": "Q"}]'}])
    repo = _repository(cursor)

    fork = await repo.get_fork('fork-1')
    by_key = await repo.get_fork_by_idempotency(source_conversation_id='conv-source', idempotency_key='fork-key')

    assert fork == ConversationForkRecord(
        conversation_id='fork-1',
        source_conversation_id='conv-source',
        source_run_id='run-source',
        source_title='Исходный',
        source_excerpt='Ответ',
        context_messages=(('user', 'Вопрос'), ('assistant', 'Ответ')),
        idempotency_key='fork-key',
        run_id='run-fork',
        created_at=_NOW,
    )
    assert by_key is not None
    assert by_key.context_messages == (('user', 'Q'),)
    first_sql, first_params = cursor.queries[0]
    assert 'FROM app.conversation_forks WHERE conversation_id = %s' in first_sql
    assert first_params == ('fork-1',)
    second_sql, second_params = cursor.queries[1]
    assert 'WHERE source_conversation_id = %s AND idempotency_key = %s' in second_sql
    assert second_params == ('conv-source', 'fork-key')


async def test_fork_repository_create_persists_jsonb_and_rejects_conflict() -> None:
    """`create_fork` пишет JSONB-массив пар и отклоняет занятый ключ идемпотентности."""
    cursor = _Cursor(rows=[_ROW])
    repo = _repository(cursor)
    fork = ConversationForkRecord(
        conversation_id='fork-1',
        source_conversation_id='conv-source',
        source_run_id='run-source',
        source_title='Исходный',
        source_excerpt='Ответ',
        context_messages=(('user', 'Вопрос'), ('assistant', 'Ответ')),
        idempotency_key='fork-key',
        run_id='run-fork',
    )

    created = await repo.create_fork(fork, now=_NOW)

    sql, params = cursor.queries[0]
    assert 'INSERT INTO app.conversation_forks' in sql
    assert 'ON CONFLICT (source_conversation_id, idempotency_key)' in sql
    assert 'WHERE idempotency_key IS NOT NULL' in sql
    assert isinstance(params[5], Jsonb)
    assert params[5].obj == [{'role': 'user', 'content': 'Вопрос'}, {'role': 'assistant', 'content': 'Ответ'}]
    assert params[6] == 'fork-key'
    assert params[8] == _NOW
    assert created.created_at == _NOW
    assert created.context_messages == (('user', 'Вопрос'), ('assistant', 'Ответ'))

    conflict_cursor = _Cursor(rows=[None])
    conflict_repo = _repository(conflict_cursor)
    with pytest.raises(IdempotencyConflictError):
        await conflict_repo.create_fork(fork, now=_NOW)


async def test_fork_repository_lock_uses_transaction_advisory_lock() -> None:
    """Сериализация ветвления — transaction-level advisory lock по паре источник+ключ."""
    cursor = _Cursor()
    repo = _repository(cursor)

    await repo.lock_fork_idempotency(source_conversation_id='conv-source', idempotency_key='fork-key')

    sql, params = cursor.queries[0]
    assert 'pg_advisory_xact_lock' in sql
    assert params == ('conversation_fork:["conv-source","fork-key"]',)


async def test_list_messages_up_to_returns_all_rows_without_limit() -> None:
    """Снимок ветки читает весь срез до cutoff без пагинационного LIMIT."""
    cursor = _Cursor()
    repo = _repository(cursor)

    await repo.list_messages_up_to('conv-source', max_seq=4)

    sql, params = cursor.queries[0]
    assert 'WHERE conversation_id = %s AND seq <= %s' in sql
    assert 'ORDER BY seq ASC' in sql
    assert 'LIMIT' not in sql
    assert params == ('conv-source', 4)


async def test_select_fork_view_reads_only_safe_summary_fields() -> None:
    """Read-модель выбирает сводку ветки без идентификаторов источника."""
    executed: list[tuple[str, Any]] = []

    class _ReadCursor:
        async def fetchone(self) -> dict[str, Any]:
            return {'source_title': 'Исходный', 'source_excerpt': 'Ответ', 'message_count': 2, 'created_at': _NOW}

    class _ReadConnection:
        async def execute(self, sql: str, params: Any = None) -> _ReadCursor:
            executed.append((sql, params))
            return _ReadCursor()

    connection = _ReadConnection()

    view = await select_fork_view(connection, 'fork-1')  # ty: ignore[invalid-argument-type]

    assert view == ConversationForkView(
        source_title='Исходный',
        source_excerpt='Ответ',
        message_count=2,
        created_at=_NOW,
    )
    sql, params = executed[0]
    assert 'FROM app.conversation_forks' in sql
    assert 'jsonb_array_length(context_messages)' in sql
    assert 'source_conversation_id' not in sql
    assert params == ('fork-1',)
