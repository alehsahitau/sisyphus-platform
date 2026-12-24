# ty: ignore[unknown-argument]
"""URL как адресуемое состояние: редиректы обработчиков и routes заглушек.

Проверки не поднимают Reflex-рантайм: состояние создаётся внутренним флагом,
роутер выставляется явно, прикладные зависимости подменяются fake-объектами.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from reflex.istate.data import RouterData

from src.application.conversations.dto import ConversationPage, ConversationRecord
from src.application.events import RunStatus
from src.application.runs.dto import ConversationRunState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.navigation import (
    SECTION_ROUTES,
    SECTIONS,
    is_known_route,
    section_from_path,
    section_spec,
)
from src.ui_reflex.workspace.sections.approvals import decide
from src.ui_reflex.workspace.state import WorkspaceState

_USER = 'usr_url_sync'
_NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)


class _DecideView:
    """View для `decide`: поля состояния и пустые run-secret'ы."""

    def __init__(self, *, section: str) -> None:
        self.notice = ''
        self.section = section
        self.locale = 'ru'

    async def _run_secrets(self, container: Any, *, user_id: str) -> dict[str, str] | None:
        del container, user_id
        return None


def _workspace() -> WorkspaceState:
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


def _backend_route(path: str) -> str:
    """Шаблон маршрута, который Reflex 0.12.1 кладёт в `route_id` и `pathname`."""
    if path.startswith('/chat/'):
        return '/chat/[conversation_id]'
    if path.startswith('/review/'):
        return '/review/[proposal_id]'
    if path.startswith('/share/'):
        return '/share/[token]'
    return path if is_known_route(path) else '/[[...splat]]'


def _router(path: str, params: dict[str, str] | None = None) -> RouterData:
    """RouterData как его присылает backend: шаблон в `pathname`, URL в `asPath`."""
    return RouterData.from_router_data({'pathname': _backend_route(path), 'asPath': path, 'query': dict(params or {})})


def _redirect_args(event: Any) -> tuple[str | None, bool | None]:
    """Путь и `replace` SPA-редиректа; `(None, None)` для обычного события."""
    fn = getattr(getattr(event, 'handler', None), 'fn', None)
    if not getattr(fn, '__qualname__', '').endswith('_redirect'):
        return None, None
    path: str | None = None
    replace: bool | None = None
    for name, literal in getattr(event, 'args', ()):
        key = str(getattr(name, '_js_expr', ''))
        value = getattr(literal, '_var_value', None)
        if key == 'path' and isinstance(value, str):
            path = value
        elif key == 'replace' and isinstance(value, bool):
            replace = value
    return path, replace


def _redirect_path(event: Any) -> str | None:
    """Путь SPA-редиректа (`rx.redirect`) или `None` для обычного события."""
    return _redirect_args(event)[0]


def _redirect_replace(event: Any) -> bool | None:
    """Флаг `replace` SPA-редиректа или `None` для обычного события."""
    return _redirect_args(event)[1]


def _redirect_paths(events: list[Any]) -> list[str]:
    return [path for path in (_redirect_path(event) for event in events) if path]


def _redirect_event(events: list[Any], path: str) -> Any:
    """Найти событие-редирект по пути среди кадров состояния."""
    return next(event for event in events if _redirect_path(event) == path)


async def _async_value(value: Any) -> Any:
    return value


def _query(value: Any) -> Any:
    """Fake query/use case: `execute` возвращает заданное значение."""

    async def _execute(*_: Any, **__: Any) -> Any:
        return value

    return SimpleNamespace(execute=_execute)


async def _async_none(*_: Any, **__: Any) -> None:
    return None


async def _principal(_: Any) -> str:
    return _USER


def _worker_status() -> Any:
    return SimpleNamespace(execute=lambda: _async_value(SimpleNamespace(execution_mode='worker', fallback_reason='')))


async def _noop_conversations(self: Any, container: Any, *, user_id: str) -> None:
    del self, container, user_id


class _Counter:
    """Счётчик вызова колбэка перечитывания панелей."""

    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> None:
        self.count += 1


# --- Маршруты разделов -------------------------------------------------------


@pytest.mark.parametrize('section', SECTIONS)
def test_every_section_has_addressable_route(section: str) -> None:
    """У каждого раздела есть URL, который возвращает тот же раздел."""
    route = SECTION_ROUTES.get(section)
    assert route, f'{section}: нет маршрута'
    assert is_known_route(route)
    assert section_from_path(route) == section
    assert section_spec(section).label


@pytest.mark.parametrize('section', ['goals'])
def test_extra_sections_are_addressable(section: str) -> None:
    """Рабочие разделы не выпадают из URL-контракта: reload и Back возвращают их."""
    route = SECTION_ROUTES[section]
    assert is_known_route(route)
    assert section_from_path(route) == section


def test_app_registers_extra_pages() -> None:
    """Рабочие страницы зарегистрированы, а не открываются через catch-all."""
    from src.ui_reflex import app as app_module  # noqa: PLC0415 - проверяем сборку приложения

    for route in ('goals',):
        assert route in app_module.app._page_routes


@pytest.mark.parametrize('route', ['/goals'])
async def test_on_load_route_restores_extra_section(monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    """Прямой переход на рабочий раздел выставляет его и не уводит с адреса."""
    state = _workspace()
    state.router = _router(route)

    async def _load_impl(_self: Any) -> None:
        _self.user_id = _USER

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    # `None` в потоке — кадр состояния («загружаем»), не событие-редирект.
    events = [event async for event in state.on_load_route()]

    assert all(event is None for event in events)
    assert state.section == section_from_path(route)


async def test_on_load_route_keeps_redirect_notice_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение, адресованное целевому экрану редиректа, переживает один переход."""
    # Arrange
    state = _workspace()
    state.section = 'chat'
    state.show_route_notice('Разговор недоступен.')
    state.router = _router('/history')

    async def _load_impl(_self: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    # Act
    events = [event async for event in state.on_load_route()]

    # Assert
    assert all(event is None for event in events)
    assert state.section == 'history'
    assert state.notice == 'Разговор недоступен.'
    assert state.notice_kind == 'error'

    # Act: следующий переход уже не должен переносить одноразовое сообщение.
    state.router = _router('/today')
    events = [event async for event in state.on_load_route()]

    # Assert
    assert all(event is None for event in events)
    assert state.notice == ''
    assert state.notice_kind == 'info'


async def test_same_section_route_load_consumes_redirect_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Загрузка того же раздела потребляет одноразовый флаг, но оставляет плашку."""
    # Arrange
    state = _workspace()
    state.section = 'history'
    state.show_route_notice('Разговор недоступен.')
    state.router = _router('/history')

    async def _load_impl(_self: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    # Act: тот же раздел.
    events = [event async for event in state.on_load_route()]

    # Assert: notice видим, но флаг уже потреблён.
    assert all(event is None for event in events)
    assert state.notice == 'Разговор недоступен.'
    assert state.notice_kind == 'error'

    # Act: следующий переход в другой раздел.
    state.router = _router('/today')
    events = [event async for event in state.on_load_route()]

    # Assert: второй переход плашку не переносит.
    assert all(event is None for event in events)
    assert state.notice == ''
    assert state.notice_kind == 'info'


async def test_open_section_keeps_url_when_browser_path_matches_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Совпавший браузерный путь не порождает лишний redirect из-за шаблона route_id."""
    state = _workspace()
    state.section = 'today'
    state.router = _router('/today')

    async def _principal(_self: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    assert await state.open_section('today') is None


async def test_open_section_redirects_from_deep_link_to_section_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Из `/review/<id>` пункт раздела ведёт на `/review` обычной push-навигацией."""
    state = _workspace()
    state.router = _router('/review/p1', {'proposal_id': 'p1'})

    async def _principal(_self: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    event = await state.open_section('review')

    assert _redirect_path(event) == '/review'
    assert _redirect_replace(event) is False


async def test_open_section_clears_redirect_notice_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ручное переключение раздела гасит notice и его одноразовый флаг."""
    # Arrange
    state = _workspace()
    state.section = 'chat'
    state.show_route_notice('Разговор недоступен.')
    state.router = _router('/chat')

    async def _principal(_self: Any) -> str:
        return _USER

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    # Act
    await state.open_section('today')

    # Assert
    assert state.section == 'today'
    assert state.notice == ''
    assert state._notice_survives_route is False


async def test_on_load_route_clears_departed_mcp_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прямой переход по адресу другого раздела не переносит сообщение «Подключений»."""
    # Arrange: сообщение живёт в собственном состоянии раздела.
    mcp = McpState(_reflex_internal_init=True, init_substates=False)
    mcp.mcp_notice = 'MCP-сервер недоступен.'
    mcp.mcp_notice_kind = 'error'
    state = _workspace()
    state.section = 'mcp'
    state.router = _router('/goals')

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is McpState:
            return mcp
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _load_impl(_self: Any) -> None:
        _self.user_id = _USER

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    # Act
    events = [event async for event in state.on_load_route()]

    # Assert
    assert all(event is None for event in events)
    assert state.section == 'goals'
    assert mcp.mcp_notice == ''
    assert mcp.mcp_notice_kind == 'info'


# --- Чат: адрес разговора ----------------------------------------------------


async def test_on_load_keeps_live_run_when_address_already_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный on_load по тому же адресу не сбрасывает живую ленту и запуск."""
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    state.active_conversation = 'c1'
    state._run_id = 'r1'
    state.status = RunStatus.RUNNING.value
    state._messages = [{'role': 'user', 'text': 'живая лента'}]
    calls: list[str] = []

    async def _unexpected(*_: Any, **__: Any) -> Any:
        calls.append('container')
        raise AssertionError('открытый разговор с живым запуском не перечитывается')

    container = SimpleNamespace(
        get_conversation_page_query=SimpleNamespace(execute=_unexpected),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.on_load()]

    # Лента не перечитывается, но наблюдение за разговором продолжается.
    assert len(events) == 1
    assert 'watch_conversation' in str(events[0])
    assert calls == []
    assert state._messages == [{'role': 'user', 'text': 'живая лента'}]
    assert state._run_id == 'r1'


async def test_on_load_restores_conversation_after_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Свежее состояние (F5) по тому же адресу снова читает историю из БД."""
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    conversation = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )
    container = SimpleNamespace(
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=_worker_status(),
        get_conversation_page_query=_query(ConversationPage(conversation, ())),
        get_conversation_run_query=_query(ConversationRunState()),
        list_conversations_query=_query(()),
        list_message_feedback_query=_query({}),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.models.load_model_options', _async_none)

    [event async for event in state.on_load()]

    assert state.active_conversation == 'c1'
    assert state._conversation_id == 'c1'


async def test_send_redirects_to_accepted_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """После принятия хода URL становится `/chat/<conversation_id>`."""
    state = _chat()
    state.router = _router('/chat')
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    container = SimpleNamespace(
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=_worker_status(),
        accept_turn_use_case=_query(SimpleNamespace(run_id='r1')),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop_conversations)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.send({'prompt': 'привет'})]

    assert _redirect_paths(events) == ['/chat/c1']
    assert _redirect_replace(_redirect_event(events, '/chat/c1')) is True
    assert state.active_conversation == 'c1'


async def test_send_keeps_url_when_conversation_already_addressed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный ход в том же разговоре не создаёт лишнюю запись в истории."""
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    container = SimpleNamespace(
        ensure_runtime_ready=_async_none,
        get_runtime_status_query=_worker_status(),
        accept_turn_use_case=_query(SimpleNamespace(run_id='r2')),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop_conversations)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.send({'prompt': 'ещё'})]

    assert _redirect_paths(events) == []


def test_new_chat_returns_to_chat_list() -> None:
    """«Новый чат» из `/chat/<id>` возвращает на `/chat` и очищает ленту."""
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    state._messages = [{'role': 'user', 'text': 'x'}]
    state.active_conversation = 'c1'

    event = state.new_chat()

    assert _redirect_path(event) == '/chat'
    assert state._messages == []
    assert state.active_conversation == ''


def test_new_chat_keeps_url_on_chat_list() -> None:
    """На `/chat` новый чат не делает лишний переход."""
    state = _chat()
    state.router = _router('/chat')

    assert state.new_chat() is None


def test_new_chat_is_ignored_during_active_run() -> None:
    """Во время запуска новый чат не меняет ни ленту, ни URL."""
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    state.status = RunStatus.RUNNING.value

    assert state.new_chat() is None
    assert state.status == RunStatus.RUNNING.value


async def test_open_conversation_force_pins_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие разговора из «Сегодня»/истории закрепляет `/chat/<id>` в URL."""
    state = _chat()
    state.router = _router('/today')
    conversation = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )
    container = SimpleNamespace(
        get_conversation_page_query=_query(ConversationPage(conversation, ())),
        get_conversation_run_query=_query(ConversationRunState()),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.open_conversation_force('c1')]

    assert _redirect_paths(events) == ['/chat/c1']
    assert _redirect_replace(_redirect_event(events, '/chat/c1')) is False


async def test_open_conversation_force_keeps_address_when_already_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторное открытие того же разговора не меняет адрес."""
    state = _chat()
    state.router = _router('/chat/c1', {'conversation_id': 'c1'})
    conversation = ConversationRecord(
        conversation_id='c1',
        user_id=_USER,
        thread_id='c1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )
    container = SimpleNamespace(
        get_conversation_page_query=_query(ConversationPage(conversation, ())),
        get_conversation_run_query=_query(ConversationRunState()),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.open_conversation_force('c1')]

    # Регрессия U1: backend присылает `pathname=/chat/[conversation_id]`,
    # браузерный адрес лежит в `asPath`, поэтому лишнего редиректа быть не должно.
    assert _redirect_paths(events) == []


async def test_chat_decide_returns_to_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """HITL-решение из чата оставляет пользователя в URL разговора."""
    state = _chat()
    state.router = _router('/chat')
    state._conversation_id = 'c1'
    state._thread_id = 'c1'
    state.active_conversation = 'c1'
    result = SimpleNamespace(
        status_message='Решение сохранено',
        resume_decisions=({'proposal_id': 'p1', 'decision': 'approve'},),
        proposal=SimpleNamespace(run_id='r1', conversation_id='c1'),
    )

    async def _apply(*_: Any, **__: Any) -> Any:
        return result

    async def _resume(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.hitl.apply_decision', _apply)
    monkeypatch.setattr('src.ui_reflex.chat.hitl.resume_after_decision', _resume)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', SimpleNamespace)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', SimpleNamespace)

    events = [event async for event in state.decide('p1', 'approve')]

    assert _redirect_paths(events) == ['/chat/c1']
    assert _redirect_replace(_redirect_event(events, '/chat/c1')) is True


# --- HITL из «Сегодня» -------------------------------------------------------


async def test_today_decision_opens_conversation_without_resume() -> None:
    """Решение без продолжения всё равно ведёт в разговор, а не оставляет `/today`."""
    view = _DecideView(section='today')
    result = SimpleNamespace(
        status_message='Решение сохранено',
        resume_decisions=(),
        proposal=SimpleNamespace(run_id='r1', conversation_id='c1'),
    )
    container = cast('Any', SimpleNamespace(resolve_approval_use_case=_query(result)))
    after = _Counter()

    conversation_id = await decide(
        view,
        container,
        user_id=_USER,
        proposal_id='p1',
        decision='approve',
        after=after,
    )

    assert conversation_id == 'c1'
    assert view.section == 'chat'
    assert after.count == 1


async def test_today_decision_failure_does_not_navigate() -> None:
    """Отказ use case не закрепляет адрес: раздел и URL остаются прежними."""
    view = _DecideView(section='today')

    async def _fail(**_: Any) -> Any:
        raise RuntimeError('db down')

    container = cast('Any', SimpleNamespace(resolve_approval_use_case=SimpleNamespace(execute=_fail)))
    after = _Counter()

    conversation_id = await decide(
        view,
        container,
        user_id=_USER,
        proposal_id='p1',
        decision='approve',
        after=after,
    )

    assert conversation_id is None
    assert view.section == 'today'
    assert view.notice
    assert after.count == 1


async def test_workspace_decision_hands_conversation_to_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Сегодня» после решения открывает чат: адрес меняет ChatState."""
    state = _workspace()
    state.router = _router('/today')
    result = SimpleNamespace(
        status_message='Решение сохранено',
        resume_decisions=(),
        proposal=SimpleNamespace(run_id='r1', conversation_id='c1'),
    )
    container = SimpleNamespace(resolve_approval_use_case=_query(result))

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_after_decision', _async_none)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)

    events = [event async for event in state.decide('p1', 'approve')]

    names = [getattr(getattr(getattr(event, 'handler', None), 'fn', None), '__name__', '') for event in events if event]
    assert 'open_conversation_force' in names
    assert state.section == 'chat'
