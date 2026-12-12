# mypy: disable-error-code="call-arg"
"""Negative-тесты: прямой вызов handler'а без сессии не должен давать side effect.

Кнопку в браузере можно не показывать, но handler остаётся публичной callable-
поверхностью event-протокола. Проверяем главное: без подтверждённой сессии
обработчик не доходит до контейнера (use case / репозиториев / LLM).
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.state import WorkspaceState

_CHAT_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('send', ({},)),
    ('decide', ('prop-1', 'approve')),
    ('cancel_run', ()),
    ('open_conversation', ('conv-1',)),
    ('open_conversation_force', ('conv-1',)),
    ('delete_conversation', ('conv-1',)),
]

_MCP_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('add_mcp_server', ({},)),
    ('save_mcp_token', ({},)),
    ('refresh_mcp_tools', ('srv-1',)),
    ('toggle_mcp_tool', ('srv-1', 'tool-1', 'on')),
    ('set_mcp_server_enabled', ('srv-1', False)),
    ('set_mcp_egress', ('srv-1', True)),
    ('delete_mcp_server', ('srv-1',)),
]

_LLM_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('add_llm_provider', ({},)),
    ('refresh_server_models', ()),
    ('save_llm_key', ({},)),
    ('clear_llm_key', ('prv-1',)),
    ('test_llm_key', ('prv-1',)),
    ('toggle_llm_provider', ('prv-1', False)),
    ('delete_llm_provider', ('prv-1',)),
]

_MEMORY_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('toggle_memory_read_paused', ()),
    ('toggle_memory_write_paused', ()),
    ('toggle_memory_history', ()),
    ('confirm_memory', ('mem-1', '1')),
    ('reject_memory', ('mem-1',)),
    ('toggle_memory_pin', ('mem-1', 'on')),
    ('delete_memory', ('mem-1',)),
    ('forget_all_memory', ({},)),
    ('create_procedure', ({},)),
    ('revise_memory', ({},)),
]

_WORKSPACE_CASES: list[tuple[str, tuple[Any, ...]]] = [
    ('decide', ('prop-1', 'approve')),
    ('retry_resume', ('run-1',)),
    ('open_section', ('history',)),
    ('refresh', ()),
    ('open_conversation', ('conv-1',)),
    ('open_run', ('conv-1',)),
    ('delete_conversation', ('conv-1',)),
    ('delete_account', ({},)),
]


def _state(kind: str) -> Any:
    """Свежее состояние нужного класса без инициализации substate'ов."""
    cls = ChatState if kind == 'chat' else WorkspaceState
    return cls(_reflex_internal_init=True, init_substates=False)


def _forbid_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """Любое обращение к контейнеру без сессии — провал теста."""

    def _boom() -> Any:
        raise AssertionError('без сессии handler не должен обращаться к контейнеру')

    for module in (
        'src.ui_reflex.chat.conversation',
        'src.ui_reflex.chat.state',
        'src.ui_reflex.workspace.state',
        'src.ui_reflex.workspace.memory_state',
        'src.ui_reflex.workspace.mcp_state',
        'src.ui_reflex.workspace.llm_state',
    ):
        monkeypatch.setattr(f'{module}.get_app_container', _boom)


async def _drain(result: Any) -> None:
    """Выполнить handler (обычный/async/генератор) до конца."""
    if inspect.isasyncgen(result):
        async for _ in result:
            pass
        return
    if inspect.isawaitable(result):
        await result


@pytest.mark.parametrize(('handler', 'args'), _CHAT_CASES)
async def test_chat_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Чат: без сессии нет ни записи, ни чтения через контейнер."""
    state = _state('chat')

    async def _no_principal(_self: Any) -> None:
        return None

    monkeypatch.setattr(ChatState, '_principal', _no_principal)
    _forbid_container(monkeypatch)

    await _drain(getattr(state, handler)(*args))


@pytest.mark.parametrize(('handler', 'args'), _WORKSPACE_CASES)
async def test_workspace_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Workspace: без сессии ни один обработчик не доходит до контейнера."""
    state = _state('workspace')

    async def _no_principal(_self: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _no_principal)
    _forbid_container(monkeypatch)

    await _drain(getattr(state, handler)(*args))


@pytest.mark.parametrize(('handler', 'args'), _MEMORY_CASES)
async def test_memory_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Память: без подтверждённой сессии handler не доходит до контейнера."""
    state = MemoryState(_reflex_internal_init=True, init_substates=False)

    async def _no_state(_self: Any, _cls: Any) -> Any:
        raise LookupError('нет event-контекста')

    monkeypatch.setattr(MemoryState, 'get_state', _no_state)
    _forbid_container(monkeypatch)

    await _drain(getattr(state, handler)(*args))


@pytest.mark.parametrize(('handler', 'args'), _MCP_CASES)
async def test_mcp_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """MCP: без подтверждённой сессии handler не доходит до контейнера."""
    state = McpState(_reflex_internal_init=True, init_substates=False)

    async def _no_state(_self: Any, _cls: Any) -> Any:
        raise LookupError('нет event-контекста')

    monkeypatch.setattr(McpState, 'get_state', _no_state)
    _forbid_container(monkeypatch)

    await _drain(getattr(state, handler)(*args))


@pytest.mark.parametrize(('handler', 'args'), _LLM_CASES)
async def test_llm_handlers_require_session(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """LLM: без подтверждённой сессии handler не доходит до контейнера."""
    state = LlmSettingsState(_reflex_internal_init=True, init_substates=False)

    async def _no_state(_self: Any, _cls: Any) -> Any:
        raise LookupError('нет event-контекста')

    monkeypatch.setattr(LlmSettingsState, 'get_state', _no_state)
    _forbid_container(monkeypatch)

    await _drain(getattr(state, handler)(*args))


def test_principal_has_no_authority_setters() -> None:
    """Поля прав не имеют клиентских сеттеров (state_auto_setters выключен)."""
    for name in ('role', 'user_id', 'username', 'authenticated'):
        assert not hasattr(PrincipalState, f'set_{name}')


def test_session_token_is_not_client_state() -> None:
    """Токен сессии не публикуется в состоянии: он живёт в HttpOnly-cookie."""
    # `PrincipalState.vars` агрегирует route-vars приложения, поэтому проверяем
    # собственные объявленные поля состояния, а не общий реестр Reflex.
    names = {str(item) for item in PrincipalState.__annotations__}
    assert 'session_token' not in names
    leaked = sorted(name for name in names if 'token' in name.lower() and not name.startswith('_'))
    assert not leaked, leaked
