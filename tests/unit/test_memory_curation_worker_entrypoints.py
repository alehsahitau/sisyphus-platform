"""Куратор в memory-worker и unified task-worker: запуск внутри memory-lock."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.bootstrap.entrypoints import memory_worker, task_worker
from src.bootstrap.entrypoints.task_worker import EXIT_ALREADY_RUNNING, EXIT_UNAVAILABLE

if TYPE_CHECKING:
    import pytest


class _CuratorService:
    """Fake-сервис курации с управляемой остановкой после первого скана."""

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


async def test_memory_worker_curation_loop_waits_without_service() -> None:
    """Без активного куратора memory-worker ждёт stop и не падает."""
    stop = asyncio.Event()
    stop.set()
    container = SimpleNamespace(memory_curation_service=None)

    await asyncio.wait_for(memory_worker._curation_loop(cast('Any', container), stop), timeout=1.0)


async def test_memory_worker_runs_curation_loop() -> None:
    """memory-worker крутит только цикл куратора, без v1 memory jobs."""
    stop = asyncio.Event()
    curator = _CuratorService(stop=stop)
    container = SimpleNamespace(memory_curation_service=curator)

    await asyncio.wait_for(memory_worker._curation_loop(cast('Any', container), stop), timeout=2.0)

    assert curator.backfills == [20]


async def test_memory_worker_warns_when_curator_has_no_model(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Недоступная модель для куратора даёт WARNING на старте, не блокируя процесс."""
    health = SimpleNamespace(
        provider='ollama',
        model='qwen3:8b',
        available=True,
        model_available=False,
        detail=None,
    )

    class _Container:
        def __init__(self) -> None:
            self.default_provider_health = health
            self.memory_curation_service = _CuratorService()
            self.closed = False
            self.handle = SimpleNamespace(
                is_postgres=True,
                backend=SimpleNamespace(value='postgres'),
                fallback_reason=None,
                postgres_runtime=SimpleNamespace(pool=object()),
            )

        async def ensure_runtime_ready(self, **_kwargs: Any) -> Any:
            return self.handle

        async def aclose(self) -> None:
            self.closed = True

    class _FreeLock:
        async def __aenter__(self) -> bool:
            return True

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

    async def _observability(**_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(enabled=False)

    async def _loop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(memory_worker, 'single_memory_worker_lock', lambda _dsn: _FreeLock())
    monkeypatch.setattr(memory_worker, 'setup_observability', _observability)
    monkeypatch.setattr(memory_worker, 'shutdown_observability', _observability)
    monkeypatch.setattr(memory_worker, 'install_stop_handlers', lambda *_: None)
    monkeypatch.setattr(memory_worker, '_curation_loop', _loop)

    with caplog.at_level(logging.WARNING, logger=memory_worker._log.name):
        code = await memory_worker.run_memory_worker(cast('Any', _Container()))

    assert code == 0
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__['error_type'] == 'model_unavailable'


async def test_memory_worker_requires_postgres() -> None:
    """Без PostgreSQL durable-очередь куратора превратилась бы в фикцию."""

    class _Container:
        default_provider_health = None

        def __init__(self) -> None:
            self.handle = SimpleNamespace(
                is_postgres=False,
                backend=SimpleNamespace(value='in_memory'),
                fallback_reason='missing_dsn',
                postgres_runtime=None,
            )
            self.closed = False

        async def ensure_runtime_ready(self, **_kwargs: Any) -> Any:
            return self.handle

        async def aclose(self) -> None:
            self.closed = True

    assert await memory_worker.run_memory_worker(cast('Any', _Container())) == EXIT_UNAVAILABLE


async def test_memory_worker_refuses_second_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Второй memory-worker не стартует и не снимает чужой lock."""

    @asynccontextmanager
    async def _busy(_dsn: str) -> Any:
        yield False

    class _Container:
        default_provider_health = None

        def __init__(self) -> None:
            self.handle = SimpleNamespace(
                is_postgres=True,
                backend=SimpleNamespace(value='postgres'),
                fallback_reason=None,
                postgres_runtime=SimpleNamespace(pool=object()),
            )
            self.closed = False

        async def ensure_runtime_ready(self, **_kwargs: Any) -> Any:
            return self.handle

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(memory_worker, 'single_memory_worker_lock', _busy)
    container = _Container()

    assert await memory_worker.run_memory_worker(cast('Any', container)) == EXIT_ALREADY_RUNNING
    assert container.closed is False


async def test_task_worker_run_loops_starts_curation_loop_when_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unified task-worker добавляет task-loop куратора при активном сервисе."""
    called: list[str] = []

    class _FakeLoop:
        async def run_forever(self, stop: asyncio.Event) -> None:
            del stop
            called.append('curation')

    def _build(_service: Any) -> _FakeLoop:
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
        memory_curation_service=_CuratorService(),
    )
    monkeypatch.setattr(task_worker, 'build_memory_curation_loop', _build)

    await asyncio.wait_for(task_worker._run_loops(cast('Any', container), worker, stop), timeout=2.0)

    assert called == ['curation']


async def test_task_worker_run_loops_skips_curation_without_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без сервиса куратора unified task-worker не запускает curation-loop."""

    def _build(_service: Any) -> Any:
        raise AssertionError('build_memory_curation_loop не должен вызываться')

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
    )
    monkeypatch.setattr(task_worker, 'build_memory_curation_loop', _build)

    await asyncio.wait_for(task_worker._run_loops(cast('Any', container), worker, stop), timeout=2.0)
