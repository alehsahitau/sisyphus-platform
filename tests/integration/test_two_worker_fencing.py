"""Fencing двух worker'ов на живом PostgreSQL.

Проверяет то, что unit-тесты с фейками не доказывают: одновременный claim
выигрывает ровно один worker, перехват истёкшего lease увеличивает `attempt`,
а протухшая попытка не может ни дописать событие, ни финализировать запуск.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from psycopg import AsyncConnection

from src.application.errors import NotFoundError
from src.application.events import EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunLease
from src.infrastructure.persistence import PostgresRunEventStore, PostgresRunFinalizer, PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 11, 12, 12, 0, tzinfo=UTC)
_LEASE_SECONDS = 30.0


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить только объекты namespace после теста."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            await connection.execute('DELETE FROM app.runs WHERE run_id LIKE %s', (ns.like,))
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id LIKE %s', (ns.like,))
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _open(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
) -> tuple[AsyncConnectionPool[Any], RunCoordinator]:
    """Независимый пул и координатор с фиксированными часами."""
    pool = await pg_pool_factory(max_size=2)
    coordinator = RunCoordinator(
        runs=PostgresRunRepository(pool=pool),
        events=PostgresRunEventStore(pool=pool),
        clock=lambda: _NOW,
        lease_seconds=_LEASE_SECONDS,
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    return pool, coordinator


def _event(run_id: str, *, seq: int, suffix: str, kind: EventKind = EventKind.RUN_STATUS) -> RunEventRecord:
    """Событие запуска с уникальным event_id."""
    return RunEventRecord(
        run_id=run_id,
        seq=seq,
        event_id=f'{run_id}-{suffix}',
        kind=kind,
        payload={'status': 'running'},
    )


def test_two_workers_claim_once_and_stale_attempt_is_fenced(  # noqa: PLR0915 - линейный сценарий claim/takeover/финал
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    run_namespace: Any,
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Один claim, takeover attempt+1, stale event/final отклонены."""
    ns = run_namespace
    run_id = ns.run('fencing')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[int, int, str, int, bool]:
        pool_a, coord_a = await _open(pg_pool_factory)
        pool_b, coord_b = await _open(pg_pool_factory)
        try:
            await coord_a.accept(
                conversation_id=ns.conversation('fencing'),
                thread_id=ns.conversation('fencing'),
                user_id=ns.user('fencing'),
                agent_id='agent',
                run_id=run_id,
                prompt='fencing',
                fingerprint='fp-fencing',
            )
            barrier = asyncio.Barrier(2)

            async def _claim(coordinator: RunCoordinator, worker: str) -> Any:
                await barrier.wait()
                return await coordinator.claim(run_id, worker_id=worker)

            first, second = await asyncio.gather(
                _claim(coord_a, 'worker-a'),
                _claim(coord_b, 'worker-b'),
            )
            winner = first if first is not None else second
            assert winner is not None
            assert winner.attempt == 1
            assert (first is None) != (second is None)
            stale_worker = str(winner.leased_by)
            takeover_worker = 'worker-b' if stale_worker == 'worker-a' else 'worker-a'

            async with pool_a.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'UPDATE app.runs SET lease_expires_at = %s WHERE run_id = %s',
                    (_NOW - timedelta(seconds=1), run_id),
                )

            current = await coord_a.claim(run_id, worker_id=takeover_worker)
            assert current is not None
            assert current.leased_by == takeover_worker
            assert current.attempt == winner.attempt + 1
            assert await coord_a.heartbeat(run_id, worker_id=stale_worker, attempt=winner.attempt) is False
            assert await coord_b.heartbeat(run_id, worker_id=current.leased_by, attempt=current.attempt) is True

            stale_event = _event(run_id, seq=current.last_seq + 1, suffix='stale')
            rejected = await coord_a.record(
                stale_event,
                lease=RunLease(run_id=run_id, worker_id=stale_worker, attempt=winner.attempt),
            )
            assert rejected == -1

            with pytest.raises(NotFoundError):
                await coord_a.finalize(
                    run_id,
                    status=RunStatus.COMPLETED,
                    event=_event(run_id, seq=current.last_seq + 1, suffix='stale-final', kind=EventKind.RUN_TERMINAL),
                    worker_id=stale_worker,
                    attempt=winner.attempt,
                )

            final = await coord_b.finalize(
                run_id,
                status=RunStatus.COMPLETED,
                event=_event(run_id, seq=current.last_seq + 1, suffix='final', kind=EventKind.RUN_TERMINAL),
                worker_id=current.leased_by,
                attempt=current.attempt,
            )
            assert final.status is RunStatus.COMPLETED

            async with pool_a.connection() as conn, conn.cursor() as cur:
                await cur.execute('SELECT status, attempt, leased_by FROM app.runs WHERE run_id = %s', (run_id,))
                row = await cur.fetchone()
                await cur.execute(
                    'SELECT count(*) AS n FROM app.run_events WHERE run_id = %s AND kind = %s',
                    (run_id, EventKind.RUN_TERMINAL.value),
                )
                terminals = await cur.fetchone()
                await cur.execute(
                    'SELECT seq, event_id FROM app.run_events WHERE run_id = %s AND kind = %s',
                    (run_id, EventKind.RUN_TERMINAL.value),
                )
                terminal_event = await cur.fetchone()
                await cur.execute(
                    'SELECT count(*) AS n FROM app.run_events WHERE run_id = %s AND event_id = %s',
                    (run_id, stale_event.event_id),
                )
                stale_rows = await cur.fetchone()
                await cur.execute('SELECT last_seq FROM app.runs WHERE run_id = %s', (run_id,))
                last_seq = await cur.fetchone()
            assert terminal_event is not None
            assert terminal_event['event_id'] == f'{run_id}-final'
            assert int(last_seq['last_seq']) >= int(terminal_event['seq'])
            return (
                int(row['attempt']),
                int(terminals['n']),
                str(row['status']),
                int(stale_rows['n']),
                row['leased_by'] is None,
            )
        finally:
            await pool_a.close()
            await pool_b.close()

    attempt, terminals, status, stale_rows, lease_released = selector_run(_scenario())

    assert attempt == 2
    assert terminals == 1
    assert status == RunStatus.COMPLETED.value
    assert stale_rows == 0
    assert lease_released is True
