"""Ограниченные выборки памяти, аудит проекции и пакетный Forget All."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from tests.support.storage import InMemoryMemoryJobRepository, InMemoryMemoryRepository

from src.application.memory.dto import (
    ConfirmMemoryCommand,
    ForgetAllMemoryCommand,
    MemoryJob,
    ProposeMemoryCommand,
    SetMemoryControlsCommand,
    SetPinnedCommand,
)
from src.application.memory.service import MemoryPolicy, MemoryService
from src.application.tasks.memory_queue import MemoryTaskQueue
from src.domain.memory import AssertionMode, MemoryOrigin, ScopeType

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.memory.dto import TimeIntent

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_perf'


def _policy(**overrides: Any) -> MemoryPolicy:
    values: dict[str, Any] = {
        'read_enabled': True,
        'write_enabled': True,
        'pinned_enabled': True,
        'episodic_enabled': True,
        'semantic_candidates_enabled': True,
    }
    values.update(overrides)
    return MemoryPolicy(**values)


async def _active_pinned(service: MemoryService, *, slot: str, value: object, segment: str) -> None:
    candidate = await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key=slot,
            value=value,
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.EXPLICIT,
            source_segment_id=segment,
        )
    )
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    await service.set_pinned(SetPinnedCommand(user_id=_USER, memory_id=active.memory_id, pinned=True))


class _ContextRepository(InMemoryMemoryRepository):
    """Считает обращения к проекции и запрещает полную историю."""

    def __init__(self) -> None:
        super().__init__()
        self.context_calls: list[dict[str, Any]] = []
        self.list_calls = 0

    async def list_records(
        self,
        *,
        user_id: str,
        include_history: bool,
        scope_type: ScopeType | None = None,
        scope_id: str | None = None,
        limit: int | None = None,
    ) -> list[Any]:
        self.list_calls += 1
        return await super().list_records(
            user_id=user_id,
            include_history=include_history,
            scope_type=scope_type,
            scope_id=scope_id,
            limit=limit,
        )

    async def list_context_records(
        self,
        *,
        user_id: str,
        scope_type: ScopeType | None,
        scope_id: str | None,
        now: datetime,
        limit: int,
    ) -> list[Any]:
        self.context_calls.append({'limit': limit, 'scope_type': scope_type, 'scope_id': scope_id})
        return await super().list_context_records(
            user_id=user_id,
            scope_type=scope_type,
            scope_id=scope_id,
            now=now,
            limit=limit,
        )

    async def search(
        self,
        *,
        user_id: str,
        query: str,
        time_intent: TimeIntent,
        limit: int,
        now: datetime,
    ) -> list[Any]:
        del user_id, query, time_intent, limit, now
        return []

    def projection_events(self) -> list[dict[str, Any]]:
        return [event for event in self._events if event['event_type'] == 'memory.projection.built']


async def test_build_context_uses_bounded_filtered_query() -> None:
    """Проекция читает только ограниченный набор кандидатов, а не всю память."""
    # Arrange
    repository = _ContextRepository()
    service = MemoryService(
        repository=repository,
        policy=_policy(max_context_items=2),
        clock=lambda: _NOW,
    )
    await _active_pinned(service, slot='task.output_format', value='markdown', segment='seg-1')
    repository.list_calls = 0
    repository.context_calls.clear()

    # Act
    context = await service.build_context(user_id=_USER)

    # Assert
    assert context.confirmed['task.output_format'] == 'markdown'
    assert repository.list_calls == 0
    assert len(repository.context_calls) == 1
    assert repository.context_calls[0]['limit'] >= 2
    assert repository.context_calls[0]['limit'] > 2


async def test_projection_audit_is_written_once_per_revision() -> None:
    """Повторная сборка той же ревизии не пишет новый аудит, новая ревизия — пишет."""
    # Arrange
    repository = _ContextRepository()
    service = MemoryService(repository=repository, policy=_policy(), clock=lambda: _NOW)
    await _active_pinned(service, slot='task.output_format', value='markdown', segment='seg-1')

    # Act
    await service.build_context(user_id=_USER)
    await service.build_context(user_id=_USER)
    # Новый экземпляр сервиса не должен задублировать событие той же ревизии.
    await MemoryService(repository=repository, policy=_policy(), clock=lambda: _NOW).build_context(user_id=_USER)
    after_same = len(repository.projection_events())
    await service.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=False, write_paused=False))
    await service.build_context(user_id=_USER)

    # Assert
    assert after_same == 1
    assert len(repository.projection_events()) == 2


class _SuppressSpy(InMemoryMemoryJobRepository):
    """Считает одиночные и пакетные suppression-вызовы."""

    def __init__(self) -> None:
        super().__init__()
        self.single_calls = 0
        self.batch_calls: list[list[tuple[str, str]]] = []

    async def suppress(
        self,
        *,
        user_id: str,
        source_segment_id: str,
        slot_key: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        self.single_calls += 1
        await super().suppress(
            user_id=user_id,
            source_segment_id=source_segment_id,
            slot_key=slot_key,
            now=now,
            expires_at=expires_at,
        )

    async def suppress_many(
        self,
        *,
        user_id: str,
        markers: Sequence[tuple[str, str]],
        now: datetime,
        expires_at: datetime,
    ) -> None:
        self.batch_calls.append(list(markers))
        await super().suppress_many(
            user_id=user_id,
            markers=markers,
            now=now,
            expires_at=expires_at,
        )


async def test_forget_all_batches_suppression_markers() -> None:
    """Forget All отправляет все suppression-маркеры одним пакетным вызовом."""
    # Arrange
    repository = InMemoryMemoryRepository()
    jobs = _SuppressSpy()
    service = MemoryService(repository=repository, jobs=jobs, policy=_policy(), clock=lambda: _NOW)
    await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key='task.output_format',
            value='markdown',
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.EXPLICIT,
            source_segment_id='seg-1',
        )
    )
    await service.propose(
        ProposeMemoryCommand(
            user_id=_USER,
            slot_key='communication.language',
            value='ru',
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.EXPLICIT,
            source_segment_id='seg-2',
        )
    )

    # Act
    await service.forget_all(ForgetAllMemoryCommand(user_id=_USER))

    # Assert
    assert jobs.single_calls == 0
    assert len(jobs.batch_calls) == 1
    assert sorted(jobs.batch_calls[0]) == [
        ('seg-1', 'task.output_format'),
        ('seg-2', 'communication.language'),
    ]


async def test_memory_queue_filters_write_paused_without_per_job_state_reads() -> None:
    """Memory-очередь не делает N× `memory_user_state` для claimable-выборки."""
    # Arrange
    repository = InMemoryMemoryRepository()
    jobs = InMemoryMemoryJobRepository(memory=repository)
    await repository.set_controls(user_id='usr_paused', read_paused=False, write_paused=True, now=_NOW)
    service = SimpleNamespace(jobs=jobs)
    paused_job = MemoryJob(
        job_id=uuid4(),
        user_id='usr_paused',
        source_segment_id='run-paused',
        memory_epoch=0,
        created_at=_NOW,
        updated_at=_NOW,
    )
    ready_job = MemoryJob(
        job_id=uuid4(),
        user_id='usr_ready',
        source_segment_id='run-ready',
        memory_epoch=0,
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert await jobs.enqueue(paused_job) is not None
    assert await jobs.enqueue(ready_job) is not None
    queue = MemoryTaskQueue(service=service)  # ty: ignore[invalid-argument-type]  # тестовый двойник SimpleNamespace

    # Act
    tasks = await queue.list_claimable(now=_NOW, limit=10)

    # Assert
    assert [task.task_id for task in tasks] == [str(ready_job.job_id)]
