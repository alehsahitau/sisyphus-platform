"""UI bootstrap принадлежит lifespan самого Reflex-приложения и ждётся до старта."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import src.ui_reflex.app as app_module
from src.ui_reflex.app import _bootstrap_lifespan, _notify_lifespan, app


def test_reflex_app_registers_pg_bootstrap_lifespan() -> None:
    """Смонтированный `auth_app` lifespan не исполняется; задача — на `rx.App`."""
    registered = {getattr(task, '__wrapped__', task) for task in app._lifespan_tasks}

    lifespan: Any = _bootstrap_lifespan
    assert lifespan.__wrapped__ in registered  # asynccontextmanager wrapper


def test_reflex_app_registers_notify_lifespan_after_bootstrap() -> None:
    """UI-слушатель LISTEN/NOTIFY стартует после bootstrap контейнера."""
    tasks = [getattr(task, '__wrapped__', task) for task in app._lifespan_tasks]
    notify_lifespan: Any = _notify_lifespan
    bootstrap_lifespan: Any = _bootstrap_lifespan

    assert notify_lifespan.__wrapped__ in tasks
    assert tasks.index(notify_lifespan.__wrapped__) > tasks.index(bootstrap_lifespan.__wrapped__)


@pytest.mark.asyncio
async def test_notify_lifespan_is_noop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный флаг не создаёт фоновую задачу и не мешает lifespan."""
    monkeypatch.setattr(app_module, 'build_pg_notify_listener', lambda _app: None)

    async with _notify_lifespan():
        pass


@pytest.mark.asyncio
async def test_notify_lifespan_cancels_listener_task_on_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """На выходе задача слушателя отменяется и дожидается завершения."""
    started = asyncio.Event()
    stopped = asyncio.Event()

    class _Listener:
        async def run(self) -> None:
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

    monkeypatch.setattr(app_module, 'build_pg_notify_listener', lambda _app: _Listener())

    async with _notify_lifespan():
        await asyncio.wait_for(started.wait(), 1.0)

    assert stopped.is_set()


@pytest.mark.asyncio
async def test_bootstrap_lifespan_awaits_bootstrap_and_observability_before_yield(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Контекстный менеджер поднимает bootstrap и наблюдаемость до входа и гасит слой на выходе."""
    calls: list[str] = []

    async def _fake_bootstrap() -> None:
        calls.append('bootstrap')

    async def _fake_setup() -> None:
        calls.append('setup')

    async def _fake_shutdown() -> None:
        calls.append('shutdown')

    monkeypatch.setattr(app_module, 'bootstrap_app_container', _fake_bootstrap)
    monkeypatch.setattr(app_module, 'setup_observability', _fake_setup)
    monkeypatch.setattr(app_module, 'shutdown_observability', _fake_shutdown)

    async with _bootstrap_lifespan():
        assert calls == ['bootstrap', 'setup']

    assert calls == ['bootstrap', 'setup', 'shutdown']


@pytest.mark.asyncio
async def test_bootstrap_lifespan_shuts_observability_down_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Исключение внутри lifespan не оставляет наблюдаемость неостановленной."""
    calls: list[str] = []

    async def _fake_bootstrap() -> None:
        calls.append('bootstrap')

    async def _fake_setup() -> None:
        calls.append('setup')

    async def _fake_shutdown() -> None:
        calls.append('shutdown')

    monkeypatch.setattr(app_module, 'bootstrap_app_container', _fake_bootstrap)
    monkeypatch.setattr(app_module, 'setup_observability', _fake_setup)
    monkeypatch.setattr(app_module, 'shutdown_observability', _fake_shutdown)

    with pytest.raises(RuntimeError, match='boom'):
        async with _bootstrap_lifespan():
            raise RuntimeError('boom')

    assert calls == ['bootstrap', 'setup', 'shutdown']
