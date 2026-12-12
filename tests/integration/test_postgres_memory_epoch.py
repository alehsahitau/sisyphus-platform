"""Epoch-safe memory jobs на PostgreSQL: Forget All не воскрешает память старым job."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.application.conversations.history import ConversationHistoryService
from src.application.memory.dto import ForgetAllMemoryCommand, ListMemoriesQuery
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryPolicy, MemoryService
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresMemoryJobRepository,
    PostgresMemoryRepository,
)

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить пользователя прогона: память, jobs и разговоры уходят каскадом."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed_user(pool: Any, user_id: str) -> None:
    """Создать владельца памяти (FK `memories.user_id`)."""
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
            VALUES (%s, %s, 'user', 'registered', 'x')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, f'{user_id}-login'),
        )


def _stack(pool: Any) -> tuple[MemoryService, MemoryJobService, ConversationHistoryService]:
    """Собрать память, jobs и историю на PG-адаптерах."""
    records = PostgresMemoryRepository(pool=pool)
    job_store = PostgresMemoryJobRepository(pool=pool)
    memory = MemoryService(
        repository=records,
        jobs=job_store,
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            episodic_enabled=True,
            semantic_candidates_enabled=True,
        ),
        clock=lambda: _NOW,
    )
    history = ConversationHistoryService(conversations=PostgresConversationRepository(pool=pool), clock=lambda: _NOW)
    jobs = MemoryJobService(
        jobs=job_store,
        memory=memory,
        history=history,
        extractor=DeterministicMemoryExtractor(),
        clock=lambda: _NOW,
    )
    return memory, jobs, history


def test_job_with_old_epoch_is_discarded_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Job со старой эпохой не восстанавливает память после Forget All."""
    user = run_namespace.user('memory-epoch')
    run_id = run_namespace.run('memory-epoch')

    async def _scenario() -> tuple[int, list[Any]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, user)
            memory, jobs, history = _stack(pool)
            await history.record_user_message(
                conversation_id=run_namespace.conversation('memory-epoch'),
                user_id=user,
                thread_id=run_namespace.conversation('memory-epoch'),
                agent_id='agent',
                run_id=run_id,
                content='Запомни, что я хочу remote.',
            )
            await jobs.enqueue_from_run(user_id=user, run_id=run_id)
            await memory.forget_all(ForgetAllMemoryCommand(user_id=user))

            processed = await jobs.process_pending()
            stored = await memory.list_memories(ListMemoriesQuery(user_id=user, include_history=True))
            return processed, list(stored)
        finally:
            await pool.close()

    processed, stored = selector_run(_scenario())

    assert processed == 1
    assert stored == []


def test_run_created_before_forget_all_is_discarded_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Job, поставленный после Forget All для старого run, не пишет память."""
    user = run_namespace.user('memory-pre-forget')
    run_id = run_namespace.run('memory-pre-forget')

    async def _scenario() -> tuple[int, list[Any]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, user)
            memory, jobs, history = _stack(pool)
            await history.record_user_message(
                conversation_id=run_namespace.conversation('memory-pre-forget'),
                user_id=user,
                thread_id=run_namespace.conversation('memory-pre-forget'),
                agent_id='agent',
                run_id=run_id,
                content='Запомни, что я хочу remote.',
            )
            await memory.forget_all(ForgetAllMemoryCommand(user_id=user))
            await jobs.enqueue_from_run(
                user_id=user,
                run_id=run_id,
                run_created_at=_NOW - timedelta(days=1),
            )

            processed = await jobs.process_pending()
            stored = await memory.list_memories(ListMemoriesQuery(user_id=user, include_history=True))
            return processed, list(stored)
        finally:
            await pool.close()

    processed, stored = selector_run(_scenario())

    assert processed == 1
    assert stored == []
