"""Аннотации `@rx.event` рабочей области разрешаются в рантайме.

Reflex читает `handler._get_type_hints()` при разборе payload события и при
поиске upload-параметра. Модуль состояния объявлен с
`from __future__ import annotations`, поэтому аннотация хранится строкой, а имя,
импортированное только под `TYPE_CHECKING`, даёт `NameError`. Reflex его
проглатывает и возвращает пустой набор: обработчики теряют аннотации своих
аргументов, и событие теряет параметры.
"""

from __future__ import annotations

import typing
from collections.abc import AsyncIterator

import pytest
from reflex_base.event import EventHandler

from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

#: Только собственные обработчики состояний: унаследованные проверяются там,
#: где объявлены.
_HANDLERS: dict[str, EventHandler] = {
    name: member
    for state in (
        WorkspaceState,
        GoalsState,
        ResearchTasksState,
        NotificationsState,
        MemoryState,
        McpState,
        LlmSettingsState,
        RunsState,
        DocsState,
    )
    for name, member in vars(state).items()
    if isinstance(member, EventHandler)
}


@pytest.mark.parametrize('name', sorted(_HANDLERS))
def test_event_handler_annotations_resolve(name: str) -> None:
    handler = _HANDLERS[name]

    hints = handler._get_type_hints()

    unresolved = set(handler.fn.__annotations__) - set(hints)
    assert not unresolved, f'{name}: аннотации не разрешились в рантайме: {sorted(unresolved)}'


@pytest.mark.parametrize('name', ['on_load', 'on_load_route'])
def test_load_handlers_declare_async_iterator_return(name: str) -> None:
    hints = _HANDLERS[name]._get_type_hints()

    assert typing.get_origin(hints['return']) is AsyncIterator
