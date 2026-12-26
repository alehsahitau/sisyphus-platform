"""TTL-кэш снимка каталога MCP: меньше SQL без ослабления отзыва."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import InMemoryUserMCPRepository

from src.application.errors import MCPUnavailableError
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    RefreshUserMCPToolsCommand,
    SetMCPToolEnabledCommand,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.domain.mcp import DiscoveredMCPTool

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_cache'


class _Discovery:
    """Фейковый discovery с одним подтверждаемым инструментом."""

    def __init__(self) -> None:
        self.fail = False
        self.tools = [
            DiscoveredMCPTool(name='list_jobs', description='Список задач', input_schema={'type': 'object'}),
            DiscoveredMCPTool(name='delete_job', description='Удалить задачу', input_schema={'type': 'object'}),
        ]

    async def list_tools(
        self, *, url: str, token: object | None = None, allowed_hosts: object = ()
    ) -> list[DiscoveredMCPTool]:
        del url, token, allowed_hosts
        if self.fail:
            raise RuntimeError('server down')
        return list(self.tools)


class _CountingRepository(InMemoryUserMCPRepository):
    """Считает полные чтения снимка каталога."""

    def __init__(self) -> None:
        super().__init__()
        self.exposed_calls = 0
        self.fail_exposed = False

    async def list_exposed(self, *, user_id: str) -> list[Any]:
        self.exposed_calls += 1
        if self.fail_exposed:
            raise RuntimeError('db down')
        return await super().list_exposed(user_id=user_id)


async def _service(
    repository: _CountingRepository,
    now: list[float],
    *,
    ttl: float = 5.0,
    discovery: _Discovery | None = None,
) -> tuple[UserMCPService, str]:
    """Поднять сервер с подтверждённым инструментом и сбросить счётчик."""
    service = UserMCPService(
        repository=repository,
        discovery=discovery or _Discovery(),
        policy=UserMCPPolicy(enabled=True),
        clock=lambda: _NOW,
        catalog_cache_ttl_sec=ttl,
        monotonic=lambda: now[0],
    )
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    await service.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id=server.server_id, tool_name='list_jobs', enabled=True)
    )
    repository.exposed_calls = 0
    return service, server.server_id


async def test_exposed_tools_and_tool_allowed_reuse_snapshot_until_ttl() -> None:
    """Повторный resolve и проверка гранта не читают полный join на каждый вызов."""
    # Arrange
    repository = _CountingRepository()
    now = [100.0]
    service, server_id = await _service(repository, now)

    # Act
    first = await service.exposed_tools(_USER)
    second = await service.exposed_tools(_USER)
    allowed = await service.tool_allowed(_USER, server_id, 'list_jobs')
    denied = await service.tool_allowed(_USER, server_id, 'delete_job')

    # Assert
    assert [item.tool.name for item in first] == ['list_jobs']
    assert [item.tool.name for item in second] == ['list_jobs']
    assert allowed is True
    assert denied is False
    assert repository.exposed_calls == 1

    # Act: TTL истёк — снимок перечитывается.
    now[0] += 5.1
    still_allowed = await service.tool_allowed(_USER, server_id, 'list_jobs')

    # Assert
    assert still_allowed is True
    assert repository.exposed_calls == 2


async def test_mutation_invalidates_snapshot_immediately() -> None:
    """Отзыв инструмента в этом процессе виден без ожидания TTL."""
    # Arrange
    repository = _CountingRepository()
    now = [100.0]
    service, server_id = await _service(repository, now)
    assert await service.tool_allowed(_USER, server_id, 'list_jobs') is True

    # Act
    await service.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id=server_id, tool_name='list_jobs', enabled=False)
    )
    allowed = await service.tool_allowed(_USER, server_id, 'list_jobs')

    # Assert
    assert allowed is False
    assert repository.exposed_calls == 2


async def test_invalidate_drops_snapshot_for_provider_cache_reset() -> None:
    """Явный `invalidate` провайдера сбрасывает и каталожный снимок."""
    # Arrange
    repository = _CountingRepository()
    now = [100.0]
    service, _server_id = await _service(repository, now)
    await service.exposed_tools(_USER)

    # Act
    service.invalidate(_USER)
    await service.exposed_tools(_USER)

    # Assert
    assert repository.exposed_calls == 2


async def test_refresh_failure_marks_server_error_and_invalidates_cache() -> None:
    """Неудачный refresh переводит сервер в error и сразу убирает снимок."""
    # Arrange
    repository = _CountingRepository()
    now = [100.0]
    discovery = _Discovery()
    service, server_id = await _service(repository, now, discovery=discovery)
    assert await service.tool_allowed(_USER, server_id, 'list_jobs') is True
    discovery.fail = True

    # Act
    with pytest.raises(MCPUnavailableError):
        await service.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id=server_id))

    # Assert
    assert await service.tool_allowed(_USER, server_id, 'list_jobs') is False
    assert repository.exposed_calls == 2


async def test_expired_snapshot_read_failure_is_fail_closed() -> None:
    """Сбой чтения после TTL не отдаёт устаревший снимок как свежий."""
    # Arrange
    repository = _CountingRepository()
    now = [100.0]
    service, server_id = await _service(repository, now)
    assert await service.tool_allowed(_USER, server_id, 'list_jobs') is True
    repository.fail_exposed = True
    now[0] += 5.1

    # Act / Assert
    with pytest.raises(RuntimeError, match='db down'):
        await service.tool_allowed(_USER, server_id, 'list_jobs')
    assert repository.exposed_calls == 2


async def test_disabled_policy_does_not_read_catalog_cache() -> None:
    """Выключенная политика отказывает без чтения каталога."""
    # Arrange
    repository = _CountingRepository()
    service = UserMCPService(
        repository=repository,
        discovery=_Discovery(),
        policy=UserMCPPolicy(enabled=False),
        clock=lambda: _NOW,
    )

    # Act
    exposed = await service.exposed_tools(_USER)
    allowed = await service.tool_allowed(_USER, 'srv-1', 'list_jobs')

    # Assert
    assert exposed == []
    assert allowed is False
    assert repository.exposed_calls == 0
