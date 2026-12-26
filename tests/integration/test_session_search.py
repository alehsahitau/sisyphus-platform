"""Интеграционные тесты поиска разговоров по названию на живом PostgreSQL.

Проверяют реальный SQL: owner-scoped ACL, исключение удалённых, включение
`chat` и `research`, регистронезависимую подстроку и буквальное экранирование
`%`/`_`. Без `SISYPHUS_TEST_DATABASE_URL` тесты пропускаются; в `--require-db`
skip = fail.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection

from src.application.conversations.dto import ConversationRecord
from src.application.conversations.search import SessionSearchService
from src.infrastructure.persistence import PostgresConversationReadModel, PostgresConversationRepository

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить разговоры и tombstones только текущего namespace."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.conversations WHERE conversation_id LIKE %s', (ns.like,))
                await cur.execute('DELETE FROM app.deleted_conversations WHERE conversation_id LIKE %s', (ns.like,))
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _upsert(
    repo: PostgresConversationRepository,
    *,
    conversation_id: str,
    user_id: str,
    title: str,
    moment: datetime,
    kind: str = 'chat',
) -> None:
    """Записать разговор с заданными заголовком, видом и временем обновления."""
    await repo.upsert(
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


def test_session_search_owner_scope_kinds_deleted_and_case_insensitive(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Владелец видит свои chat/research, но не удалённый и не чужой разговор."""
    ns = run_namespace
    owner = ns.user('owner')
    stranger = ns.user('stranger')
    chat_id = ns.conversation('chat')
    research_id = ns.conversation('research')
    deleted_id = ns.conversation('deleted')
    foreign_id = ns.conversation('foreign')

    async def _scenario() -> tuple[Any, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            repo = PostgresConversationRepository(pool=pool)
            await _upsert(
                repo,
                conversation_id=chat_id,
                user_id=owner,
                title='Отчёт backend',
                moment=_NOW,
            )
            _register_cleanup(cleanup_registry, ns)
            await _upsert(
                repo,
                conversation_id=research_id,
                user_id=owner,
                title='Исследование ОТЧЁТ',
                kind='research',
                moment=_NOW + timedelta(minutes=1),
            )
            await _upsert(
                repo,
                conversation_id=deleted_id,
                user_id=owner,
                title='Удалённый отчёт',
                moment=_NOW + timedelta(minutes=2),
            )
            await repo.delete(conversation_id=deleted_id, user_id=owner, now=_NOW + timedelta(minutes=3))
            await _upsert(
                repo,
                conversation_id=foreign_id,
                user_id=stranger,
                title='Отчёт чужого',
                moment=_NOW + timedelta(minutes=4),
            )
            service = SessionSearchService(read_model=PostgresConversationReadModel(pool=pool))
            owner_hits = await service.search(user_id=owner, query='отчёт', limit=5)
            stranger_hits = await service.search(user_id=stranger, query='отчёт', limit=5)
            return owner_hits, stranger_hits
        finally:
            await pool.close()

    owner_hits, stranger_hits = selector_run(_scenario())

    assert [(hit.conversation_id, hit.conversation_kind) for hit in owner_hits] == [
        (research_id, 'research'),
        (chat_id, 'chat'),
    ]
    assert [hit.title for hit in owner_hits] == ['Исследование ОТЧЁТ', 'Отчёт backend']
    assert [hit.conversation_id for hit in stranger_hits] == [foreign_id]


def test_session_search_wildcard_characters_are_literal_in_sql(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`%` и `_` из запроса не превращаются в SQL-wildcard."""
    ns = run_namespace
    owner = ns.user('wildcard')
    percent_literal = ns.conversation('percent-literal')
    percent_wildcard = ns.conversation('percent-wildcard')
    underscore_literal = ns.conversation('underscore-literal')
    underscore_wildcard = ns.conversation('underscore-wildcard')

    async def _scenario() -> tuple[list[str], list[str]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            repo = PostgresConversationRepository(pool=pool)
            await _upsert(
                repo,
                conversation_id=percent_literal,
                user_id=owner,
                title='Скидка 50% на курс',
                moment=_NOW,
            )
            _register_cleanup(cleanup_registry, ns)
            await _upsert(
                repo,
                conversation_id=percent_wildcard,
                user_id=owner,
                title='Скидка 509 на курс',
                moment=_NOW + timedelta(minutes=1),
            )
            await _upsert(
                repo,
                conversation_id=underscore_literal,
                user_id=owner,
                title='Маршрут a_b',
                moment=_NOW + timedelta(minutes=2),
            )
            await _upsert(
                repo,
                conversation_id=underscore_wildcard,
                user_id=owner,
                title='Маршрут axb',
                moment=_NOW + timedelta(minutes=3),
            )
            service = SessionSearchService(read_model=PostgresConversationReadModel(pool=pool))
            percent_hits = await service.search(user_id=owner, query='50%', limit=5)
            underscore_hits = await service.search(user_id=owner, query='a_b', limit=5)
            return [hit.conversation_id for hit in percent_hits], [hit.conversation_id for hit in underscore_hits]
        finally:
            await pool.close()

    percent_ids, underscore_ids = selector_run(_scenario())

    assert percent_ids == [percent_literal]
    assert underscore_ids == [underscore_literal]
