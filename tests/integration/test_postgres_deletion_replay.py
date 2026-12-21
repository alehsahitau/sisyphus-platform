"""Restore-сценарий: удалённый аккаунт не возвращается из бэкапа.

Сценарий воспроизводит восстановление копии, снятой до удаления: данные A
появляются снова, а tombstone в «восстановленной» БД отсутствует. Внешний
реестр удалений переживает restore, replay повторно удаляет A (app.*,
LangGraph, tombstone), sentinel-данные B остаются нетронутыми.

Тест требует явную тестовую БД (`SISYPHUS_TEST_DATABASE_URL`) и работает
только с namespace прогона.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import scripts.db.replay_deletions as replay
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.infrastructure.persistence import PostgresAccountData
from src.infrastructure.persistence.identity.deletion_ledger import FileDeletionLedger, read_deletion_records

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path
    from typing import LiteralString

    from psycopg import AsyncCursor


def _ids(ns: Any, tag: str) -> dict[str, str]:
    """Идентификаторы данных пользователя A или B внутри namespace."""
    return {
        'tag': tag,
        'user': ns.user(tag),
        'username': ns.name(f'username-{tag}'),
        'conversation': ns.conversation(tag),
        'thread': ns.conversation(tag),
        'run': ns.run(tag),
    }


async def _seed_user(cur: AsyncCursor[Any], ids: dict[str, str]) -> None:
    """Создать данные пользователя в `app.*` (имитация копии БД)."""
    await cur.execute(
        'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
        "VALUES (%s, %s, 'user', 'registered', 'x')",
        (ids['user'], ids['username']),
    )
    await cur.execute(
        'INSERT INTO app.goals (goal_id, user_id, conversation_id, agent_id, title, result_contract, status) '
        "VALUES (%s, %s, %s, 'assistant', %s, 'sentinel-contract', 'running')",
        (f'{ids["user"]}-goal', ids['user'], ids['conversation'], f'sentinel-{ids["tag"]}'),
    )
    await cur.execute(
        'INSERT INTO app.conversations (conversation_id, user_id, thread_id, title) VALUES (%s, %s, %s, %s)',
        (ids['conversation'], ids['user'], ids['thread'], f'sentinel-{ids["tag"]}'),
    )
    await cur.execute(
        "INSERT INTO app.messages (conversation_id, message_id, run_id, role, content) VALUES (%s, %s, %s, 'user', %s)",
        (ids['conversation'], f'{ids["conversation"]}-m0', ids['run'], f'sentinel-{ids["tag"]}'),
    )
    await cur.execute(
        'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, last_seq) '
        "VALUES (%s, %s, %s, %s, 'agent', 'completed', 0)",
        (ids['run'], ids['conversation'], ids['thread'], ids['user']),
    )


async def _seed_graph(cur: AsyncCursor[Any], ids: dict[str, str]) -> None:
    """Создать checkpoint и Store-профиль пользователя."""
    await cur.execute(
        'INSERT INTO langgraph.checkpoints (thread_id, checkpoint_ns, checkpoint_id, type, checkpoint) '
        "VALUES (%s, '', 'cp-1', 'json', '{}'::jsonb)",
        (ids['thread'],),
    )
    await cur.execute(
        "INSERT INTO langgraph.store (prefix, key, value) VALUES (%s, 'AGENTS.md', '{}'::jsonb)",
        (f'{ids["user"]}.profile',),
    )


async def _drop_tombstone(cur: AsyncCursor[Any], user_id: str) -> None:
    """Убрать tombstone: копия снята до удаления и его не содержит."""
    await cur.execute('DELETE FROM app.deleted_user_threads WHERE user_id = %s', (user_id,))
    await cur.execute('DELETE FROM app.deleted_users WHERE user_id = %s', (user_id,))


_APP_COUNTS: tuple[tuple[str, str], ...] = (
    ('users', 'SELECT count(*) AS n FROM app.users WHERE user_id = %s'),
    ('goals', 'SELECT count(*) AS n FROM app.goals WHERE user_id = %s'),
    ('conversations', 'SELECT count(*) AS n FROM app.conversations WHERE user_id = %s'),
    ('messages', 'SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s'),
    ('runs', 'SELECT count(*) AS n FROM app.runs WHERE user_id = %s'),
)
_GRAPH_COUNTS: tuple[tuple[str, str], ...] = (
    ('checkpoints', 'SELECT count(*) AS n FROM langgraph.checkpoints WHERE thread_id = %s'),
    ('store', 'SELECT count(*) AS n FROM langgraph.store WHERE prefix = %s'),
)


async def _counts(cur: AsyncCursor[Any], ids: dict[str, str]) -> dict[str, int]:
    """Снять счётчики app.*-строк пользователя."""
    result: dict[str, int] = {}
    for label, statement in _APP_COUNTS:
        param = ids['conversation'] if label == 'messages' else ids['user']
        await cur.execute(cast('LiteralString', statement), (param,))
        row = await cur.fetchone()
        result[label] = int(row['n']) if row is not None else -1
    return result


async def _graph_counts(cur: AsyncCursor[Any], ids: dict[str, str]) -> dict[str, int]:
    """Снять счётчики графовых строк пользователя."""
    result: dict[str, int] = {}
    for label, statement in _GRAPH_COUNTS:
        param = f'{ids["user"]}.profile' if label == 'store' else ids['thread']
        await cur.execute(cast('LiteralString', statement), (param,))
        row = await cur.fetchone()
        result[label] = int(row['n']) if row is not None else -1
    return result


async def _tombstones(cur: AsyncCursor[Any], user_id: str) -> int:
    """Число durable tombstone-строк пользователя."""
    await cur.execute('SELECT count(*) AS n FROM app.deleted_users WHERE user_id = %s', (user_id,))
    row = await cur.fetchone()
    return int(row['n']) if row is not None else -1


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить только объекты namespace прогона, включая tombstone и graph."""

    async def _cleanup() -> None:
        pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo=registry.dsn,
            min_size=1,
            max_size=1,
            open=False,
            kwargs={'autocommit': True},
        )
        await pool.open(wait=True)
        try:
            account = PostgresAccountData(pool=pool)
            for tag in ('a', 'b'):
                await account.delete_user_data(user_id=ns.user(tag))
            async with pool.connection() as conn, conn.cursor() as cur:
                threads = [ns.conversation('a'), ns.conversation('b')]
                for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
                    await cur.execute(
                        f'DELETE FROM langgraph.{table} WHERE thread_id = ANY(%s)',  # noqa: S608 - имя из статического кортежа
                        (threads,),
                    )
                await cur.execute('DELETE FROM langgraph.store WHERE starts_with(prefix, %s)', (ns.like,))
                for tag in ('a', 'b'):
                    await _drop_tombstone(cur, ns.user(tag))
        finally:
            await pool.close()

    registry.register(_cleanup)


def test_deleted_account_does_not_return_after_backup_restore_replay(  # noqa: PLR0915 - линейный restore-сценарий
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
    tmp_path: Path,
) -> None:
    """Replay внешнего реестра удаляет A после restore и сохраняет B."""
    ns = run_namespace
    a = _ids(ns, 'a')
    b = _ids(ns, 'b')
    ledger = FileDeletionLedger(directory=tmp_path)

    async def _delete_a_and_seed_b() -> None:
        pool = await pg_pool_factory(max_size=1)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await _seed_user(cur, a)
                await _seed_graph(cur, a)
                _register_cleanup(cleanup_registry, ns)
                await _seed_user(cur, b)
                await _seed_graph(cur, b)

            await DeleteAccountUseCase(
                account_data=PostgresAccountData(pool=pool),
                ledger=ledger,
            ).execute(user_id=a['user'], actor_user_id=a['user'])

            async with pool.connection() as conn, conn.cursor() as cur:
                a_counts = await _counts(cur, a)
                a_graph = await _graph_counts(cur, a)
                b_counts = await _counts(cur, b)
                b_graph = await _graph_counts(cur, b)
                a_tombstone = await _tombstones(cur, a['user'])
                b_tombstone = await _tombstones(cur, b['user'])
            assert all(value == 0 for value in a_counts.values()), a_counts
            assert all(value == 0 for value in a_graph.values()), a_graph
            assert all(value > 0 for value in b_counts.values()), b_counts
            assert all(value > 0 for value in b_graph.values()), b_graph
            assert a_tombstone == 1
            assert b_tombstone == 0
        finally:
            await pool.close()

    def _restore_backup_copy() -> None:
        """Вернуть состояние копии: данные A снова есть, старого tombstone нет."""

        async def _scenario() -> None:
            pool = await pg_pool_factory(max_size=1)
            try:
                async with pool.connection() as conn, conn.cursor() as cur:
                    await _drop_tombstone(cur, a['user'])
                    await _seed_user(cur, a)
                    await _seed_graph(cur, a)
                    restored = await _counts(cur, a)
                    restored_graph = await _graph_counts(cur, a)
                assert all(value > 0 for value in restored.values()), restored
                assert all(value > 0 for value in restored_graph.values()), restored_graph
            finally:
                await pool.close()

        selector_run(_scenario())

    def _verify_after_replay() -> None:
        async def _scenario() -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
            pool = await pg_pool_factory(max_size=1)
            try:
                async with pool.connection() as conn, conn.cursor() as cur:
                    a_counts = await _counts(cur, a)
                    a_graph = await _graph_counts(cur, a)
                    b_counts = await _counts(cur, b)
                    b_graph = await _graph_counts(cur, b)
                    a_tombstone = await _tombstones(cur, a['user'])
                    b_tombstone = await _tombstones(cur, b['user'])
                assert a_tombstone == 1, 'replay обязан записать tombstone и для отсутствующего пользователя'
                assert b_tombstone == 0
                return a_counts, a_graph, b_counts, b_graph
            finally:
                await pool.close()

        a_counts, a_graph, b_counts, b_graph = selector_run(_scenario())
        assert all(value == 0 for value in a_counts.values()), a_counts
        assert all(value == 0 for value in a_graph.values()), a_graph
        assert all(value > 0 for value in b_counts.values()), b_counts
        assert all(value > 0 for value in b_graph.values()), b_graph

    selector_run(_delete_a_and_seed_b())

    records = read_deletion_records(ledger.path)
    assert [record.user_id for record in records] == [a['user']]
    assert records[0].deleted_at.tzinfo is not None

    _restore_backup_copy()

    assert replay.main(['--dsn', test_dsn, '--ledger-dir', str(tmp_path)]) == 0
    _verify_after_replay()

    # Повторный replay идемпотентен: удалённого пользователя уже нет.
    assert replay.main(['--dsn', test_dsn, '--ledger-dir', str(tmp_path)]) == 0
    _verify_after_replay()


def test_replay_without_user_still_writes_tombstone(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
    tmp_path: Path,
) -> None:
    """Нет пользователя — не ошибка: tombstone фиксируется, replay идемпотентен."""
    ledger = FileDeletionLedger(directory=tmp_path)
    user_id = f'gone-{uuid4().hex[:12]}'

    async def _append() -> None:
        await ledger.append(user_id=user_id, deleted_at=datetime.now(tz=UTC))

    selector_run(_append())

    assert replay.main(['--dsn', test_dsn, '--ledger-dir', str(tmp_path)]) == 0

    async def _check() -> int:
        pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo=test_dsn,
            min_size=1,
            max_size=1,
            open=False,
            kwargs={'autocommit': True, 'row_factory': dict_row},
        )
        await pool.open(wait=True)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                try:
                    return await _tombstones(cur, user_id)
                finally:
                    await cur.execute('DELETE FROM app.deleted_users WHERE user_id = %s', (user_id,))
        finally:
            await pool.close()

    assert selector_run(_check()) == 1
