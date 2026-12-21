# ty: ignore[unknown-argument]
"""Параллельная загрузка независимых панелей раздела и порядок notice."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    import pytest

_USER = 'usr_parallel'


def _workspace(section: str) -> WorkspaceState:
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = section
    return state


async def _noop(_self: Any, _container: Any, *, user_id: str, **_kwargs: Any) -> None:
    del _self, _container, user_id


async def test_section_loaders_run_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вторая панель стартует до завершения первой: последовательный вызов дал бы таймаут."""
    # Arrange
    state = _workspace('history')
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow(_self: Any, _container: Any, *, user_id: str) -> None:
        del _container, user_id
        started.set()
        await asyncio.wait_for(release.wait(), timeout=1.0)

    async def _fast(_self: Any, _container: Any, *, user_id: str) -> None:
        del _self, _container, user_id
        await asyncio.wait_for(started.wait(), timeout=1.0)
        release.set()

    monkeypatch.setattr(WorkspaceState, '_load_pending', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_runs', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_conversations', _slow)
    monkeypatch.setattr(WorkspaceState, '_load_decisions', _fast)

    # Act: оба загрузчика обязаны пересечься по времени.
    await asyncio.wait_for(state._load_section(cast('Any', object()), user_id=_USER), timeout=2.0)

    # Assert: оба стартовали; факт конкуренции уже доказан обменом событий.
    assert started.is_set()
    assert release.is_set()


async def test_section_notice_follows_loader_order_not_completion_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поздний ответ первого загрузчика не проигрывает более раннему notice второго."""
    # Arrange: второй загрузчик сообщает об ошибке раньше, но порядок объявления первый.
    state = _workspace('history')
    second_notified = asyncio.Event()

    async def _first(_self: Any, _container: Any, *, user_id: str) -> None:
        del _container, user_id
        await asyncio.wait_for(second_notified.wait(), timeout=1.0)
        _self._set_notice('первый загрузчик', 'error')

    async def _second(_self: Any, _container: Any, *, user_id: str) -> None:
        del _container, user_id
        _self._set_notice('второй загрузчик', 'error')
        second_notified.set()

    monkeypatch.setattr(WorkspaceState, '_load_pending', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_runs', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_conversations', _first)
    monkeypatch.setattr(WorkspaceState, '_load_decisions', _second)

    # Act
    await asyncio.wait_for(state._load_section(cast('Any', object()), user_id=_USER), timeout=2.0)

    # Assert: применён notice первого по порядку загрузчика, тон ошибки сохранён.
    assert state.notice == 'первый загрузчик'
    assert state.notice_kind == 'error'


async def test_shell_loaders_keep_notice_order_and_existing_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notice оболочки применяется в порядке pending→runs и не перебивает уже показанный."""
    # Arrange
    state = _workspace('today')
    runs_notified = asyncio.Event()

    async def _pending(_self: Any, _container: Any, *, user_id: str) -> None:
        del _container, user_id
        await asyncio.wait_for(runs_notified.wait(), timeout=1.0)
        _self._set_notice('очередь недоступна', 'error')

    async def _runs(_self: Any, _container: Any, *, user_id: str) -> None:
        del _container, user_id
        _self._set_notice('история недоступна', 'error')
        runs_notified.set()

    monkeypatch.setattr(WorkspaceState, '_load_pending', _pending)
    monkeypatch.setattr(WorkspaceState, '_load_runs', _runs)

    # Act
    await asyncio.wait_for(state._load_section(cast('Any', object()), user_id=_USER), timeout=2.0)

    # Assert
    assert state.notice == 'очередь недоступна'
    state.notice = 'результат действия'
    state.notice_kind = 'info'
    runs_notified.clear()
    await asyncio.wait_for(state._load_section(cast('Any', object()), user_id=_USER), timeout=2.0)
    assert state.notice == 'результат действия'
    assert state.notice_kind == 'info'
