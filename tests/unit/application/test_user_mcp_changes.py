"""Оркестрация изменений MCP: кэш графов и сценарии без session-токенов."""

from __future__ import annotations

import pytest

from src.application.errors import InvalidCommandError
from src.application.mcp.changes import UserMCPChangeService
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    MCPServerView,
    RefreshUserMCPToolsCommand,
    SaveUserMCPTokenCommand,
    SetMCPEgressCommand,
    SetMCPServerEnabledCommand,
    SetMCPToolEnabledCommand,
)

_USER = 'usr_mcp'


def _view() -> MCPServerView:
    """Вернуть минимальное представление сервера для фейка каталога."""
    return MCPServerView(
        server_id='srv-1',
        name='example',
        url='https://mcp.example.test',
        status='active',
        revision=1,
        allow_data_egress=False,
        last_error='',
        tools=(),
    )


class _Catalog:
    """Фейк каталога: фиксирует вызовы и умеет падать до мутации."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.failure: Exception | None = None

    def _record(self, name: str) -> None:
        if self.failure is not None:
            raise self.failure
        self.calls.append(name)

    async def add_server(self, command: AddUserMCPServerCommand) -> MCPServerView:
        self._record('add_server')
        return _view()

    async def refresh_tools(self, command: RefreshUserMCPToolsCommand) -> MCPServerView:
        self._record('refresh_tools')
        return _view()

    async def save_token(self, command: SaveUserMCPTokenCommand) -> MCPServerView:
        self._record('save_token')
        return _view()

    async def set_tool_enabled(self, command: SetMCPToolEnabledCommand) -> MCPServerView:
        self._record('set_tool_enabled')
        return _view()

    async def set_server_enabled(self, command: SetMCPServerEnabledCommand) -> MCPServerView:
        self._record('set_server_enabled')
        return _view()

    async def set_egress(self, command: SetMCPEgressCommand) -> MCPServerView:
        self._record('set_egress')
        return _view()

    async def delete_server(self, command: DeleteUserMCPServerCommand) -> None:
        self._record('delete_server')


class _Cache:
    """Фейк кэша графов пользователя."""

    def __init__(self) -> None:
        self.invalidated: list[str] = []
        self.failure: Exception | None = None

    def invalidate(self, user_id: str) -> None:
        if self.failure is not None:
            raise self.failure
        self.invalidated.append(user_id)


def _service(catalog: _Catalog, cache: _Cache) -> UserMCPChangeService:
    """Собрать сценарий с фейковыми портами."""
    return UserMCPChangeService(service=catalog, runtime_cache=cache)


async def test_every_mcp_mutation_invalidates_agent_cache() -> None:
    """Каждая успешная правка каталога сбрасывает граф пользователя."""
    catalog = _Catalog()
    cache = _Cache()
    changes = _service(catalog, cache)

    await changes.add_server(AddUserMCPServerCommand(user_id=_USER, name='example', url='https://mcp.example.test'))
    await changes.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id='srv-1'))
    await changes.save_token(SaveUserMCPTokenCommand(user_id=_USER, server_id='srv-1', token='secret'))  # noqa: S106
    await changes.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id='srv-1', tool_name='search', enabled=True)
    )
    await changes.set_server_enabled(SetMCPServerEnabledCommand(user_id=_USER, server_id='srv-1', enabled=False))
    await changes.set_egress(SetMCPEgressCommand(user_id=_USER, server_id='srv-1', allow=True))

    assert catalog.calls == [
        'add_server',
        'refresh_tools',
        'save_token',
        'set_tool_enabled',
        'set_server_enabled',
        'set_egress',
    ]
    assert cache.invalidated == [_USER] * 6


async def test_failed_mutation_does_not_invalidate_cache() -> None:
    """Отказ discovery или владельца не должен сбрасывать рабочий набор tools."""
    catalog = _Catalog()
    catalog.failure = InvalidCommandError('сервер недоступен')
    cache = _Cache()
    changes = _service(catalog, cache)

    with pytest.raises(InvalidCommandError):
        await changes.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id='srv-1'))

    assert cache.invalidated == []


async def test_delete_server_invalidates_cache() -> None:
    """Удаление сервера делегирует отзыв токена каталогу и сбрасывает кэш графов."""
    catalog = _Catalog()
    cache = _Cache()
    changes = _service(catalog, cache)

    await changes.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id='srv-1'))

    assert catalog.calls == ['delete_server']
    assert cache.invalidated == [_USER]
