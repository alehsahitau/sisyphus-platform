"""Integration: tombstone удаления закрывает приём нового запуска.

Сценарий требует явной тестовой БД (`SISYPHUS_TEST_DATABASE_URL`); без неё
fixture `test_dsn` даёт skip с причиной. Проверяется точка отзыва: после
`delete_user_data` новый accept отклоняется, а thread-ids сохранены для sweep.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.errors import AccountDeletedError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.infrastructure.persistence import PostgresAccountData, PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


async def _cleanup_user(dsn: str, user_id: str) -> None:
    """Удалить только строки текущего namespace (tombstone, история, прогон)."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute('DELETE FROM app.deleted_user_threads WHERE user_id = $1', user_id)
        await connection.execute('DELETE FROM app.deleted_users WHERE user_id = $1', user_id)
        await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
        await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
    finally:
        await connection.close()


def test_accept_after_account_deletion_is_rejected(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """После точки отзыва приём нового запуска идёт типизированным отказом."""

    async def _scenario() -> None:
        pool = await pg_pool_factory()
        user_id = run_namespace.user('a')
        try:
            account = PostgresAccountData(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            thread_id = run_namespace.conversation('a')
            first = RunRecord(
                run_id=run_namespace.run('a'),
                conversation_id=run_namespace.conversation('a'),
                thread_id=thread_id,
                user_id=user_id,
                agent_id='assistant',
                status=RunStatus.ACCEPTED,
                created_at=_NOW,
                updated_at=_NOW,
            )
            await runs.accept_with_input(run=first, prompt='Разбери резюме')
            cleanup_registry.register(lambda: _cleanup_user(cleanup_registry.dsn, user_id))

            await account.delete_user_data(user_id=user_id)

            assert await account.is_user_deleted(user_id=user_id) is True
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT thread_id FROM app.deleted_user_threads WHERE user_id = %s',
                    (user_id,),
                )
                stored_threads = {str(row['thread_id']) for row in await cur.fetchall()}
            assert thread_id in stored_threads

            second = RunRecord(
                run_id=f'{run_namespace.run("a")}-{uuid4().hex[:8]}',
                conversation_id=run_namespace.conversation('a'),
                thread_id=thread_id,
                user_id=user_id,
                agent_id='assistant',
                status=RunStatus.ACCEPTED,
                created_at=_NOW,
                updated_at=_NOW,
            )
            with pytest.raises(AccountDeletedError):
                await runs.accept_with_input(run=second, prompt='Ещё запрос')

            assert await runs.get(second.run_id) is None
        finally:
            await pool.close()

    selector_run(_scenario())


def test_concurrent_accept_and_account_deletion_are_serialized(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Приём хода и удаление аккаунта стартуют одновременно (два пула + барьер).

    Допустимы оба порядка: приём успел раньше (его строки удаляются) или удаление
    взяло advisory lock первым (`AccountDeletedError`). Недопустим третий исход —
    запуск и его вход пережили точку отзыва: значит, lock в приёме или удалении
    перестал сериализовать эти транзакции.
    """

    async def _scenario() -> tuple[str, int, int, int, bool]:
        accept_pool = await pg_pool_factory(max_size=2)
        delete_pool = await pg_pool_factory(max_size=2)
        user_id = run_namespace.user('a')
        conversation_id = run_namespace.conversation('a')
        try:
            async with accept_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title) '
                    'VALUES (%s, %s, %s, %s, %s)',
                    (conversation_id, user_id, conversation_id, 'assistant', 'Ход'),
                )
            cleanup_registry.register(lambda: _cleanup_user(cleanup_registry.dsn, user_id))

            runs = PostgresRunRepository(pool=accept_pool)
            account = PostgresAccountData(pool=delete_pool)
            run = RunRecord(
                run_id=run_namespace.run('a'),
                conversation_id=conversation_id,
                thread_id=conversation_id,
                user_id=user_id,
                agent_id='assistant',
                status=RunStatus.ACCEPTED,
                created_at=_NOW,
                updated_at=_NOW,
            )
            barrier = asyncio.Barrier(2)

            async def _accept() -> str:
                await barrier.wait()
                try:
                    await runs.accept_with_input(run=run, prompt='Разбери резюме')
                except AccountDeletedError:
                    return 'rejected'
                return 'accepted'

            async def _delete() -> None:
                await barrier.wait()
                await account.delete_user_data(user_id=user_id)

            accepted, _ = await asyncio.gather(_accept(), _delete())

            async with accept_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT (SELECT COUNT(*) FROM app.runs WHERE user_id = %s) AS runs,'
                    '       (SELECT COUNT(*) FROM app.conversations WHERE user_id = %s) AS conversations,'
                    '       (SELECT COUNT(*) FROM app.run_inputs AS i'
                    '          LEFT JOIN app.runs AS r ON r.run_id = i.run_id'
                    '         WHERE i.run_id LIKE %s AND r.run_id IS NULL) AS orphan_inputs',
                    (user_id, user_id, run_namespace.like),
                )
                row = await cur.fetchone()
            assert row is not None
            return (
                accepted,
                int(row['runs']),
                int(row['conversations']),
                int(row['orphan_inputs']),
                await account.is_user_deleted(user_id=user_id),
            )
        finally:
            await accept_pool.close()
            await delete_pool.close()

    accepted, runs_left, conversations_left, orphan_inputs, tombstone = selector_run(_scenario())

    assert accepted in {'accepted', 'rejected'}
    assert (runs_left, conversations_left) == (0, 0)
    assert orphan_inputs == 0
    assert tombstone is True


def test_deletion_and_accept_wait_for_the_same_user_lock(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Обе операции блокируются на общем advisory lock по `user_id`.

    Детерминированная проверка сериализации: пока чужой transaction держит lock,
    ни удаление, ни приём не продвигаются, а после освобождения завершаются.
    Расхождение ключа или удаление lock'а из любой из сторон видно сразу, без
    надежды на удачное переплетение гонки.
    """

    async def _scenario() -> tuple[bool, bool, int]:
        holder_pool = await pg_pool_factory(max_size=2)
        subject_pool = await pg_pool_factory(max_size=2)
        user_id = run_namespace.user('lock')
        conversation_id = run_namespace.conversation('lock')
        try:
            account = PostgresAccountData(pool=subject_pool)
            runs = PostgresRunRepository(pool=subject_pool)
            cleanup_registry.register(lambda: _cleanup_user(cleanup_registry.dsn, user_id))
            blocking: list[bool] = []

            async with holder_pool.connection() as conn:
                transaction = conn.transaction()
                await transaction.__aenter__()
                try:
                    await conn.execute(
                        'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
                        (user_id,),
                    )
                    delete_task = asyncio.create_task(account.delete_user_data(user_id=user_id))
                    done, _ = await asyncio.wait({delete_task}, timeout=0.5)
                    blocking.append(not done)
                    accept_task = asyncio.create_task(
                        runs.accept_with_input(
                            run=RunRecord(
                                run_id=run_namespace.run('lock'),
                                conversation_id=conversation_id,
                                thread_id=conversation_id,
                                user_id=user_id,
                                agent_id='assistant',
                                status=RunStatus.ACCEPTED,
                                created_at=_NOW,
                                updated_at=_NOW,
                            ),
                            prompt='Разбери резюме',
                        )
                    )
                    accept_wait: set[asyncio.Task[Any]] = {accept_task}
                    done, _ = await asyncio.wait(accept_wait, timeout=0.5)
                    blocking.append(not done)
                finally:
                    await transaction.__aexit__(None, None, None)

            await asyncio.wait_for(delete_task, timeout=10)
            # После освобождения lock удаление успевает первым и оставляет tombstone:
            # приём, стоявший в очереди следом, обязан получить отказ.
            with pytest.raises(AccountDeletedError):
                await asyncio.wait_for(accept_task, timeout=10)

            async with subject_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT COUNT(*) AS n FROM app.runs WHERE user_id = %s', (user_id,))
                row = await cur.fetchone()
            assert row is not None
            return blocking[0], blocking[1], int(row['n'])
        finally:
            await holder_pool.close()
            await subject_pool.close()

    delete_blocked, accept_blocked, runs_left = selector_run(_scenario())

    assert delete_blocked is True
    assert accept_blocked is True
    assert runs_left == 0
