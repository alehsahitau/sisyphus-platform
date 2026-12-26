# ruff: noqa: S106 - тестовые ссылки не являются секретами
"""PostgreSQL: requeue и пауза HITL сбрасывают durable-флаги cancel/steer."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection

from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.application.secrets.dto import RunSecretRef
from src.domain.secrets_vault import SecretScope
from src.infrastructure.persistence import PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски namespace после теста."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.runs WHERE run_id LIKE %s OR user_id LIKE %s', (ns.like, ns.like))
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_requeue_clears_cancel_and_steer_flags_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Флаги отмены и немедленной доставки не переживают возврат в очередь."""
    ns = run_namespace
    conversation = ns.conversation('requeue')
    run_id = ns.run('requeue')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[bool, bool, bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            await runs.create(
                RunRecord(
                    run_id=run_id,
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=ns.user('a'),
                    agent_id='agent',
                    status=RunStatus.ACCEPTED,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await runs.save_input(run_id=run_id, prompt='ход', now=_NOW)
            claimed = await runs.claim(run_id=run_id, worker_id='worker-a', lease_seconds=30, now=_NOW)
            assert claimed is not None
            await runs.request_steer(run_id=run_id, now=_NOW)
            paused = await runs.transition(
                run_id=run_id,
                status=RunStatus.AWAITING_DECISION,
                now=_NOW,
                worker_id='worker-a',
                attempt=claimed.attempt,
            )
            assert paused is not None
            steer_after_pause = await runs.is_steer_requested(run_id)
            # Симулируем устаревшие флаги, которые могли остаться до исправления.
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'UPDATE app.runs SET cancel_requested_at = %s, steer_requested_at = %s WHERE run_id = %s',
                    (_NOW, _NOW, run_id),
                )
            requeued = await runs.requeue(run_id=run_id, decisions=[{'type': 'approve'}], now=_NOW)
            stored = await runs.get(run_id)
            return (
                steer_after_pause,
                requeued is not None and requeued.cancel_requested_at is None and requeued.steer_requested_at is None,
                stored is not None and stored.cancel_requested_at is None and stored.steer_requested_at is None,
            )
        finally:
            await pool.close()

    steer_after_pause, response_clean, stored_clean = selector_run(_scenario())

    assert steer_after_pause is False
    assert response_clean is True
    assert stored_clean is True


def test_requeue_preserves_secret_refs_only_on_successful_transition(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Requeue не меняет снимок ссылок: отказ гонки не трогает вход стоящего запуска."""
    ns = run_namespace
    conversation = ns.conversation('requeue-refs')
    run_id = ns.run('requeue-refs')
    other_id = ns.run('requeue-refs-other')
    ref = RunSecretRef(secret_id='secret-1', scope=SecretScope.USER_MCP, binding_key='mcp.server')
    _register_cleanup(cleanup_registry, ns)

    async def _scenario() -> tuple[tuple[RunSecretRef, ...], bool]:
        pool = await pg_pool_factory(max_size=2)
        try:
            runs = PostgresRunRepository(pool=pool)
            await runs.create(
                RunRecord(
                    run_id=run_id,
                    conversation_id=conversation,
                    thread_id=conversation,
                    user_id=ns.user('a'),
                    agent_id='agent',
                    status=RunStatus.ACCEPTED,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await runs.save_input(run_id=run_id, prompt='ход', now=_NOW, secret_refs=(ref,))
            claimed = await runs.claim(run_id=run_id, worker_id='worker-a', lease_seconds=30, now=_NOW)
            assert claimed is not None
            assert (
                await runs.transition(
                    run_id=run_id,
                    status=RunStatus.AWAITING_DECISION,
                    now=_NOW,
                    worker_id='worker-a',
                    attempt=claimed.attempt,
                )
                is not None
            )
            await runs.requeue(run_id=run_id, decisions=[{'type': 'approve'}], now=_NOW)
            stored = await runs.get_input_secret_refs(run_id)

            await runs.create(
                RunRecord(
                    run_id=other_id,
                    conversation_id=ns.conversation('requeue-refs-other'),
                    thread_id=conversation,
                    user_id=ns.user('b'),
                    agent_id='agent',
                    status=RunStatus.ACCEPTED,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await runs.save_input(run_id=other_id, prompt='ход', now=_NOW)
            rejected = await runs.requeue(run_id=other_id, decisions=[{'type': 'approve'}], now=_NOW)
            late = await runs.get_input_secret_refs(other_id)
            return stored, rejected is None and late == ()
        finally:
            await pool.close()

    stored, rejected_without_refs = selector_run(_scenario())

    assert stored == (ref,)
    assert rejected_without_refs is True
