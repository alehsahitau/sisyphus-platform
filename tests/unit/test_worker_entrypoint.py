"""Тесты точки входа durable worker'а: недоступная модель не останавливает старт."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import src.bootstrap.entrypoints.worker as worker_entrypoint
from src.agent_core.models import ProviderHealth, ProviderKind
from src.bootstrap.entrypoints.worker import (
    EXIT_ALREADY_RUNNING,
    EXIT_UNAVAILABLE,
    run_worker,
)

if TYPE_CHECKING:
    import pytest

    from src.bootstrap.container import AppContainer


class _Handle:
    """Фейковый persistence handle с живым PostgreSQL."""

    is_postgres = True
    backend = SimpleNamespace(value='postgres')
    fallback_reason = None
    postgres_runtime = SimpleNamespace(pool=object())


class _Container:
    """Минимальный контейнер для проверки ранних выходов `run_worker`."""

    def __init__(self, health: ProviderHealth) -> None:
        self._health = health
        self.default_provider_health: ProviderHealth | None = health
        self.run_execution_mode = 'worker'
        self.run_execution_config = SimpleNamespace(worker_allow_multiple=False)
        self.run_worker: Any = object()
        self.closed = False

    async def ensure_runtime_ready(self, **_kwargs: Any) -> _Handle:
        """Вернуть фейковый handle без инициализации."""
        return _Handle()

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


class _Runner:
    """Фейковый run_worker, фиксирующий вызов `run_forever`."""

    def __init__(self) -> None:
        self.called = False

    async def run_forever(self, stop: Any) -> None:
        del stop
        self.called = True


async def _start_with_unavailable_model(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    health: ProviderHealth,
) -> tuple[int, _Runner, list[logging.LogRecord]]:
    """Запустить worker с недоступной моделью и собрать WARNING-записи."""

    @asynccontextmanager
    async def _free(_pool: object) -> Any:
        yield True

    async def _observability(**_: Any) -> SimpleNamespace:
        return SimpleNamespace(enabled=False)

    async def _warm(_container: Any) -> None:
        return None

    runner = _Runner()
    container = _Container(health)
    container.run_worker = runner
    monkeypatch.setattr(worker_entrypoint, 'single_worker_lock', _free)
    monkeypatch.setattr(worker_entrypoint, 'setup_observability', _observability)
    monkeypatch.setattr(worker_entrypoint, 'shutdown_observability', _observability)
    monkeypatch.setattr(worker_entrypoint, 'install_stop_handlers', lambda *_: None)
    monkeypatch.setattr(worker_entrypoint, 'warm_runtime', _warm)

    with caplog.at_level(logging.WARNING, logger=worker_entrypoint._log.name):
        code = await run_worker(cast('AppContainer', container))
    return code, runner, list(caplog.records)


async def test_worker_starts_with_warning_when_model_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отсутствие модели на сервере — WARNING и старт, ошибка локализуется в run."""
    code, runner, records = await _start_with_unavailable_model(
        monkeypatch,
        caplog,
        _health(available=True, model_available=False),
    )

    assert code == 0
    assert runner.called is True
    warnings = [record for record in records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__['error_type'] == 'model_unavailable'
    assert warnings[0].__dict__['model'] == 'qwen3:8b'
    assert warnings[0].__dict__['model_available'] is False


async def test_worker_starts_with_warning_when_provider_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Недоступный провайдер на старте — WARNING и старт, а не остановка стека."""
    code, runner, records = await _start_with_unavailable_model(
        monkeypatch,
        caplog,
        _health(available=False, model_available=None),
    )

    assert code == 0
    assert runner.called is True
    warnings = [record for record in records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__['error_type'] == 'provider_unavailable'
    assert warnings[0].__dict__['available'] is False


async def test_worker_refuses_second_instance(monkeypatch: Any) -> None:
    """Второй worker на той же БД не стартует и не снимает чужой lock."""

    @asynccontextmanager
    async def _busy(_pool: object) -> Any:
        yield False

    monkeypatch.setattr(worker_entrypoint, 'single_worker_lock', _busy)
    container = _Container(_health(available=True, model_available=True))

    assert await run_worker(cast('AppContainer', container)) == EXIT_ALREADY_RUNNING
    assert container.closed is False


async def test_worker_exits_unavailable_when_lock_connection_fails(monkeypatch: Any) -> None:
    """Недоступный direct-DSN для lock'а — код 2 и закрытый пул, а не traceback."""

    @asynccontextmanager
    async def _failing(_conninfo: str) -> Any:
        raise OSError('connect failed')
        yield False  # pragma: no cover - недостижимо

    monkeypatch.setattr(worker_entrypoint, 'single_worker_lock', _failing)
    container = _Container(_health(available=True, model_available=True))

    assert await run_worker(cast('AppContainer', container)) == EXIT_UNAVAILABLE
    assert container.closed is True


async def test_worker_allows_multiple_instances_when_flag_enabled(monkeypatch: Any) -> None:
    """Флаг multi-instance не берёт глобальный lock и закрывает пул на выходе."""

    @asynccontextmanager
    async def _must_not_lock(_pool: object) -> Any:
        raise AssertionError('multi-instance не должен брать глобальный lock')
        yield False  # pragma: no cover - недостижимо

    async def _observability(**_: Any) -> SimpleNamespace:
        return SimpleNamespace(enabled=False)

    warmed: list[Any] = []

    async def _warm(container: Any) -> None:
        warmed.append(container)

    runner = _Runner()
    container = _Container(_health(available=True, model_available=True))
    container.run_worker = runner
    container.run_execution_config = SimpleNamespace(worker_allow_multiple=True)
    monkeypatch.setattr(worker_entrypoint, 'single_worker_lock', _must_not_lock)
    monkeypatch.setattr(worker_entrypoint, 'setup_observability', _observability)
    monkeypatch.setattr(worker_entrypoint, 'shutdown_observability', _observability)
    monkeypatch.setattr(worker_entrypoint, 'install_stop_handlers', lambda *_: None)
    monkeypatch.setattr(worker_entrypoint, 'warm_runtime', _warm)

    assert await run_worker(cast('AppContainer', container)) == 0
    assert runner.called is True
    assert warmed == [container]
    assert container.closed is True
