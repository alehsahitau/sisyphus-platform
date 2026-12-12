"""Интеграционные тесты единого чтения снимка журнала (`get_run_snapshot`).

Проверяют LATERAL-выборку на живом PostgreSQL: `LIMIT` считается по событиям,
курсор продолжает чтение, журнал другого запуска в снимок не попадает.
Без `SISYPHUS_TEST_DATABASE_URL` тесты пропускаются; в контуре `--require-db`
тот же skip становится ошибкой.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection

from src.application.events import EventFactory, EventKind
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord
from src.infrastructure.persistence import PostgresRunEventStore, PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


async def _open(
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
) -> tuple[AsyncConnectionPool[Any], PostgresRunRepository, RunCoordinator]:
    """Поднять пул и собрать адаптеры поверх схемы `app`."""
    pool = await pg_pool_factory(max_size=2)
    runs = PostgresRunRepository(pool=pool)
    events = PostgresRunEventStore(pool=pool)
    coordinator = RunCoordinator(runs=runs, events=events, clock=lambda: _NOW)
    return pool, runs, coordinator


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить объекты namespace после теста (события уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.conversations WHERE conversation_id LIKE %s', (ns.like,))
                await cur.execute(
                    'DELETE FROM app.runs WHERE run_id LIKE %s OR user_id LIKE %s',
                    (ns.like, ns.like),
                )
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_get_run_snapshot_returns_bounded_page_and_cursor(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Снимок отдаёт запуск и страницу событий, курсор продолжает чтение."""
    ns = run_namespace
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[Any, Any, Any]:
        # Arrange
        pool, runs, coordinator = await _open(pg_pool_factory)
        try:
            record = await coordinator.accept(
                conversation_id=ns.conversation(),
                thread_id=ns.conversation(),
                user_id=ns.user(),
                agent_id='agent',
                run_id=ns.run(),
            )
            factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
            for index in range(3):
                await coordinator.record(
                    RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'index': index}))
                )

            # Act
            first_page = await runs.get_run_snapshot(run_id=record.run_id, limit=2)
            tail = await runs.get_run_snapshot(
                run_id=record.run_id,
                after_seq=first_page.next_seq if first_page is not None else -1,
            )
            missing = await runs.get_run_snapshot(run_id=ns.run('missing'))

            # Assert
            assert first_page is not None
            assert first_page.run.run_id == record.run_id
            assert len(first_page.events) == 2
            assert first_page.next_seq == first_page.events[-1].seq
            assert tail is not None
            assert len(tail.events) == 1
            assert tail.events[0].seq > first_page.next_seq
            assert missing is None
            return first_page, tail, missing
        finally:
            await pool.close()

    first_page, tail, missing = selector_run(_scenario())

    assert first_page is not None
    assert [event.payload['index'] for event in first_page.events] == [0, 1]
    assert [event.payload['index'] for event in tail.events] == [2]
    assert missing is None


def test_get_run_snapshot_isolates_foreign_journal(
    run_namespace: Any,
    test_dsn: str,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Снимок одного запуска не смешивается с журналом другого запуска."""
    ns = run_namespace
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[Any, Any]:
        # Arrange
        pool, runs, coordinator = await _open(pg_pool_factory)
        try:
            own = await coordinator.accept(
                conversation_id=ns.conversation('own'),
                thread_id=ns.conversation('own'),
                user_id=ns.user(),
                agent_id='agent',
                run_id=ns.run('own'),
            )
            other = await coordinator.accept(
                conversation_id=ns.conversation('other'),
                thread_id=ns.conversation('other'),
                user_id=ns.user(),
                agent_id='agent',
                run_id=ns.run('other'),
            )
            for record, text in ((own, 'own-a'), (other, 'other-a'), (own, 'own-b')):
                factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
                await coordinator.record(
                    RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'text': text}))
                )

            # Act
            snapshot = await runs.get_run_snapshot(run_id=own.run_id)

            # Assert
            assert snapshot is not None
            assert [event.payload['text'] for event in snapshot.events] == ['own-a', 'own-b']
            assert all(event.run_id == own.run_id for event in snapshot.events)
            return own, snapshot
        finally:
            await pool.close()

    own, snapshot = selector_run(_scenario())

    assert snapshot.run.run_id == own.run_id
