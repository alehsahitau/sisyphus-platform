"""UI bootstrap принадлежит lifespan самого Reflex-приложения и ждётся до старта."""

from __future__ import annotations

from typing import Any

import pytest

import src.ui_reflex.app as app_module
from src.ui_reflex.app import _bootstrap_lifespan, app


def test_reflex_app_registers_pg_bootstrap_lifespan() -> None:
    """Смонтированный `auth_app` lifespan не исполняется; задача — на `rx.App`."""
    registered = {getattr(task, '__wrapped__', task) for task in app._lifespan_tasks}

    lifespan: Any = _bootstrap_lifespan
    assert lifespan.__wrapped__ in registered  # asynccontextmanager wrapper


@pytest.mark.asyncio
async def test_bootstrap_lifespan_awaits_bootstrap_and_tracing_before_yield(monkeypatch: pytest.MonkeyPatch) -> None:
    """Контекстный менеджер поднимает bootstrap и трейсинг до входа и гасит трейсинг на выходе."""
    calls: list[str] = []

    async def _fake_bootstrap() -> None:
        calls.append('bootstrap')

    async def _fake_setup() -> None:
        calls.append('setup')

    async def _fake_shutdown() -> None:
        calls.append('shutdown')

    monkeypatch.setattr(app_module, 'bootstrap_app_container', _fake_bootstrap)
    monkeypatch.setattr(app_module, 'setup_tracing', _fake_setup)
    monkeypatch.setattr(app_module, 'shutdown_tracing', _fake_shutdown)

    async with _bootstrap_lifespan():
        assert calls == ['bootstrap', 'setup']

    assert calls == ['bootstrap', 'setup', 'shutdown']


@pytest.mark.asyncio
async def test_bootstrap_lifespan_shuts_tracing_down_after_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Исключение внутри lifespan не оставляет трейсинг неостановленным."""
    calls: list[str] = []

    async def _fake_bootstrap() -> None:
        calls.append('bootstrap')

    async def _fake_setup() -> None:
        calls.append('setup')

    async def _fake_shutdown() -> None:
        calls.append('shutdown')

    monkeypatch.setattr(app_module, 'bootstrap_app_container', _fake_bootstrap)
    monkeypatch.setattr(app_module, 'setup_tracing', _fake_setup)
    monkeypatch.setattr(app_module, 'shutdown_tracing', _fake_shutdown)

    with pytest.raises(RuntimeError, match='boom'):
        async with _bootstrap_lifespan():
            raise RuntimeError('boom')

    assert calls == ['bootstrap', 'setup', 'shutdown']
