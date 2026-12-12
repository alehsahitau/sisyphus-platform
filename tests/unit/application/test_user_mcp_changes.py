"""Оркестрация изменений MCP: кэш графов и сессионные ключи."""

from __future__ import annotations

import logging

import pytest

from src.application.errors import InvalidCommandError
from src.application.mcp.changes import UserMCPChangeService
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    MCPServerView,
    RefreshUserMCPToolsCommand,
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


class _Credentials:
    """Фейк сессионных ключей MCP."""

    def __init__(self) -> None:
        self.servers: list[tuple[str, str]] = []
        self.failure: Exception | None = None

    async def clear_server(self, *, user_id: str, server_id: str) -> None:
        if self.failure is not None:
            raise self.failure
        self.servers.append((user_id, server_id))

    async def clear_user(self, user_id: str) -> None:
        return None


def _service(catalog: _Catalog, cache: _Cache, credentials: _Credentials | None = None) -> UserMCPChangeService:
    """Собрать сценарий с фейковыми портами."""
    return UserMCPChangeService(
        service=catalog,
        runtime_cache=cache,
        credentials=credentials or _Credentials(),
    )


async def test_every_mcp_mutation_invalidates_agent_cache() -> None:
    """Каждая успешная правка каталога сбрасывает граф пользователя."""
    catalog = _Catalog()
    cache = _Cache()
    changes = _service(catalog, cache)

    await changes.add_server(AddUserMCPServerCommand(user_id=_USER, name='example', url='https://mcp.example.test'))
    await changes.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id='srv-1'))
    await changes.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id='srv-1', tool_name='search', enabled=True)
    )
    await changes.set_server_enabled(SetMCPServerEnabledCommand(user_id=_USER, server_id='srv-1', enabled=False))
    await changes.set_egress(SetMCPEgressCommand(user_id=_USER, server_id='srv-1', allow=True))

    assert catalog.calls == [
        'add_server',
        'refresh_tools',
        'set_tool_enabled',
        'set_server_enabled',
        'set_egress',
    ]
    assert cache.invalidated == [_USER] * 5


async def test_failed_mutation_does_not_invalidate_cache() -> None:
    """Отказ discovery или владельца не должен сбрасывать рабочий набор tools."""
    catalog = _Catalog()
    catalog.failure = InvalidCommandError('сервер недоступен')
    cache = _Cache()
    changes = _service(catalog, cache)

    with pytest.raises(InvalidCommandError):
        await changes.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id='srv-1'))

    assert cache.invalidated == []


async def test_delete_server_clears_credentials_and_invalidates_cache() -> None:
    """Удаление сервера убирает и ключи, привязанные к нему."""
    catalog = _Catalog()
    cache = _Cache()
    credentials = _Credentials()
    changes = _service(catalog, cache, credentials)

    await changes.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id='srv-1'))

    assert catalog.calls == ['delete_server']
    assert cache.invalidated == [_USER]
    assert credentials.servers == [(_USER, 'srv-1')]


async def test_delete_server_survives_credential_cleanup_failure() -> None:
    """Сбой очистки ключей не отменяет уже выполненное удаление сервера."""
    catalog = _Catalog()
    cache = _Cache()
    credentials = _Credentials()
    credentials.failure = RuntimeError('secret store unavailable')
    changes = _service(catalog, cache, credentials)

    await changes.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id='srv-1'))

    assert catalog.calls == ['delete_server']
    assert cache.invalidated == [_USER]


async def test_delete_server_logs_credential_cleanup_failure(caplog: pytest.LogCaptureFixture) -> None:
    """Отказ очистки ключей виден как ERROR с причиной, а не теряется."""
    catalog = _Catalog()
    cache = _Cache()
    credentials = _Credentials()
    credentials.failure = RuntimeError('secret store unavailable')
    changes = _service(catalog, cache, credentials)

    with caplog.at_level(logging.ERROR):
        await changes.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id='srv-1'))

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert any(record.getMessage() == 'ключи удалённого MCP-сервера не очищены' for record in errors)
    assert any(getattr(record, 'error_type', '') == 'RuntimeError' for record in errors)


async def test_delete_server_clears_credentials_when_cache_fails() -> None:
    """Сбой инвалидации кэша не оставляет ключи удалённого сервера в памяти."""
    catalog = _Catalog()
    cache = _Cache()
    cache.failure = RuntimeError('cache unavailable')
    credentials = _Credentials()
    changes = _service(catalog, cache, credentials)

    with pytest.raises(RuntimeError):
        await changes.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id='srv-1'))

    assert credentials.servers == [(_USER, 'srv-1')]
