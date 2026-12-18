"""Ранние выходы unified task-worker'а и разбор флага."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.agent_core.models import ProviderHealth, ProviderKind
from src.bootstrap.entrypoints import memory_worker, task_worker
from src.bootstrap.entrypoints.task_worker import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    run_task_worker,
    unified_task_worker_enabled,
)

if TYPE_CHECKING:
    import pytest


class _Handle:
    """Фейковый persistence handle."""

    def __init__(self, *, postgres: bool = True) -> None:
        self.is_postgres = postgres
        self.backend = SimpleNamespace(value='postgres' if postgres else 'in_memory')
        self.fallback_reason = None if postgres else 'missing_dsn'
        self.postgres_runtime = (
            SimpleNamespace(config=SimpleNamespace(psycopg_conninfo=lambda: 'postgresql://test')) if postgres else None
        )


class _Container:
    """Минимальный контейнер для ранних выходов."""

    def __init__(self, *, postgres: bool = True, health: ProviderHealth | None = None) -> None:
        self._handle = _Handle(postgres=postgres)
        self.run_worker = SimpleNamespace(worker_id='worker-1')
        self.memory_job_service = object()
        self.memory_jobs_repo = object()
        self.run_coordinator = object()
        self.default_provider_health = health
        self.run_execution_config = SimpleNamespace(worker_allow_multiple=False)
        self.run_execution_mode = 'worker'
        self.closed = False

    async def ensure_runtime_ready(self, **_kwargs: Any) -> _Handle:
        return self._handle

    async def aclose(self) -> None:
        self.closed = True


def test_unified_flag_parsing(monkeypatch: Any) -> None:
    """Флаг понимает 1/true/yes/on и выключен по умолчанию."""
    monkeypatch.delenv(task_worker.UNIFIED_TASK_WORKER_ENV, raising=False)
    assert unified_task_worker_enabled() is False
    for value in ('1', 'true', 'YES', 'on'):
        monkeypatch.setenv(task_worker.UNIFIED_TASK_WORKER_ENV, value)
        assert unified_task_worker_enabled() is True
    monkeypatch.setenv(task_worker.UNIFIED_TASK_WORKER_ENV, '0')
    assert unified_task_worker_enabled() is False


async def test_task_worker_requires_postgres() -> None:
    """Без PostgreSQL unified-процесс не стартует."""
    container = _Container(postgres=False)
    assert await run_task_worker(cast('Any', container)) == EXIT_UNAVAILABLE


async def test_task_worker_refuses_when_run_lock_busy(monkeypatch: Any) -> None:
    """Второй run-worker не даёт unified-процессу стартовать."""

    @asynccontextmanager
    async def _busy(_dsn: str) -> Any:
        yield False

    @asynccontextmanager
    async def _free(_dsn: str) -> Any:
        yield True

    monkeypatch.setattr(task_worker, 'single_worker_lock', _busy)
    monkeypatch.setattr(task_worker, 'single_memory_worker_lock', _free)

    assert await run_task_worker(cast('Any', _Container())) == EXIT_ALREADY_RUNNING


async def test_task_worker_refuses_when_memory_lock_busy(monkeypatch: Any) -> None:
    """Второй unified/memory-процесс не стартует."""

    @asynccontextmanager
    async def _free(_dsn: str) -> Any:
        yield True

    @asynccontextmanager
    async def _busy(_dsn: str) -> Any:
        yield False

    monkeypatch.setattr(task_worker, 'single_worker_lock', _free)
    monkeypatch.setattr(task_worker, 'single_memory_worker_lock', _busy)
    container = _Container()

    assert await run_task_worker(cast('Any', container)) == EXIT_ALREADY_RUNNING
    assert container.closed is False


async def test_memory_worker_refuses_when_unified_enabled(monkeypatch: Any) -> None:
    """Отдельный memory-worker не стартует при unified-флаге."""
    monkeypatch.setenv(task_worker.UNIFIED_TASK_WORKER_ENV, 'true')
    assert await memory_worker.run_memory_worker(cast('Any', _Container())) == memory_worker.EXIT_ALREADY_RUNNING


async def test_task_worker_starts_with_warning_when_model_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Недоступная модель на старте unified worker'а — WARNING и продолжение работы."""
    health = ProviderHealth(
        provider='ollama',
        kind=ProviderKind.OLLAMA,
        model='',
        available=False,
        detail='connect error',
    )

    @asynccontextmanager
    async def _free(_dsn: str) -> Any:
        yield True

    async def _tracing(**_: Any) -> SimpleNamespace:
        return SimpleNamespace(enabled=False)

    async def _warm(_container: Any) -> None:
        return None

    async def _loops(*_args: Any) -> None:
        return None

    monkeypatch.setattr(task_worker, 'single_worker_lock', _free)
    monkeypatch.setattr(task_worker, 'single_memory_worker_lock', _free)
    monkeypatch.setattr(task_worker, 'setup_tracing', _tracing)
    monkeypatch.setattr(task_worker, 'shutdown_tracing', _tracing)
    monkeypatch.setattr(task_worker, 'install_stop_handlers', lambda *_: None)
    monkeypatch.setattr(task_worker, 'warm_runtime', _warm)
    monkeypatch.setattr(task_worker, '_run_loops', _loops)

    with caplog.at_level(logging.WARNING, logger=task_worker._log.name):
        code = await run_task_worker(cast('Any', _Container(health=health)))

    assert code == 0
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__['error_type'] == 'provider_unavailable'


async def test_task_worker_warms_runtime_before_loops(monkeypatch: Any) -> None:
    """Прогрев выполняется после lock'ов и до старта run/memory loop'ов."""
    calls: list[str] = []

    @asynccontextmanager
    async def _free(_dsn: str) -> Any:
        yield True

    async def _tracing(**_: Any) -> SimpleNamespace:
        return SimpleNamespace(enabled=False)

    async def _warm(_container: Any) -> None:
        calls.append('warm')

    async def _loops(*_args: Any) -> None:
        calls.append('loops')

    monkeypatch.setattr(task_worker, 'single_worker_lock', _free)
    monkeypatch.setattr(task_worker, 'single_memory_worker_lock', _free)
    monkeypatch.setattr(task_worker, 'setup_tracing', _tracing)
    monkeypatch.setattr(task_worker, 'shutdown_tracing', _tracing)
    monkeypatch.setattr(task_worker, 'install_stop_handlers', lambda *_: None)
    monkeypatch.setattr(task_worker, 'warm_runtime', _warm)
    monkeypatch.setattr(task_worker, '_run_loops', _loops)

    assert await run_task_worker(cast('Any', _Container())) == 0
    assert calls == ['warm', 'loops']
