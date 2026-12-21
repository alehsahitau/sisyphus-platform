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
async def test_bootstrap_lifespan_awaits_bootstrap_before_yield(monkeypatch: pytest.MonkeyPatch) -> None:
    """Контекстный менеджер завершает bootstrap до входа в lifespan."""
    awaited = False

    async def _fake_bootstrap() -> None:
        nonlocal awaited
        awaited = True

    monkeypatch.setattr(app_module, 'bootstrap_app_container', _fake_bootstrap)

    async with _bootstrap_lifespan():
        assert awaited is True
