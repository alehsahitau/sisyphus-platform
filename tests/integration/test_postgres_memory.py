"""Интеграционная проверка Memory v1 на живом PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg

from src.application.conversations.history import ConversationHistoryService
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ListMemoriesQuery,
    MemoryJob,
    ProposeMemoryCommand,
    ProposeProcedureCommand,
    ReviseMemoryCommand,
    SearchMemoryQuery,
    SetMemoryControlsCommand,
    SetPinnedCommand,
)
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryPolicy, MemoryService
from src.application.tasks import MemoryTaskHandler, MemoryTaskQueue, NullOutcomeSink, TaskLoop
from src.domain.memory import MemoryOrigin, MemoryStatus
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresMemoryJobRepository,
    PostgresMemoryRepository,
)

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить пользователя текущего прогона (память и jobs уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _ensure_user(connect: Any, *, user_id: str, username: str) -> None:
    """Создать пользователя-владельца записей памяти."""
    connection = await connect()
    try:
        await connection.execute(
            """
            INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
            VALUES ($1, $2, 'user', 'registered', 'x')
            ON CONFLICT (user_id) DO NOTHING
            """,
            user_id,
            username,
        )
    finally:
        await connection.close()


async def _scenario(*, user_id: str, ns: Any, pool_factory: Any) -> None:  # noqa: PLR0915 - линейный интеграционный сценарий
    """Проверить propose → confirm → search → delete на PostgreSQL."""
    pool = await pool_factory(max_size=2)
    try:
        repository = PostgresMemoryRepository(pool=pool)
        service = MemoryService(
            repository=repository,
            policy=MemoryPolicy(
                read_enabled=True,
                write_enabled=True,
                pinned_enabled=True,
                semantic_candidates_enabled=True,
                procedural_enabled=True,
                episodic_enabled=True,
            ),
            clock=lambda: _NOW,
        )
        candidate = await service.propose(
            ProposeMemoryCommand(
                user_id=user_id,
                slot_key='communication.language',
                value='en',
                origin_type=MemoryOrigin.USER_MESSAGE,
                source_segment_id=ns.name('memory-seg'),
            )
        )
        assert candidate.status is MemoryStatus.CANDIDATE
        # Первая запись не является Forget All: epoch_updated_at остаётся NULL,
        # иначе processor отбросит jobs более старых запусков.
        state_after_propose = await service.user_state(user_id)
        assert state_after_propose.epoch_updated_at is None
        active = await service.confirm(ConfirmMemoryCommand(user_id=user_id, memory_id=candidate.memory_id))
        assert active.status is MemoryStatus.ACTIVE

        items, _, status = await service.search(SearchMemoryQuery(user_id=user_id, query='en'))
        assert status == 'ok'
        assert [item.content for item in items] == ['communication.language: en']

        await service.set_controls(SetMemoryControlsCommand(user_id=user_id, read_paused=True, write_paused=False))
        assert (await service.build_context(user_id=user_id)).degradation_status == 'read_paused'
        assert (await service.user_state(user_id)).read_paused is True
        await service.set_controls(SetMemoryControlsCommand(user_id=user_id, read_paused=False, write_paused=False))

        episode = await service.record_episodic(
            user_id=user_id,
            content='Отправили отклик.',
            source_refs=({'type': 'run', 'id': ns.run('memory')},),
        )
        assert episode is not None
        revised_episode = await service.revise(
            ReviseMemoryCommand(
                user_id=user_id,
                memory_id=episode.memory_id,
                expected_revision=episode.revision,
                value=None,
                content='Отправили отклик повторно.',
            )
        )
        assert revised_episode.content == 'Отправили отклик повторно.'
        await service.delete(DeleteMemoryCommand(user_id=user_id, memory_id=revised_episode.memory_id))

        await service.set_pinned(SetPinnedCommand(user_id=user_id, memory_id=active.memory_id, pinned=True))
        revised = await service.revise(
            ReviseMemoryCommand(
                user_id=user_id,
                memory_id=active.memory_id,
                expected_revision=active.revision,
                value='ru',
            )
        )
        # In-memory и PostgreSQL ведут себя одинаково: закрепление переживает ревизию.
        assert revised.is_pinned is True
        current, _, _ = await service.search(SearchMemoryQuery(user_id=user_id, query='ru'))
        assert [item.content for item in current] == ['communication.language: ru']

        listed = await service.list_memories(ListMemoriesQuery(user_id=user_id))
        assert len(listed) == 1
        await service.delete(DeleteMemoryCommand(user_id=user_id, memory_id=revised.memory_id))

        procedure = await service.propose_procedure(
            ProposeProcedureCommand(user_id=user_id, content='Сначала уточняй ограничения.')
        )
        active_procedure = await service.confirm(ConfirmMemoryCommand(user_id=user_id, memory_id=procedure.memory_id))
        assert (await service.build_context(user_id=user_id)).procedures[0]['content'] == active_procedure.content
        revised_procedure = await service.revise(
            ReviseMemoryCommand(
                user_id=user_id,
                memory_id=active_procedure.memory_id,
                expected_revision=active_procedure.revision,
                value=None,
                content='Сначала уточняй ограничения, затем предлагай план.',
            )
        )

        await service.delete(DeleteMemoryCommand(user_id=user_id, memory_id=revised_procedure.memory_id))

        jobs = PostgresMemoryJobRepository(pool=pool)
        run_segment = ns.name('memory-run')
        job = MemoryJob(
            job_id=uuid4(),
            user_id=user_id,
            source_segment_id=run_segment,
            memory_epoch=0,
            created_at=_NOW,
            updated_at=_NOW,
        )
        assert await jobs.enqueue(job) is not None
        assert await jobs.enqueue(job) is None
        # Очередь общая на всю тестовую БД: чужие pending других прогонов не должны ломать ассерт.
        assert [
            item.job_id
            for item in await jobs.list_pending(now=_NOW, limit=100)
            if item.source_segment_id == run_segment
        ] == [job.job_id]
        assert await jobs.try_mark_running(
            job_id=job.job_id,
            now=_NOW,
            expected_updated_at=job.updated_at,
            lease_until=_NOW + timedelta(minutes=5),
        )
        assert not [
            item
            for item in await jobs.list_pending(now=_NOW + timedelta(minutes=1), limit=100)
            if item.source_segment_id == run_segment
        ]
        assert [
            item.job_id
            for item in await jobs.list_pending(now=_NOW + timedelta(minutes=6), limit=100)
            if item.source_segment_id == run_segment
        ] == [job.job_id]
        await jobs.suppress(
            user_id=user_id,
            source_segment_id=run_segment,
            slot_key='communication.language',
            now=_NOW,
            expires_at=_NOW + timedelta(days=1),
        )
        assert await jobs.is_suppressed(
            user_id=user_id,
            source_segment_id=run_segment,
            slot_key='communication.language',
            now=_NOW,
        )
        assert await jobs.mark_completed(
            job_id=job.job_id,
            now=_NOW,
            expected_updated_at=_NOW,
            expected_lease_until=_NOW + timedelta(minutes=5),
        )

        stale_segment = ns.name('memory-run-stale')
        stale_job = MemoryJob(
            job_id=uuid4(),
            user_id=user_id,
            source_segment_id=stale_segment,
            memory_epoch=0,
            created_at=_NOW,
            updated_at=_NOW,
        )
        assert await jobs.enqueue(stale_job) is not None
        [stale_pending] = [
            item for item in await jobs.list_pending(now=_NOW, limit=100) if item.source_segment_id == stale_segment
        ]
        first_lease = _NOW + timedelta(minutes=1)
        assert await jobs.try_mark_running(
            job_id=stale_job.job_id,
            now=_NOW,
            expected_updated_at=stale_pending.updated_at,
            lease_until=first_lease,
        )
        reclaimed_at = first_lease + timedelta(seconds=1)
        [stale_claim] = [
            item
            for item in await jobs.list_pending(now=reclaimed_at, limit=100)
            if item.source_segment_id == stale_segment
        ]
        second_lease = reclaimed_at + timedelta(minutes=5)
        assert await jobs.try_mark_running(
            job_id=stale_job.job_id,
            now=reclaimed_at,
            expected_updated_at=stale_claim.updated_at,
            lease_until=second_lease,
        )
        assert (
            await jobs.mark_completed(
                job_id=stale_job.job_id,
                now=reclaimed_at + timedelta(seconds=1),
                expected_updated_at=_NOW,
                expected_lease_until=first_lease,
            )
            is False
        )
        assert await jobs.mark_completed(
            job_id=stale_job.job_id,
            now=reclaimed_at + timedelta(seconds=2),
            expected_updated_at=reclaimed_at,
            expected_lease_until=second_lease,
        )

        retry_segment = ns.name('memory-run-retry')
        retry_job = MemoryJob(
            job_id=uuid4(),
            user_id=user_id,
            source_segment_id=retry_segment,
            memory_epoch=0,
            created_at=_NOW,
            updated_at=_NOW,
        )
        assert await jobs.enqueue(retry_job) is not None
        for attempt in range(3):
            claimed_at = _NOW + timedelta(seconds=attempt * 10 + 1)
            lease = _NOW + timedelta(minutes=5)
            [pending] = [
                item
                for item in await jobs.list_pending(now=claimed_at - timedelta(seconds=1), limit=100)
                if item.source_segment_id == retry_segment
            ]
            assert await jobs.try_mark_running(
                job_id=pending.job_id,
                now=claimed_at,
                expected_updated_at=pending.updated_at,
                lease_until=lease,
            )
            assert await jobs.mark_failed(
                job_id=pending.job_id,
                error='boom',
                now=claimed_at + timedelta(seconds=1),
                expected_updated_at=claimed_at,
                expected_lease_until=lease,
            )
        assert not [
            item for item in await jobs.list_pending(now=_NOW, limit=100) if item.source_segment_id == retry_segment
        ]

        reopened = MemoryJob(
            job_id=uuid4(),
            user_id=user_id,
            source_segment_id=retry_segment,
            memory_epoch=0,
            created_at=_NOW + timedelta(minutes=10),
            updated_at=_NOW + timedelta(minutes=10),
        )
        assert await jobs.enqueue(reopened) is not None
        assert [
            item.job_id
            for item in await jobs.list_pending(now=_NOW + timedelta(minutes=11), limit=100)
            if item.source_segment_id == retry_segment
        ] == [reopened.job_id]
        assert await service.list_memories(ListMemoriesQuery(user_id=user_id)) == []
    finally:
        await pool.close()


def test_memory_roundtrip_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Memory v1 сохраняется и читается из `app.memories`."""
    ns = run_namespace
    user_id = ns.user('mem')
    username = ns.name('mem')

    async def _run_scenario() -> None:
        await _ensure_user(asyncpg_connect, user_id=user_id, username=username)
        _register_cleanup(cleanup_registry, user_id)
        await _scenario(
            user_id=user_id,
            ns=ns,
            pool_factory=pg_pool_factory,
        )

    selector_run(_run_scenario())


def test_task_loop_completes_memory_job_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Generic task-loop проводит memory job через claim → post-claim → completed."""
    ns = run_namespace
    user_id = ns.user('task-mem')
    username = ns.name('task-mem')
    run_id = ns.run('task-mem')

    now = [_NOW]

    async def _scenario() -> str:
        pool = await pg_pool_factory(max_size=2)
        try:
            memory = MemoryService(
                repository=PostgresMemoryRepository(pool=pool),
                jobs=PostgresMemoryJobRepository(pool=pool),
                policy=MemoryPolicy(
                    read_enabled=True,
                    write_enabled=True,
                    pinned_enabled=True,
                    semantic_candidates_enabled=True,
                    episodic_enabled=True,
                ),
                clock=lambda: now[0],
            )
            jobs = PostgresMemoryJobRepository(pool=pool)
            history = ConversationHistoryService(
                conversations=PostgresConversationRepository(pool=pool),
                clock=lambda: now[0],
            )
            service = MemoryJobService(
                jobs=jobs,
                memory=memory,
                history=history,
                extractor=DeterministicMemoryExtractor(),
                clock=lambda: _NOW,
            )
            await history.record_user_message(
                conversation_id=f'{ns.name("task-conv")}',
                user_id=user_id,
                thread_id=f'{ns.name("task-conv")}',
                agent_id='agent',
                run_id=run_id,
                content='Запомни, что я хочу remote.',
            )
            assert await service.enqueue_from_run(user_id=user_id, run_id=run_id) is True
            pending = await jobs.list_pending(now=_NOW, limit=10)
            job_id = pending[0].job_id
            loop = TaskLoop(
                queue=MemoryTaskQueue(service=service),
                handler=MemoryTaskHandler(service=service),
                outcome=NullOutcomeSink(),
                max_concurrent=1,
                lease_seconds=service.lease_seconds,
                poll_seconds=0.01,
                clock=lambda: _NOW,
            )
            assert await loop.tick() == 1
            now[0] = _NOW + timedelta(seconds=1)
            await asyncio.wait_for(loop._drain(), timeout=5.0)
            stored = await jobs.get(job_id=job_id)
            return stored.status if stored is not None else 'missing'
        finally:
            await pool.close()

    async def _run() -> str:
        await _ensure_user(asyncpg_connect, user_id=user_id, username=username)
        _register_cleanup(cleanup_registry, user_id)
        return await _scenario()

    assert selector_run(_run()) == 'completed'
