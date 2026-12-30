"""PostgreSQL: приоритет, квоты и aging claim-очереди фоновых задач."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.infrastructure.persistence import PostgresRunEventStore, PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски namespace (входы уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.runs WHERE run_id LIKE %s', (ns.like,))
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _insert_run(
    pool: AsyncConnectionPool[Any],
    *,
    run_id: str,
    user_id: str,
    execution_class: str = 'interactive',
    status: RunStatus = RunStatus.ACCEPTED,
    created_at: datetime = _NOW,
    with_input: bool = True,
    resume_payload: dict[str, Any] | None = None,
) -> None:
    """Вставить запуск (и вход) напрямую, чтобы зафиксировать класс и время."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO app.runs
                (run_id, conversation_id, thread_id, user_id, agent_id, status,
                 execution_class, resume_payload, created_at, updated_at)
            VALUES (%s, %s, %s, %s, 'agent', %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                f'conv-{run_id}',
                f'conv-{run_id}',
                user_id,
                status.value,
                execution_class,
                Jsonb(resume_payload) if resume_payload is not None else None,
                created_at,
                created_at,
            ),
        )
        if with_input and status is RunStatus.ACCEPTED and resume_payload is None:
            await cur.execute(
                'INSERT INTO app.run_inputs (run_id, prompt, created_at) VALUES (%s, %s, %s)',
                (run_id, 'вход', created_at),
            )


def test_postgres_claim_priority_aging_and_background_quota(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """SQL-очередь повторяет приоритеты, aging и лимит фоновых кандидатов."""
    ns = run_namespace
    prefix = f'it-{ns.token}'
    ids = {
        'hitl': ns.run('hitl'),
        'interactive': ns.run('interactive'),
        'followup': ns.run('followup'),
        'goal': ns.run('goal'),
        'aged': ns.run('aged'),
        'fresh': ns.run('fresh'),
        'late': ns.run('late'),
    }

    async def _scenario() -> tuple[list[str], list[str]]:
        pool = await pg_pool_factory(max_size=1)
        try:
            _register_cleanup(cleanup_registry, ns)
            await _insert_run(
                pool,
                run_id=ids['hitl'],
                user_id=ns.user('hitl'),
                created_at=_NOW - timedelta(minutes=10),
                with_input=False,
                resume_payload={'decisions': [{'type': 'approve'}]},
            )
            await _insert_run(
                pool,
                run_id=ids['aged'],
                user_id=ns.user('aged'),
                execution_class='subagent',
                created_at=_NOW - timedelta(seconds=121),
            )
            await _insert_run(
                pool,
                run_id=ids['interactive'],
                user_id=ns.user('interactive'),
                created_at=_NOW - timedelta(seconds=60),
            )
            await _insert_run(
                pool,
                run_id=ids['followup'],
                user_id=ns.user('followup'),
                execution_class='subagent_followup',
                created_at=_NOW - timedelta(seconds=50),
            )
            await _insert_run(
                pool,
                run_id=ids['goal'],
                user_id=ns.user('goal'),
                execution_class='goal',
                created_at=_NOW - timedelta(seconds=40),
            )
            await _insert_run(
                pool,
                run_id=ids['fresh'],
                user_id=ns.user('fresh'),
                execution_class='subagent',
                created_at=_NOW - timedelta(seconds=30),
            )
            await _insert_run(
                pool,
                run_id=ids['late'],
                user_id=ns.user('late'),
                execution_class='subagent',
                created_at=_NOW - timedelta(seconds=20),
            )
            repo = PostgresRunRepository(pool=pool)
            listed = [
                run_id
                for run_id in await repo.list_claimable(
                    now=_NOW,
                    limit=10,
                    max_active_per_user=5,
                    max_running_subagent=2,
                    background_age_boost_after_sec=120,
                )
                if run_id.startswith(prefix)
            ]
            prefer_foreground = [
                run_id
                for run_id in await repo.list_claimable(
                    now=_NOW,
                    limit=10,
                    max_active_per_user=5,
                    max_running_subagent=2,
                    background_age_boost_after_sec=120,
                    prefer_foreground=True,
                )
                if run_id.startswith(prefix)
            ]
            return listed, prefer_foreground
        finally:
            await pool.close()

    listed, prefer_foreground = selector_run(_scenario())

    # Фоновая квота 2: aged + fresh, `late` остаётся за пределами выборки.
    assert listed[:5] == [ids['hitl'], ids['aged'], ids['interactive'], ids['followup'], ids['goal']]
    assert listed[5:] == [ids['fresh']]
    assert ids['late'] not in listed
    # Одному слоту фон не отдаётся, пока есть интерактивный кандидат.
    assert ids['aged'] not in prefer_foreground
    assert ids['interactive'] in prefer_foreground


def test_postgres_claim_quota_and_per_user_exclusion(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Фон не занимает per-user лимит, но упирается в глобальную квоту под lock'ом."""
    ns = run_namespace
    prefix = f'it-{ns.token}'

    async def _scenario() -> tuple[list[str], bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            _register_cleanup(cleanup_registry, ns)
            running_1 = ns.run('bg-running-1')
            running_2 = ns.run('bg-running-2')
            next_bg = ns.run('bg-next')
            interactive = ns.run('interactive')
            await _insert_run(
                pool,
                run_id=running_1,
                user_id=ns.user('a'),
                execution_class='subagent',
                status=RunStatus.RUNNING,
                with_input=False,
            )
            await _insert_run(
                pool,
                run_id=running_2,
                user_id=ns.user('b'),
                execution_class='subagent',
                status=RunStatus.RUNNING,
                with_input=False,
            )
            await _insert_run(pool, run_id=next_bg, user_id=ns.user('c'), execution_class='subagent')
            await _insert_run(pool, run_id=interactive, user_id=ns.user('a'), execution_class='interactive')
            repo = PostgresRunRepository(pool=pool)
            listed = [
                run_id
                for run_id in await repo.list_claimable(
                    now=_NOW,
                    limit=10,
                    max_active_per_user=1,
                    max_running_subagent=2,
                )
                if run_id.startswith(prefix)
            ]
            interactive_claim = await repo.claim(
                run_id=interactive,
                worker_id='worker-a',
                lease_seconds=30,
                now=_NOW,
                max_active_per_user=1,
                max_running_subagent=2,
            )
            blocked_bg = await repo.claim(
                run_id=next_bg,
                worker_id='worker-a',
                lease_seconds=30,
                now=_NOW,
                max_active_per_user=1,
                max_running_subagent=2,
            )
            await repo.transition(run_id=running_1, status=RunStatus.COMPLETED, now=_NOW)
            allowed_bg = await repo.claim(
                run_id=next_bg,
                worker_id='worker-a',
                lease_seconds=30,
                now=_NOW,
                max_active_per_user=1,
                max_running_subagent=2,
            )
            return (
                listed,
                interactive_claim is not None,
                blocked_bg is None,
                allowed_bg is not None,
            )
        finally:
            await pool.close()

    listed, interactive_ok, bg_blocked, bg_after_release = selector_run(_scenario())

    assert ns.run('interactive') in listed
    assert ns.run('bg-next') not in listed
    assert interactive_ok is True
    assert bg_blocked is True
    assert bg_after_release is True


def test_postgres_two_workers_do_not_exceed_background_quota(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Два независимых worker'а одновременно не превышают глобальную квоту фона."""
    ns = run_namespace

    async def _scenario() -> tuple[int, int]:
        first_pool = await pg_pool_factory(max_size=1)
        second_pool = await pg_pool_factory(max_size=1)
        try:
            _register_cleanup(cleanup_registry, ns)
            running = ns.run('bg-running')
            first = ns.run('bg-claim-1')
            second = ns.run('bg-claim-2')
            await _insert_run(
                first_pool,
                run_id=running,
                user_id=ns.user('running'),
                execution_class='subagent',
                status=RunStatus.RUNNING,
                with_input=False,
            )
            await _insert_run(first_pool, run_id=first, user_id=ns.user('one'), execution_class='subagent')
            await _insert_run(first_pool, run_id=second, user_id=ns.user('two'), execution_class='subagent')
            now = _NOW
            first_coordinator = RunCoordinator(
                runs=PostgresRunRepository(pool=first_pool),
                events=PostgresRunEventStore(pool=first_pool),
                clock=lambda: now,
            )
            second_coordinator = RunCoordinator(
                runs=PostgresRunRepository(pool=second_pool),
                events=PostgresRunEventStore(pool=second_pool),
                clock=lambda: now,
            )
            barrier = asyncio.Barrier(2)

            async def _claim(coordinator: RunCoordinator, run_id: str, worker: str) -> bool:
                await barrier.wait()
                return (
                    await coordinator.claim(
                        run_id,
                        worker_id=worker,
                        max_running_subagent=2,
                    )
                    is not None
                )

            results = await asyncio.gather(
                _claim(first_coordinator, first, 'worker-a'),
                _claim(second_coordinator, second, 'worker-b'),
            )
            async with first_pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT count(*) AS n FROM app.runs '
                    "WHERE run_id LIKE %s AND status = 'running' AND execution_class = 'subagent'",
                    (ns.like,),
                )
                row = await cur.fetchone()
            running_count = int(row['n']) if row is not None else -1
            return sum(1 for item in results if item), running_count
        finally:
            await first_pool.close()
            await second_pool.close()

    winners, running_count = selector_run(_scenario())

    assert winners == 1
    assert running_count == 2
