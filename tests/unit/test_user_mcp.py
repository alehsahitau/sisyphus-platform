# ruff: noqa: S106 - тестовые токены не являются секретами
"""Пользовательские MCP-коннекторы: валидация, каталог и подтверждение."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from src.application.errors import InvalidCommandError, MCPUnavailableError, NotFoundError
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    RefreshUserMCPToolsCommand,
    SetMCPEgressCommand,
    SetMCPServerEnabledCommand,
    SetMCPToolEnabledCommand,
    UserMCPServersQuery,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.domain.mcp import (
    DiscoveredMCPTool,
    MCPToolRisk,
    UserMCPServerStatus,
    classify_tool_risk,
    normalize_server_name,
    validate_server_url,
)
from tests.support.secrets import build_test_secrets_service
from tests.support.storage import CountingUserMCPRepository, InMemoryUserMCPRepository

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_mcp'


class _Discovery:
    """Фейковый discovery: каталог задаётся тестом."""

    def __init__(self, tools: list[DiscoveredMCPTool] | None = None, *, fail: bool = False) -> None:
        self.tools = tools or []
        self.fail = fail
        self.calls: list[tuple[str, Any]] = []

    async def list_tools(self, *, url: str, token: Any = None, allowed_hosts: object = ()) -> list[DiscoveredMCPTool]:
        self.calls.append((url, token))
        if self.fail:
            raise RuntimeError('boom')
        return list(self.tools)


def _service(
    discovery: _Discovery,
    *,
    enabled: bool = True,
    repository: InMemoryUserMCPRepository | None = None,
) -> UserMCPService:
    return UserMCPService(
        repository=repository if repository is not None else InMemoryUserMCPRepository(),
        discovery=discovery,
        policy=UserMCPPolicy(enabled=enabled, max_servers_per_user=2, max_tools_per_server=3),
        clock=lambda: _NOW,
        secrets=build_test_secrets_service(),
    )


def _tools() -> list[DiscoveredMCPTool]:
    return [
        DiscoveredMCPTool(name='list_jobs', description='Список задач', input_schema={'type': 'object'}),
        DiscoveredMCPTool(name='delete_job', description='Удалить задачу', input_schema={'type': 'object'}),
        DiscoveredMCPTool(name='custom_action', description='', input_schema={'type': 'object'}),
    ]


@pytest.mark.parametrize(
    ('unsafe', 'message'),
    [
        ('http://mcp.example.com/mcp', 'Пользовательский MCP-сервер должен использовать HTTPS.'),
        ('https://localhost/mcp', 'Локальные и внутренние адреса запрещены.'),
        ('https://127.0.0.1/mcp', 'Приватные, loopback и link-local адреса запрещены.'),
        ('https://10.0.0.5/mcp', 'Приватные, loopback и link-local адреса запрещены.'),
        ('https://169.254.169.254/latest', 'Приватные, loopback и link-local адреса запрещены.'),
        ('https://user:pass@mcp.example.com/mcp', 'URL не должен содержать логин или пароль.'),
        ('https://mcp.example.com/mcp#frag', 'URL MCP-сервера не должен содержать fragment.'),
        ('https://metadata.google.internal/mcp', 'Локальные и внутренние адреса запрещены.'),
    ],
)
def test_url_must_be_public_https(unsafe: str, message: str) -> None:
    """HTTP, localhost и приватные адреса запрещены (SSRF), причина названа точно."""
    assert validate_server_url('https://mcp.example.com/mcp') == 'https://mcp.example.com/mcp'
    with pytest.raises(ValueError, match=rf'^{re.escape(message)}$'):
        validate_server_url(unsafe)


def test_server_name_and_risk_classification() -> None:
    """Имя нормализуется, риск неизвестного инструмента — `write`."""
    assert normalize_server_name(' My_Server ') == 'my_server'
    with pytest.raises(
        ValueError,
        match=r'^Имя сервера: 1–32 символа, только a-z, 0-9, «_» и «-», начинается с буквы или цифры\.$',
    ):
        normalize_server_name('Плохое имя')
    assert classify_tool_risk('list_jobs') is MCPToolRisk.READ
    assert classify_tool_risk('update_record') is MCPToolRisk.WRITE
    assert classify_tool_risk('delete_account') is MCPToolRisk.DESTRUCTIVE
    assert classify_tool_risk('do_something') is MCPToolRisk.WRITE


async def test_add_server_discovers_tools_as_pending() -> None:
    """Discovery выполняется до сохранения; инструменты ждут подтверждения."""
    discovery = _Discovery(_tools())
    service = _service(discovery)

    view = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp', token='mcp-test-token')
    )

    assert [tool.name for tool in view.tools] == ['list_jobs', 'delete_job', 'custom_action']
    assert all(tool.enabled is False for tool in view.tools)
    assert {tool.risk for tool in view.tools} == {'read', 'destructive', 'write'}
    called_url, called_token = discovery.calls[0]
    assert called_url == 'https://mcp.example.com/mcp'
    assert called_token is not None
    assert called_token.reveal() == 'mcp-test-token'
    assert await service.exposed_tools(_USER) == []


async def test_add_server_errors_and_limits() -> None:
    """Ошибка discovery не создаёт сервер; лимит и дубликат имени отклоняются."""
    service = _service(_Discovery(fail=True))
    with pytest.raises(MCPUnavailableError):
        await service.add_server(AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp'))
    assert await service.list_servers(UserMCPServersQuery(user_id=_USER)) == []

    service = _service(_Discovery(_tools()))
    await service.add_server(AddUserMCPServerCommand(user_id=_USER, name='one', url='https://a.example.com/mcp'))
    with pytest.raises(InvalidCommandError):
        await service.add_server(AddUserMCPServerCommand(user_id=_USER, name='one', url='https://b.example.com/mcp'))
    await service.add_server(AddUserMCPServerCommand(user_id=_USER, name='two', url='https://b.example.com/mcp'))
    with pytest.raises(InvalidCommandError):
        await service.add_server(AddUserMCPServerCommand(user_id=_USER, name='three', url='https://c.example.com/mcp'))

    disabled = _service(_Discovery(_tools()), enabled=False)
    with pytest.raises(InvalidCommandError):
        await disabled.add_server(AddUserMCPServerCommand(user_id=_USER, name='x', url='https://a.example.com/mcp'))


async def test_disabled_connectors_error_has_no_missing_config_path() -> None:
    """Выключенный слой объясняется настройкой установки, без пути к отсутствующему файлу."""
    # Arrange
    service = _service(_Discovery(_tools()), enabled=False)

    # Act / Assert
    with pytest.raises(InvalidCommandError) as exc_info:
        await service.add_server(AddUserMCPServerCommand(user_id=_USER, name='x', url='https://a.example.com/mcp'))
    message = str(exc_info.value)
    assert 'config/' not in message
    assert 'настройкой установки' in message


async def test_confirm_tool_enables_exposure_and_bumps_revision() -> None:
    """Подтверждённый инструмент попадает в снимок запуска, ревизия растёт."""
    service = _service(_Discovery(_tools()))
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    updated = await service.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id=server.server_id, tool_name='list_jobs', enabled=True)
    )

    assert updated.revision > server.revision
    exposed = await service.exposed_tools(_USER)
    assert [item.tool.name for item in exposed] == ['list_jobs']
    assert exposed[0].server_name == 'jobs'


async def test_refresh_resets_confirmation_only_on_schema_change() -> None:
    """Та же схема сохраняет подтверждение; изменённая — требует повторного."""
    discovery = _Discovery(_tools())
    service = _service(discovery)
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    await service.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id=server.server_id, tool_name='list_jobs', enabled=True)
    )

    refreshed = await service.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id=server.server_id))
    assert next(tool for tool in refreshed.tools if tool.name == 'list_jobs').enabled is True

    discovery.tools = [
        DiscoveredMCPTool(name='list_jobs', description='', input_schema={'type': 'object', 'properties': {}})
    ]
    refreshed = await service.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id=server.server_id))
    assert next(tool for tool in refreshed.tools if tool.name == 'list_jobs').enabled is False
    assert await service.exposed_tools(_USER) == []


async def test_refresh_failure_marks_server_error() -> None:
    """Недоступный сервер помечается `error`, инструменты не теряются."""
    discovery = _Discovery(_tools())
    service = _service(discovery)
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    discovery.fail = True

    with pytest.raises(MCPUnavailableError):
        await service.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id=server.server_id))

    views = await service.list_servers(UserMCPServersQuery(user_id=_USER))
    assert views[0].status == 'error'
    assert views[0].last_error


async def test_server_toggle_egress_and_delete() -> None:
    """Выключение убирает инструменты из снимка; egress и удаление работают."""
    service = _service(_Discovery(_tools()))
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    await service.set_tool_enabled(
        SetMCPToolEnabledCommand(user_id=_USER, server_id=server.server_id, tool_name='list_jobs', enabled=True)
    )
    await service.set_egress(SetMCPEgressCommand(user_id=_USER, server_id=server.server_id, allow=True))
    assert (await service.exposed_tools(_USER))[0].allow_data_egress is True

    await service.set_server_enabled(
        SetMCPServerEnabledCommand(user_id=_USER, server_id=server.server_id, enabled=False)
    )
    assert await service.exposed_tools(_USER) == []
    views = await service.list_servers(UserMCPServersQuery(user_id=_USER))
    assert views[0].status is UserMCPServerStatus.DISABLED.value

    await service.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id=server.server_id))
    assert await service.list_servers(UserMCPServersQuery(user_id=_USER)) == []


async def test_foreign_server_is_not_found() -> None:
    """Чужой сервер не читается и не меняется."""
    service = _service(_Discovery(_tools()))
    server = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    with pytest.raises(NotFoundError):
        await service.set_tool_enabled(
            SetMCPToolEnabledCommand(user_id='other', server_id=server.server_id, tool_name='list_jobs', enabled=True)
        )


async def test_list_servers_reads_catalogs_in_one_query() -> None:
    """Каталог всех серверов читается одним запросом: число обращений не зависит от их количества."""
    # Arrange: у пользователя два сервера с каталогами.
    repository = CountingUserMCPRepository()
    service = _service(_Discovery(_tools()), repository=repository)
    first = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    second = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='news', url='https://news.example.com/mcp')
    )
    repository.single_calls.clear()
    repository.batch_calls.clear()

    # Act: построение представления всех серверов.
    views = await service.list_servers(UserMCPServersQuery(user_id=_USER))

    # Assert: один пакетный запрос, поштучных чтений нет, каталоги на месте.
    assert {view.name for view in views} == {'jobs', 'news'}
    assert [len(view.tools) for view in views] == [3, 3]
    assert len(repository.batch_calls) == 1
    assert sorted(repository.batch_calls[0]) == sorted([first.server_id, second.server_id])
    assert repository.single_calls == []
