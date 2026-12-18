"""Тесты точки входа memory-worker'а и цикла обработки job'ов."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

import src.bootstrap.entrypoints.memory_worker as memory_entrypoint
from src.agent_core.models import ProviderHealth, ProviderKind
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.bootstrap.entrypoints.memory_worker import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    _memory_loop,
    run_memory_worker,
)
from src.infrastructure.config import MemoryConfig
from src.infrastructure.llm.memory_extraction import LLMMemoryExtractor

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer


class _Handle:
    """Фейковый persistence handle."""

    def __init__(self, *, postgres: bool = True) -> None:
        self.is_postgres = postgres
        self.backend = SimpleNamespace(value='postgres' if postgres else 'in_memory')
        self.fallback_reason = None if postgres else 'missing_dsn'
        self.postgres_runtime = SimpleNamespace(pool=object()) if postgres else None


class _Container:
    """Минимальный контейнер для ранних выходов и цикла."""

    def __init__(
        self,
        *,
        postgres: bool = True,
        health: ProviderHealth | None = None,
        extractor: Any = None,
    ) -> None:
        self._handle = _Handle(postgres=postgres)
        self.default_provider_health = health
        self.memory_job_service = SimpleNamespace(extractor=extractor or DeterministicMemoryExtractor())
        self.memory_config = MemoryConfig()
        self.closed = False

    async def ensure_runtime_ready(self, **_kwargs: Any) -> _Handle:
        """Вернуть фейковый handle без инициализации."""
        return self._handle

    async def aclose(self) -> None:
        """Зафиксировать закрытие."""
        self.closed = True


def _health(*, available: bool, model_available: bool | None) -> ProviderHealth:
    """Собрать результат health-check."""
    return ProviderHealth(
        provider='ollama',
        kind=ProviderKind.OLLAMA,
        model='qwen3:8b',
        available=available,
        model_available=model_available,
        detail=None if available else 'connect error',
    )


async def test_memory_worker_requires_postgres() -> None:
    """Без PostgreSQL durable-очередь превратилась бы в фикцию."""
    container = _Container(postgres=False)

    assert await run_memory_worker(cast('AppContainer', container)) == EXIT_UNAVAILABLE


async def test_memory_worker_starts_with_warning_without_model_for_llm_extractor(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LLM-extraction без модели стартует: WARNING на старте, fallback в job."""
    container = _Container(
        health=_health(available=True, model_available=False),
        extractor=object.__new__(LLMMemoryExtractor),
    )

    @asynccontextmanager
    async def _free(_pool: object) -> Any:
        yield True

    async def _tracing(**_: Any) -> SimpleNamespace:
        return SimpleNamespace(enabled=False)

    async def _loop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(memory_entrypoint, 'single_memory_worker_lock', _free)
    monkeypatch.setattr(memory_entrypoint, 'setup_tracing', _tracing)
    monkeypatch.setattr(memory_entrypoint, 'shutdown_tracing', _tracing)
    monkeypatch.setattr(memory_entrypoint, 'install_stop_handlers', lambda *_: None)
    monkeypatch.setattr(memory_entrypoint, '_memory_loop', _loop)

    with caplog.at_level(logging.WARNING, logger=memory_entrypoint._log.name):
        code = await run_memory_worker(cast('AppContainer', container))

    assert code == 0
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__['error_type'] == 'model_unavailable'
    assert warnings[0].__dict__['model_available'] is False


async def test_memory_worker_ignores_provider_for_deterministic_extractor(monkeypatch: Any) -> None:
    """Детерминированному extractor'у модель не нужна: health-gate его не блокирует."""

    @asynccontextmanager
    async def _busy(_pool: object) -> Any:
        yield False

    monkeypatch.setattr(memory_entrypoint, 'single_memory_worker_lock', _busy)
    container = _Container(health=_health(available=False, model_available=None))

    assert await run_memory_worker(cast('AppContainer', container)) == EXIT_ALREADY_RUNNING


async def test_memory_worker_refuses_second_instance(monkeypatch: Any) -> None:
    """Второй memory-worker не стартует и не снимает чужой lock."""

    @asynccontextmanager
    async def _busy(_pool: object) -> Any:
        yield False

    monkeypatch.setattr(memory_entrypoint, 'single_memory_worker_lock', _busy)
    container = _Container(health=_health(available=True, model_available=True))

    assert await run_memory_worker(cast('AppContainer', container)) == EXIT_ALREADY_RUNNING
    assert container.closed is False


def test_memory_config_reads_worker_loop_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Параметры цикла читаются из env, а не зашиты в entrypoint."""
    monkeypatch.setenv('MEMORY_WORKER_POLL_SECONDS', '1.5')
    monkeypatch.setenv('MEMORY_WORKER_RECONCILE_SECONDS', '30')
    monkeypatch.setenv('MEMORY_WORKER_EXPIRE_SECONDS', '120')
    monkeypatch.setenv('MEMORY_WORKER_PROCESS_BATCH', '4')
    monkeypatch.setenv('MEMORY_WORKER_RECONCILE_LIMIT', '8')

    config = MemoryConfig.load()

    assert config.worker_poll_seconds == 1.5
    assert config.worker_reconcile_seconds == 30.0
    assert config.worker_expire_seconds == 120.0
    assert config.worker_process_batch == 4
    assert config.worker_reconcile_limit == 8


async def test_memory_loop_uses_configured_batches() -> None:
    """Лимиты reconcile/process берутся из конфигурации контейнера."""
    stop = asyncio.Event()
    limits: dict[str, int] = {}

    class _Jobs:
        async def reconcile(self, *, limit: int = 20) -> int:
            limits['reconcile'] = limit
            return 0

        async def process_pending(self, *, limit: int = 10) -> int:
            limits['process'] = limit
            stop.set()
            return 0

    config = MemoryConfig(
        worker_process_batch=3,
        worker_reconcile_limit=7,
        worker_poll_seconds=0.01,
        worker_reconcile_seconds=60.0,
        worker_expire_seconds=300.0,
    )
    container = SimpleNamespace(
        memory_job_service=_Jobs(),
        memory_service=_Memory(),
        memory_config=config,
    )

    await asyncio.wait_for(_memory_loop(cast('AppContainer', container), stop), timeout=5.0)

    assert limits == {'reconcile': 7, 'process': 3}


async def test_memory_loop_reconciles_and_processes_until_stop() -> None:
    """Цикл восстанавливает потерянные jobs и обрабатывает очередь."""
    calls = {'reconcile': 0, 'process': 0}
    stop = asyncio.Event()

    class _Jobs:
        async def reconcile(self, *, limit: int = 20) -> int:
            del limit
            calls['reconcile'] += 1
            return 1

        async def process_pending(self, *, limit: int = 10) -> int:
            del limit
            calls['process'] += 1
            stop.set()
            return 0

    container = SimpleNamespace(memory_job_service=_Jobs(), memory_service=_Memory())

    await asyncio.wait_for(_memory_loop(cast('AppContainer', container), stop), timeout=30.0)

    assert calls['reconcile'] == 1
    assert calls['process'] >= 1


class _Memory:
    """Фейковый сервис памяти: считает применения TTL."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self._fail = fail

    async def expire_stale(self) -> int:
        self.calls += 1
        if self._fail:
            raise RuntimeError('db unavailable')
        return 0


async def test_memory_loop_applies_memory_ttl() -> None:
    """TTL кандидатов/эпизодов применяется memory-worker'ом, а не только startup."""
    stop = asyncio.Event()
    memory = _Memory()

    class _Jobs:
        async def reconcile(self, *, limit: int = 20) -> int:
            del limit
            return 0

        async def process_pending(self, *, limit: int = 10) -> int:
            del limit
            stop.set()
            return 0

    container = SimpleNamespace(memory_job_service=_Jobs(), memory_service=memory)

    await asyncio.wait_for(_memory_loop(cast('AppContainer', container), stop), timeout=30.0)

    assert memory.calls == 1


async def test_memory_loop_survives_ttl_errors() -> None:
    """Сбой TTL памяти не выходит наружу и не убивает цикл."""
    stop = asyncio.Event()
    memory = _Memory(fail=True)

    class _Jobs:
        async def reconcile(self, *, limit: int = 20) -> int:
            del limit
            return 0

        async def process_pending(self, *, limit: int = 10) -> int:
            del limit
            stop.set()
            return 0

    container = SimpleNamespace(memory_job_service=_Jobs(), memory_service=memory)

    await asyncio.wait_for(_memory_loop(cast('AppContainer', container), stop), timeout=30.0)

    assert memory.calls == 1


@pytest.mark.parametrize('available', [True, False])
async def test_memory_loop_survives_service_errors(available: bool) -> None:
    """Сбой reconcile/process не выходит наружу и не убивает цикл."""
    stop = asyncio.Event()

    class _Jobs:
        async def reconcile(self, *, limit: int = 20) -> int:
            del limit
            raise RuntimeError('db unavailable')

        async def process_pending(self, *, limit: int = 10) -> int:
            del limit
            stop.set()
            if available:
                raise RuntimeError('db unavailable')
            return 0

    container = SimpleNamespace(memory_job_service=_Jobs(), memory_service=_Memory())

    await asyncio.wait_for(_memory_loop(cast('AppContainer', container), stop), timeout=30.0)
