# ty: ignore[unknown-argument]
"""Навигация читает тяжёлые панели только на своём маршруте.

Счётчики стоят на прикладных вызовах (`list_conversations_query.execute` и
каталог LLM-провайдеров), поэтому тест ловит именно лишние чтения, а не форму
кода. Reflex-рантайм не поднимается: состояние создаётся внутренним флагом.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from reflex.istate.data import RouterData

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

_USER = 'usr_navigation'


def _router(path: str, params: dict[str, str] | None = None) -> RouterData:
    """RouterData как у backend: шаблон в `pathname`, URL в `asPath`."""
    pattern = path
    if path.startswith('/chat/') and '[' not in path:
        pattern = '/chat/[conversation_id]'
    return RouterData.from_router_data({'pathname': pattern, 'asPath': path, 'query': dict(params or {})})


async def _noop_loader(_self: Any, _container: Any, *, user_id: str) -> None:
    del _self, _container, user_id


def _container() -> tuple[Any, dict[str, int]]:
    """Fake-контейнер с счётчиками прикладных чтений."""
    counters = {'conversations': 0, 'catalog': 0}

    async def ensure_ready(**_: Any) -> None:
        return None

    async def catalog(*, user_id: str) -> list[Any]:
        del user_id
        counters['catalog'] += 1
        return [SimpleNamespace(id='builtin:model', label='Модель', preferred=False)]

    async def list_conversations(**_: Any) -> list[Any]:
        counters['conversations'] += 1
        return [
            SimpleNamespace(
                conversation_id='conv-1',
                title='Разговор',
                updated_at=None,
            )
        ]

    async def runtime_status() -> Any:
        return SimpleNamespace(execution_mode='worker', fallback_reason='')

    container = SimpleNamespace(
        ensure_runtime_ready=ensure_ready,
        get_runtime_status_query=SimpleNamespace(execute=runtime_status),
        user_llm_service=SimpleNamespace(catalog=catalog),
        list_conversations_query=SimpleNamespace(execute=list_conversations),
    )
    return container, counters


@pytest.mark.parametrize(
    ('path', 'section', 'expected'),
    [
        ('/docs', 'docs', 0),
        ('/chat', 'chat', 1),
        ('/history', 'history', 1),
    ],
)
async def test_route_loads_conversations_and_catalog_only_where_needed(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    section: str,
    expected: int,
) -> None:
    """`/docs` не читает чат-панели; `/chat` и `/history` — ровно по одному разу."""
    # Arrange: чат и workspace работают на одном fake-контейнере со счётчиками.
    container, counters = _container()
    chat = ChatState(_reflex_internal_init=True, init_substates=False)
    chat.router = _router(path)

    async def principal(_self: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.state._sharing_enabled', lambda: True)
    # Остальные панели раздела не относятся к проверке и требуют своих query.
    for loader in ('_load_runs', '_load_decisions'):
        monkeypatch.setattr(WorkspaceState, loader, _noop_loader)

    runs = RunsState(_reflex_internal_init=True, init_substates=False)

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    workspace.section = section

    # Act: обе точки входа для одного маршрута.
    assert [event async for event in chat.on_load()] == []
    await workspace._load_section(container, user_id=_USER)

    # Assert: единственное чтение списка — у владельца экрана, без дубля.
    assert counters['conversations'] == expected
    assert counters['catalog'] == (1 if section == 'chat' else 0)


async def test_refresh_loads_only_current_section_and_notifications(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Явное «Обновить» на «Сегодня» читает очередь, запуски и колокольчик."""
    # Arrange
    calls: list[str] = []

    def _recorder(name: str) -> Any:
        async def _load(_self: Any, _container: Any, *, user_id: str, **_: Any) -> None:
            del user_id
            calls.append(name)

        return _load

    async def _principal(_self: Any) -> str:
        return _USER

    for name in (
        '_load_pending',
        '_load_runs',
        '_load_memories',
        '_load_mcp',
        '_load_conversations',
        '_load_decisions',
        '_load_llm_providers',
        '_load_notifications_state',
    ):
        monkeypatch.setattr(WorkspaceState, name, _recorder(name))
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'today'

    # Act
    await state.refresh()

    # Assert: панели других разделов не читаются.
    assert calls == ['_load_pending', '_load_runs', '_load_notifications_state']


@pytest.mark.parametrize(
    ('path', 'expected'),
    [
        ('/chat', True),
        ('/chat/[conversation_id]', True),
        ('/docs', False),
        ('/history', False),
        ('/profile/settings', False),
        ('/chatter', False),
    ],
)
def test_chat_route_detection_keeps_deep_link(path: str, expected: bool) -> None:
    """Шаблон динамического маршрута тоже считается чатом: deep link не ломается."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.router = _router(path)

    assert state._on_chat_route() is expected
