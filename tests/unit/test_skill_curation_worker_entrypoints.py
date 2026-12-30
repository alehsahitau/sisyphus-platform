"""Куратор скиллов в memory-worker и unified task-worker: цикл под memory-lock."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.bootstrap.entrypoints import memory_worker, task_worker

if TYPE_CHECKING:
    import pytest


class _SkillService:
    def __init__(self, stop: asyncio.Event | None = None) -> None:
        self.scan_seconds = 0.05
        self.lease_seconds = 30.0
        self.stop = stop
        self.backfills: list[int] = []
        self.processed = 0

    async def list_claimable_jobs(self, *, now: Any, limit: int) -> list[Any]:
        del now, limit
        return []

    async def claim_job(self, *, job_id: Any, now: Any, lease_seconds: float) -> None:
        del job_id, now, lease_seconds

    async def enqueue_due(self, *, now: Any, limit: int) -> int:
        del now
        self.backfills.append(limit)
        if self.stop is not None:
            self.stop.set()
        return 0

    async def run_claimed(self, *, job_id: Any, attempts: int, now: Any = None) -> None:
        del job_id, attempts, now
        self.processed += 1


async def test_memory_worker_runs_skill_curation_loop_alongside_memory() -> None:
    """memory-worker запускает цикл куратора скиллов вместе с куратором памяти."""
    stop = asyncio.Event()
    skill = _SkillService(stop=stop)
    container = SimpleNamespace(memory_curation_service=None, skill_curation_service=skill)

    await asyncio.wait_for(memory_worker._curation_loop(cast('Any', container), stop), timeout=2.0)

    assert skill.backfills == [20]


async def test_task_worker_run_loops_starts_skill_curation_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unified task-worker добавляет skill-curation loop при активном сервисе."""
    called: list[str] = []

    class _FakeLoop:
        async def run_forever(self, stop: asyncio.Event) -> None:
            del stop
            called.append('skill')

    def _build_skill(_service: Any) -> _FakeLoop:
        return _FakeLoop()

    async def _maintenance() -> None:
        return None

    stop = asyncio.Event()
    stop.set()
    worker = SimpleNamespace(
        worker_id='w1',
        max_active_runs_per_user=1,
        max_running_subagent=2,
        background_worker_slots=2,
        background_age_boost_after_sec=120,
        max_concurrent_runs=1,
        poll_interval=0.01,
        reconcile_interval=60.0,
        maintenance_tick=_maintenance,
    )
    container = SimpleNamespace(
        run_coordinator=SimpleNamespace(lease_seconds=10.0),
        memory_curation_service=None,
        skill_curation_service=_SkillService(),
    )
    monkeypatch.setattr(task_worker, 'build_skill_curation_loop', _build_skill)

    await asyncio.wait_for(task_worker._run_loops(cast('Any', container), worker, stop), timeout=2.0)

    assert called == ['skill']


async def test_memory_worker_without_loops_waits_for_stop() -> None:
    """Если оба куратора и триггеры выключены, memory-worker ждёт stop."""
    stop = asyncio.Event()
    stop.set()
    container = SimpleNamespace(
        memory_curation_service=None,
        skill_curation_service=None,
        trigger_scheduler=None,
    )

    await asyncio.wait_for(memory_worker._curation_loop(cast('Any', container), stop), timeout=1.0)
