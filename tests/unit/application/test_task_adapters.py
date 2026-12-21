"""Адаптеры run и memory к общему task-контракту."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryMemoryJobRepository,
    InMemoryMemoryRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
)
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.conversations.history import ConversationHistoryService
from src.application.memory.dto import MemoryJob, SetMemoryControlsCommand
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryPolicy, MemoryService
from src.application.runs.coordinator import RunCoordinator
from src.application.tasks import NullOutcomeSink, RunTaskHandler, TaskLease, TaskOutcome, TaskOutcomeKind, TaskType
from src.application.tasks.memory_queue import MemoryOutcomeSink, MemoryTaskHandler, MemoryTaskQueue
from src.application.tasks.run_queue import RunTaskLease, RunTaskQueue
from src.infrastructure.logging import clear_log_context

_NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


class _Clock:
    """Сдвигаемое время для lease/reconcile."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _run_coordinator() -> tuple[RunCoordinator, _Clock]:
    clock = _Clock(_NOW)
    runs = InMemoryRunRepository()
    return RunCoordinator(runs=runs, events=InMemoryRunEventStore(runs=runs), clock=clock), clock


def _memory_service(
    clock: _Clock,
) -> tuple[MemoryService, MemoryJobService, InMemoryMemoryJobRepository]:
    records = InMemoryMemoryRepository()
    jobs_repo = InMemoryMemoryJobRepository(memory=records)
    memory = MemoryService(
        repository=records,
        jobs=jobs_repo,
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            episodic_enabled=True,
            semantic_candidates_enabled=True,
        ),
        clock=clock,
    )
    history = ConversationHistoryService(conversations=InMemoryConversationRepository(), clock=clock)
    jobs = MemoryJobService(
        jobs=jobs_repo,
        memory=memory,
        history=history,
        extractor=DeterministicMemoryExtractor(),
        clock=clock,
    )
    return memory, jobs, jobs_repo


async def test_run_queue_maps_claim_heartbeat_and_reconcile() -> None:
    """Run-адаптер сохраняет fencing по attempt и возвращает lease."""
    coordinator, clock = _run_coordinator()
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='assistant',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Разбери задачу')
    queue = RunTaskQueue(runs=coordinator, worker_id='worker-a')

    tasks = await queue.list_claimable(now=_NOW, limit=10)

    assert [task.task_id for task in tasks] == [record.run_id]
    assert tasks[0].task_type is TaskType.AGENT_RUN
    lease = await queue.claim(tasks[0], now=_NOW, lease_seconds=30)
    assert lease is not None
    assert lease.owner == 'worker-a'
    assert lease.attempt == 1
    assert await queue.heartbeat(lease) is True
    assert await queue.claim(tasks[0], now=_NOW, lease_seconds=30) is None

    clock.advance(40)
    assert await queue.reconcile_ownership(now=clock.now) == 1
    requeued = await coordinator.get(record.run_id)
    assert requeued is not None
    assert requeued.status.value == 'accepted'
    assert requeued.resume_payload == {'checkpoint_resume': True}
    assert await queue.backfill(now=clock.now, limit=10) == 0


async def test_run_queue_removes_per_run_reads_and_reuses_claim_record() -> None:
    """Очередь читает кандидатов одним батчем, а handler получает запись из claim."""

    class _CountingCoordinator(RunCoordinator):
        def __init__(self, *, runs: Any, events: Any, clock: Any) -> None:
            super().__init__(runs=runs, events=events, clock=clock)
            self.get_calls: list[str] = []
            self.get_many_calls: list[list[str]] = []
            self.claim_calls: list[str] = []

        async def get(self, run_id: str) -> Any:
            self.get_calls.append(run_id)
            return await super().get(run_id)

        async def get_many(self, run_ids: Any) -> Any:
            self.get_many_calls.append(list(run_ids))
            return await super().get_many(run_ids)

        async def claim(self, run_id: str, **kwargs: Any) -> Any:
            self.claim_calls.append(run_id)
            return await super().claim(run_id, **kwargs)

    class _Worker:
        def __init__(self) -> None:
            self.processed: list[Any] = []

        async def process(self, record: Any, *, stop: Any = None) -> None:
            del stop
            self.processed.append(record)

    # Arrange: два accepted-запуска с сохранённым входом.
    clock = _Clock(_NOW)
    repo = InMemoryRunRepository()
    coordinator = _CountingCoordinator(
        runs=repo,
        events=InMemoryRunEventStore(runs=repo),
        clock=clock,
    )
    accepted = []
    for index in range(2):
        record = await coordinator.accept(
            conversation_id=f'conv-{index}',
            thread_id=f'conv-{index}',
            user_id='usr-1',
            agent_id='assistant',
            run_id=f'run-{index}',
        )
        await coordinator.save_input(run_id=record.run_id, prompt=f'ход {index}')
        accepted.append(record)
    queue = RunTaskQueue(runs=coordinator, worker_id='worker-a')

    # Act: список кандидатов, claim и handler.
    tasks = await queue.list_claimable(now=_NOW, limit=10)
    leases = [await queue.claim(task, now=_NOW, lease_seconds=30) for task in tasks]
    worker = _Worker()
    handler = RunTaskHandler(runs=coordinator, worker=worker)  # ty: ignore[invalid-argument-type]  # тестовый двойник _Worker
    assert leases[0] is not None
    await handler.execute(tasks[0], leases[0], NullOutcomeSink())

    # Assert: ни одного одиночного get; одна пачка на список и запись из claim.
    assert [task.task_id for task in tasks] == ['run-0', 'run-1']
    assert coordinator.get_calls == []
    assert coordinator.get_many_calls == [['run-0', 'run-1']]
    assert coordinator.claim_calls == ['run-0', 'run-1']
    assert isinstance(leases[0], RunTaskLease)
    assert leases[0].record is not None
    assert [record.run_id for record in worker.processed] == ['run-0']
    assert await queue.claim(tasks[0], now=_NOW, lease_seconds=30) is None
    assert coordinator.get_calls == []


async def test_memory_queue_precheck_claim_and_outcome() -> None:
    """Memory-адаптер: write_paused не claim'ится, CAS не даёт второго claim."""
    clock = _Clock(_NOW)
    memory, service, jobs_repo = _memory_service(clock)
    job = MemoryJob(
        job_id=uuid4(),
        user_id='usr-1',
        source_segment_id='run-1',
        memory_epoch=1,
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert await jobs_repo.enqueue(job) is not None
    queue = MemoryTaskQueue(service=service)

    tasks = await queue.list_claimable(now=_NOW, limit=10)
    assert [task.task_id for task in tasks] == [str(job.job_id)]
    assert tasks[0].task_type is TaskType.MEMORY_EXTRACTION
    lease = await queue.claim(tasks[0], now=_NOW, lease_seconds=60)
    assert lease is not None
    assert lease.cas_token is not None
    assert await queue.claim(tasks[0], now=_NOW, lease_seconds=60) is None
    assert await queue.heartbeat(lease) is True

    sink = MemoryOutcomeSink(jobs=jobs_repo, clock=clock)
    assert await sink.finalize(lease, TaskOutcome(kind=TaskOutcomeKind.COMPLETED)) is True
    finished = await jobs_repo.list_pending(now=clock.now, limit=10)
    assert finished == []

    await memory.set_controls(SetMemoryControlsCommand(user_id='usr-1', read_paused=False, write_paused=True))
    paused = MemoryJob(
        job_id=uuid4(),
        user_id='usr-1',
        source_segment_id='run-2',
        memory_epoch=1,
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert await jobs_repo.enqueue(paused) is not None
    assert await queue.list_claimable(now=_NOW, limit=10) == []


async def test_memory_queue_backfill_delegates_to_service() -> None:
    """Backfill — отдельная операция memory-типа, не run-reconcile."""

    class _Service:
        async def reconcile(self, *, limit: int) -> int:
            assert limit == 7
            return 3

    queue = MemoryTaskQueue(service=_Service())  # ty: ignore[invalid-argument-type]  # тестовый двойник _Service

    assert await queue.backfill(now=_NOW, limit=7) == 3
    assert await queue.reconcile_ownership(now=_NOW) == 0


async def test_memory_handler_processes_claimed_job() -> None:
    """Memory-handler исполняет post-claim путь и завершает job."""
    clock = _Clock(_NOW)
    _, service, jobs_repo = _memory_service(clock)
    await service.history.record_user_message(
        conversation_id='conv-1',
        user_id='usr-1',
        thread_id='conv-1',
        agent_id='agent',
        run_id='run-1',
        content='Запомни, что я хочу remote.',
    )
    job = MemoryJob(
        job_id=uuid4(),
        user_id='usr-1',
        source_segment_id='run-1',
        memory_epoch=0,
        created_at=_NOW,
        updated_at=_NOW,
    )
    assert await jobs_repo.enqueue(job) is not None
    queue = MemoryTaskQueue(service=service)
    tasks = await queue.list_claimable(now=_NOW, limit=10)
    lease = await queue.claim(tasks[0], now=_NOW, lease_seconds=60)
    assert lease is not None
    clock.advance(1)

    await MemoryTaskHandler(service=service).execute(tasks[0], lease, NullOutcomeSink())

    stored = await jobs_repo.get(job_id=job.job_id)
    assert stored is not None
    assert stored.status == 'completed'


async def test_memory_sink_logs_broken_cas_token() -> None:
    """Повреждённый CAS-токен не молчит: без него job остался бы `running` навсегда."""
    # Arrange: lease с невалидным CAS-токеном.
    clear_log_context()
    buf, _ = _capture_json_logs()
    clock = _Clock(_NOW)
    _memory, _service, jobs_repo = _memory_service(clock)
    sink = MemoryOutcomeSink(jobs=jobs_repo, clock=clock)
    broken = TaskLease(
        task_id=str(uuid4()),
        task_type=TaskType.MEMORY_EXTRACTION,
        owner=None,
        attempt=None,
        expires_at=_NOW,
        cas_token=('not-a-date', 'not-a-date'),
    )

    # Act: попытка зафиксировать исход.
    finalized = await sink.finalize(broken, TaskOutcome(kind=TaskOutcomeKind.COMPLETED))

    # Assert: исход не записан, причина в логе.
    assert finalized is False
    records = [item for item in _parse_json_lines(buf) if item['message'].startswith('memory lease с повреждённым')]
    assert len(records) == 1
    record = records[0]
    assert record['level'] == 'WARNING'
    assert record['job_id'] == broken.task_id
    assert record['error_type'] == 'ValueError'
    assert record['code'] == 'memory_lease_token_invalid'
