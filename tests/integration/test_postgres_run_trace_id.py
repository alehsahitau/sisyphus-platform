"""PostgreSQL: trace_id финализируется, COALESCE сохраняет его при resume."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
from psycopg.errors import CheckViolation

from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord
from src.infrastructure.observability.phoenix_annotations import RepositoryRunTraceLookup
from src.infrastructure.persistence import (
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_TRACE_ONE = '1' * 32


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить строки только текущего namespace."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE run_id LIKE $1 OR user_id LIKE $1', ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_finalize_persists_trace_id_and_preserves_on_resume(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Первый финал пишет trace_id, второй с `None` его не затирает."""
    ns = run_namespace
    prefix = ns.name('trace-')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[str | None, str | None, str | None]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            coordinator = RunCoordinator(
                runs=runs,
                events=events,
                clock=lambda: _NOW,
                finalizer=PostgresRunFinalizer(pool=pool),
            )
            run = await coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}run',
            )
            await coordinator.save_input(run_id=run.run_id, prompt='Запрос')
            claimed = await coordinator.claim(run.run_id, worker_id='worker-a')
            assert claimed is not None
            factory = EventFactory(run_id=run.run_id, conversation_id=f'{prefix}conv')
            pause_event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value})
            )
            paused = await coordinator.finalize(
                run.run_id,
                status=RunStatus.AWAITING_DECISION,
                event=pause_event,
                worker_id='worker-a',
                attempt=claimed.attempt,
                trace_id=_TRACE_ONE,
            )
            await coordinator.requeue(run.run_id, decisions=[])
            claimed_again = await coordinator.claim(run.run_id, worker_id='worker-a')
            assert claimed_again is not None
            terminal_event = RunEventRecord.from_envelope(
                factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})
            )
            finished = await coordinator.finalize(
                run.run_id,
                status=RunStatus.COMPLETED,
                event=terminal_event,
                worker_id='worker-a',
                attempt=claimed_again.attempt,
                trace_id=None,
            )
            looked_up = await RepositoryRunTraceLookup(runs=runs).get_trace_id(run.run_id)
            return paused.trace_id, finished.trace_id, looked_up
        finally:
            await pool.close()

    paused_trace, finished_trace, looked_up = selector_run(_scenario())

    assert paused_trace == _TRACE_ONE
    assert finished_trace == _TRACE_ONE
    assert looked_up == _TRACE_ONE


def test_trace_id_check_rejects_invalid_hex_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """CHECK миграции не даёт записать не 32-hex trace id."""
    ns = run_namespace
    prefix = ns.name('trace-check-')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> bool:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
            run = await coordinator.accept(
                conversation_id=f'{prefix}conv',
                thread_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                agent_id='agent',
                run_id=f'{prefix}run',
            )
            async with pool.connection() as conn:
                with pytest.raises(CheckViolation):
                    await conn.execute(
                        'UPDATE app.runs SET trace_id = %s WHERE run_id = %s',
                        ('not-hex', run.run_id),
                    )
            return True
        finally:
            await pool.close()

    assert selector_run(_scenario()) is True
