"""Интеграционные тесты удаления разговора на живом PostgreSQL.

Проверяется фактическое поведение: удаление мягкое (чат скрыт, содержимое
живо), tombstone закрывает воскрешение, а через 7 дней retention физически
удаляет сообщения, запуски, журнал, предложения, ссылки и состояние графа.
Данные другого разговора при этом не меняются.

DSN берётся только из `SISYPHUS_TEST_DATABASE_URL`; имена объектов —
в namespace прогона, очистка удаляет лишь свой префикс.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import asyncpg
import pytest

from src.application.conversations.dto import ConversationDeleteStatus, ConversationRecord
from src.application.errors import ForbiddenError, NotFoundError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.infrastructure.persistence import PostgresConversationRepository
from src.infrastructure.persistence.runs.run_store_postgres import PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)

#: Таблицы, где строки принадлежат разговору напрямую или через запуск.
#: Третий элемент — как строится ключ: `conversation_id`, `run_id` или id предложения.
_CONVERSATION_TABLES: tuple[tuple[str, str, str], ...] = (
    ('app.messages', 'conversation_id', 'conversation'),
    ('app.conversation_shares', 'conversation_id', 'conversation'),
    ('app.message_feedback', 'conversation_id', 'conversation'),
    ('app.web_search_usage', 'conversation_id', 'conversation'),
    ('app.runs', 'conversation_id', 'conversation'),
    ('app.run_events', 'run_id', 'run'),
    ('app.run_inputs', 'run_id', 'run'),
    ('app.run_metrics', 'run_id', 'run'),
    ('app.operations', 'run_id', 'run'),
    ('app.proposals', 'run_id', 'run'),
    ('app.decisions', 'proposal_id', 'proposal'),
)

_GRAPH_TABLES: tuple[str, ...] = ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить строки текущего прогона во всех контурах (app и langgraph)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE conversation_id LIKE $1', ns.like)
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id LIKE $1', ns.like)
            await connection.execute('DELETE FROM app.deleted_conversations WHERE conversation_id LIKE $1', ns.like)
            for table in _GRAPH_TABLES:
                await connection.execute(f'DELETE FROM langgraph.{table} WHERE thread_id LIKE $1', ns.like)  # noqa: S608 - имя таблицы из статического кортежа
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed(
    pool: AsyncConnectionPool[Any],
    *,
    conversation_id: str,
    user_id: str,
    run_id: str,
    status: str = RunStatus.COMPLETED.value,
) -> None:
    """Создать разговор со всеми видами дочерних строк и графовым состоянием."""
    async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title) '
            'VALUES (%s, %s, %s, %s, %s)',
            (conversation_id, user_id, conversation_id, 'assistant', 'Ход'),
        )
        await cur.execute(
            'INSERT INTO app.messages (conversation_id, message_id, run_id, role, content) '
            "VALUES (%s, %s, %s, 'user', %s), (%s, %s, %s, 'assistant', %s)",
            (
                conversation_id,
                f'{run_id}-user',
                run_id,
                'Вопрос',
                conversation_id,
                f'{run_id}-assistant',
                run_id,
                'Ответ',
            ),
        )
        await cur.execute(
            'INSERT INTO app.conversation_shares (share_id, conversation_id, owner_user_id, token_hash) '
            'VALUES (%s, %s, %s, %s)',
            (f'{conversation_id}-share', conversation_id, user_id, f'hash-{conversation_id}'),
        )
        await cur.execute(
            'INSERT INTO app.message_feedback (conversation_id, run_id, user_id, rating) VALUES (%s, %s, %s, 1)',
            (conversation_id, run_id, user_id),
        )
        await cur.execute(
            'INSERT INTO app.web_search_usage (conversation_id, user_id, search_calls) VALUES (%s, %s, 3)',
            (conversation_id, user_id),
        )
        await cur.execute(
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, created_at, updated_at) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
            (run_id, conversation_id, conversation_id, user_id, 'assistant', status, _NOW, _NOW),
        )
        await cur.execute(
            "INSERT INTO app.run_events (run_id, seq, event_id, kind, payload) VALUES (%s, 0, %s, 'run.terminal', %s)",
            (run_id, f'{run_id}-evt', '{"final_text": "Ответ"}'),
        )
        await cur.execute(
            'INSERT INTO app.run_inputs (run_id, prompt) VALUES (%s, %s)',
            (run_id, 'Вопрос'),
        )
        # Метрика пишется на терминале: CHECK не знает `running`.
        await cur.execute(
            'INSERT INTO app.run_metrics (run_id, agent_id, status) VALUES (%s, %s, %s)',
            (run_id, 'assistant', RunStatus.COMPLETED.value),
        )
        await cur.execute(
            'INSERT INTO app.operations (operation_id, run_id, tool_name, payload_hash, status) '
            "VALUES (%s, %s, 'propose_cv_patch', %s, 'committed')",
            (f'{run_id}-op', run_id, f'hash-{run_id}'),
        )
        await cur.execute(
            'INSERT INTO app.proposals ('
            'proposal_id, run_id, conversation_id, user_id, profile_id, section, before_text, after_text, '
            "base_version, proposal_hash, status) VALUES (%s, %s, %s, %s, %s, 'summary', 'Было', 'Стало', 1, %s, 'approved')",
            (f'{run_id}-prop', run_id, conversation_id, user_id, user_id, f'hash-{run_id}'),
        )
        await cur.execute(
            "INSERT INTO app.decisions (decision_id, proposal_id, actor_id, decision) VALUES (%s, %s, %s, 'approve')",
            (f'{run_id}-dec', f'{run_id}-prop', user_id),
        )
        await cur.execute(
            'INSERT INTO langgraph.checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata) '
            "VALUES (%s, '', %s, '{}'::jsonb, '{}'::jsonb)",
            (conversation_id, f'{run_id}-cp'),
        )
        await cur.execute(
            'INSERT INTO langgraph.checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) '
            "VALUES (%s, '', 'messages', %s, 'json', %s)",
            (conversation_id, f'{run_id}-cp', b'blob'),
        )
        await cur.execute(
            'INSERT INTO langgraph.checkpoint_writes ('
            'thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) '
            "VALUES (%s, '', %s, 'task', 0, 'messages', 'json', %s)",
            (conversation_id, f'{run_id}-cp', b'write'),
        )


async def _counts(pool: AsyncConnectionPool[Any], *, conversation_id: str, run_id: str) -> dict[str, int]:
    """Снять счётчики строк по всем таблицам контура, включая граф."""
    result: dict[str, int] = {}
    keys = {'conversation': conversation_id, 'run': run_id, 'proposal': f'{run_id}-prop'}
    async with pool.connection() as conn, conn.cursor() as cur:
        for table, column, kind in _CONVERSATION_TABLES:
            await cur.execute(f'SELECT COUNT(*) AS n FROM {table} WHERE {column} = %s', (keys[kind],))  # noqa: S608 - имена из статического кортежа
            row = await cur.fetchone()
            result[table] = int(row['n']) if row else 0
        for table in _GRAPH_TABLES:
            await cur.execute(f'SELECT COUNT(*) AS n FROM langgraph.{table} WHERE thread_id = %s', (conversation_id,))  # noqa: S608 - имя из статического кортежа
            row = await cur.fetchone()
            result[f'langgraph.{table}'] = int(row['n']) if row else 0
    return result


async def _tombstone(pool: AsyncConnectionPool[Any], *, conversation_id: str) -> dict[str, Any] | None:
    """Прочитать tombstone разговора либо `None`."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'SELECT conversation_id, user_id, deleted_at FROM app.deleted_conversations WHERE conversation_id = %s',
            (conversation_id,),
        )
        row = await cur.fetchone()
    return cast('dict[str, Any] | None', row)


def _repo(pool: AsyncConnectionPool[Any]) -> PostgresConversationRepository:
    """Репозиторий истории поверх тестового пула."""
    return PostgresConversationRepository(pool=pool)


def test_delete_hides_conversation_and_keeps_content_for_a_week(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Мягкое удаление: чат скрыт, содержимое живо, tombstone стоит, B не тронут."""
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    other = ns.user('b')
    conversation_a = ns.conversation('a')
    conversation_b = ns.conversation('b')
    run_a = ns.run('a')
    run_b = ns.run('b')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(pool, conversation_id=conversation_a, user_id=owner, run_id=run_a)
            await _seed(pool, conversation_id=conversation_b, user_id=other, run_id=run_b)
            _register_cleanup(cleanup_registry, ns)
            before_a = await _counts(pool, conversation_id=conversation_a, run_id=run_a)
            before_b = await _counts(pool, conversation_id=conversation_b, run_id=run_b)

            repo = _repo(pool)
            outcome = await repo.delete(conversation_id=conversation_a, user_id=owner, now=_NOW)

            assert outcome.status is ConversationDeleteStatus.DELETED
            assert outcome.runs_deleted == 0
            assert await repo.get(conversation_a) is None
            assert all(
                item.conversation_id != conversation_a for item in await repo.list_for_user(user_id=owner, limit=10)
            )
            # Содержимое физически на месте: неделя нужна для восстановления.
            assert await _counts(pool, conversation_id=conversation_a, run_id=run_a) == before_a
            assert await _counts(pool, conversation_id=conversation_b, run_id=run_b) == before_b
            marker = await _tombstone(pool, conversation_id=conversation_a)
            assert marker is not None
            assert marker['user_id'] == owner
        finally:
            await pool.close()

    selector_run(_scenario())


def test_purge_removes_content_after_seven_days(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Retention снимает содержимое через 7 дней, tombstone остаётся точкой отзыва."""
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    conversation = ns.conversation('a')
    run_id = ns.run('a')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            repo = _repo(pool)
            await repo.delete(conversation_id=conversation, user_id=owner, now=_NOW)

            async with pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
                await cur.execute(
                    "UPDATE app.conversations SET deleted_at = NOW() - INTERVAL '8 days' WHERE conversation_id = %s",
                    (conversation,),
                )
                await cur.execute("SELECT maintenance.purge_soft_deleted_conversations(INTERVAL '7 days', 100) AS n")
                row = await cur.fetchone()
            assert row is not None
            assert int(row['n']) == 1

            after = await _counts(pool, conversation_id=conversation, run_id=run_id)
            assert all(count == 0 for count in after.values()), after
            assert await repo.get(conversation) is None
            assert await _tombstone(pool, conversation_id=conversation) is not None
        finally:
            await pool.close()

    selector_run(_scenario())


def test_active_run_blocks_delete_without_mutation(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Активный запуск: `ACTIVE_RUN` и ни одной изменённой строки."""
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    conversation = ns.conversation('a')
    run_id = ns.run('a')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(
                pool,
                conversation_id=conversation,
                user_id=owner,
                run_id=run_id,
                status=RunStatus.RUNNING.value,
            )
            _register_cleanup(cleanup_registry, ns)
            before = await _counts(pool, conversation_id=conversation, run_id=run_id)

            outcome = await _repo(pool).delete(conversation_id=conversation, user_id=owner, now=_NOW)

            assert outcome.status is ConversationDeleteStatus.ACTIVE_RUN
            assert await _counts(pool, conversation_id=conversation, run_id=run_id) == before
            assert await _tombstone(pool, conversation_id=conversation) is None
        finally:
            await pool.close()

    selector_run(_scenario())


def test_foreign_owner_cannot_delete(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """B не удаляет разговор A: `ForbiddenError`, строки и tombstone не меняются."""
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    stranger = ns.user('b')
    conversation = ns.conversation('a')
    run_id = ns.run('a')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            before = await _counts(pool, conversation_id=conversation, run_id=run_id)

            with pytest.raises(ForbiddenError):
                await _repo(pool).delete(conversation_id=conversation, user_id=stranger, now=_NOW)

            assert await _counts(pool, conversation_id=conversation, run_id=run_id) == before
            assert await _tombstone(pool, conversation_id=conversation) is None
        finally:
            await pool.close()

    selector_run(_scenario())


def test_repeat_delete_is_idempotent(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Повтор не меняет `deleted_at` и возвращает `ALREADY_DELETED`."""
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    conversation = ns.conversation('a')
    run_id = ns.run('a')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            first = await _repo(pool).delete(conversation_id=conversation, user_id=owner, now=_NOW)
            marker = await _tombstone(pool, conversation_id=conversation)

            second = await _repo(pool).delete(conversation_id=conversation, user_id=owner, now=_NOW)

            assert first.status is ConversationDeleteStatus.DELETED
            assert second.status is ConversationDeleteStatus.ALREADY_DELETED
            assert await _tombstone(pool, conversation_id=conversation) == marker
        finally:
            await pool.close()

    selector_run(_scenario())


def test_accept_with_input_rejects_deleted_conversation(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Запоздалый ход в удалённый разговор не создаёт запуск (tombstone)."""
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    conversation = ns.conversation('a')
    run_id = ns.run('a')
    late_run = ns.run('late')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            await _repo(pool).delete(conversation_id=conversation, user_id=owner, now=_NOW)
            runs = PostgresRunRepository(pool=pool)

            with pytest.raises(NotFoundError):
                await runs.accept_with_input(
                    run=RunRecord(
                        run_id=late_run,
                        conversation_id=conversation,
                        thread_id=conversation,
                        user_id=owner,
                        agent_id='assistant',
                        status=RunStatus.ACCEPTED,
                        created_at=_NOW,
                        updated_at=_NOW,
                    ),
                    prompt='поздний ход',
                )

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT COUNT(*) AS n FROM app.runs WHERE run_id = %s', (late_run,))
                row = await cur.fetchone()
            assert row is not None
            assert int(row['n']) == 0
        finally:
            await pool.close()

    selector_run(_scenario())


def test_concurrent_deletes_are_serialized(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
) -> None:
    """Два параллельных удаления: одно `DELETED`, второе `ALREADY_DELETED`.

    Независимые соединения и барьер: последовательный вызов не доказывает
    сериализацию advisory lock'ом.
    """
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    conversation = ns.conversation('a')
    run_id = ns.run('a')

    async def _scenario() -> tuple[ConversationDeleteStatus, ConversationDeleteStatus]:
        pool = await pg_pool_factory(max_size=4)
        try:
            await _seed(pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            barrier = asyncio.Barrier(2)

            async def _delete() -> ConversationDeleteStatus:
                await barrier.wait()
                outcome = await _repo(pool).delete(conversation_id=conversation, user_id=owner, now=_NOW)
                return outcome.status

            first, second = await asyncio.gather(_delete(), _delete())
            return first, second
        finally:
            await pool.close()

    statuses = asyncio.run(_scenario(), loop_factory=asyncio.SelectorEventLoop)

    assert sorted(status.value for status in statuses) == ['already_deleted', 'deleted']


def test_concurrent_upsert_and_delete_do_not_resurrect_conversation(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Запись истории и удаление разговора стартуют одновременно (два пула + барьер).

    Допустимы оба порядка: upsert успел раньше (его строка скрывается удалением)
    или удаление взяло lock первым (upsert получает `NotFoundError`). Живого
    разговора после сценария быть не должно: иначе история, записанная после
    удаления, воскрешает чат.
    """
    del test_dsn
    ns = run_namespace
    owner = ns.user('a')
    conversation = ns.conversation('a')
    run_id = ns.run('a')

    async def _scenario() -> tuple[ConversationDeleteStatus, str, bool, bool, bool]:
        upsert_pool = await pg_pool_factory(max_size=2)
        delete_pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(upsert_pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            barrier = asyncio.Barrier(2)
            record = ConversationRecord(
                conversation_id=conversation,
                user_id=owner,
                thread_id=conversation,
                agent_id='assistant',
                title='Второй ход',
            )

            async def _upsert() -> str:
                await barrier.wait()
                try:
                    await _repo(upsert_pool).upsert(record, now=_NOW)
                except NotFoundError:
                    return 'rejected'
                return 'upserted'

            async def _delete() -> ConversationDeleteStatus:
                await barrier.wait()
                outcome = await _repo(delete_pool).delete(conversation_id=conversation, user_id=owner, now=_NOW)
                return outcome.status

            upserted, status = await asyncio.gather(_upsert(), _delete())

            async with upsert_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT deleted_at FROM app.conversations WHERE conversation_id = %s',
                    (conversation,),
                )
                row = await cur.fetchone()
            assert row is not None, 'строка разговора исчезла: мягкое удаление её сохраняет'
            return (
                status,
                upserted,
                row['deleted_at'] is not None,
                await _repo(upsert_pool).get(conversation) is None,
                await _tombstone(upsert_pool, conversation_id=conversation) is not None,
            )
        finally:
            await upsert_pool.close()
            await delete_pool.close()

    status, upserted, soft_deleted, hidden, tombstoned = selector_run(_scenario())

    assert status is ConversationDeleteStatus.DELETED
    assert upserted in {'upserted', 'rejected'}
    assert soft_deleted is True
    assert hidden is True
    assert tombstoned is True


def test_upsert_and_delete_wait_for_the_same_user_lock(
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    run_namespace: Any,
    selector_run: Any,
) -> None:
    """Запись истории и удаление блокируются на общем advisory lock по владельцу.

    Детерминированная половина пары: пока чужой transaction держит lock, обе
    операции стоят; после освобождения upsert проходит раньше, а удаление
    скрывает разговор. Потеря lock'а в любой из сторон видна без гонки.
    """
    del test_dsn
    ns = run_namespace
    owner = ns.user('lock')
    conversation = ns.conversation('lock')
    run_id = ns.run('lock')

    async def _scenario() -> tuple[bool, bool, bool, bool]:
        holder_pool = await pg_pool_factory(max_size=2)
        subject_pool = await pg_pool_factory(max_size=2)
        try:
            await _seed(subject_pool, conversation_id=conversation, user_id=owner, run_id=run_id)
            _register_cleanup(cleanup_registry, ns)
            repository = _repo(subject_pool)
            record = ConversationRecord(
                conversation_id=conversation,
                user_id=owner,
                thread_id=conversation,
                agent_id='assistant',
                title='Поздний ход',
            )
            blocking: list[bool] = []

            async with holder_pool.connection() as conn:
                transaction = conn.transaction()
                await transaction.__aenter__()
                try:
                    await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (owner,))
                    upsert_task = asyncio.create_task(repository.upsert(record, now=_NOW))
                    done, _ = await asyncio.wait({upsert_task}, timeout=0.5)
                    blocking.append(not done)
                    delete_task = asyncio.create_task(
                        repository.delete(conversation_id=conversation, user_id=owner, now=_NOW)
                    )
                    delete_wait: set[asyncio.Task[Any]] = {delete_task}
                    done, _ = await asyncio.wait(delete_wait, timeout=0.5)
                    blocking.append(not done)
                finally:
                    await transaction.__aexit__(None, None, None)

            await asyncio.wait_for(upsert_task, timeout=10)
            status = (await asyncio.wait_for(delete_task, timeout=10)).status

            return (
                blocking[0],
                blocking[1],
                status is ConversationDeleteStatus.DELETED,
                await repository.get(conversation) is None,
            )
        finally:
            await holder_pool.close()
            await subject_pool.close()

    upsert_blocked, delete_blocked, deleted, hidden = selector_run(_scenario())

    assert upsert_blocked is True
    assert delete_blocked is True
    assert deleted is True
    assert hidden is True
