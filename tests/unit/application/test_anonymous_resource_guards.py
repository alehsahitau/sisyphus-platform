"""Анонимный principal в новых пользовательских сценариях: отказ до записи."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
    InMemoryUserLLMProviderRepository,
    InMemoryUserMCPRepository,
)

from src.application.errors import InvalidCommandError
from src.application.llm.dto import AddUserLLMProviderCommand
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    SetMCPToolEnabledCommand,
    UserMCPServersQuery,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.application.memory_workspace.inbox import MemoryInboxService
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.user_skills import UserSkillFields, UserSkillsService

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


class _Discovery:
    """MCP discovery-заглушка: анонимное добавление не должно её вызывать."""

    def __init__(self) -> None:
        self.calls = 0

    async def list_tools(self, *, url: str, token: object | None = None, allowed_hosts: object = ()) -> list[Any]:
        del url, token, allowed_hosts
        self.calls += 1
        return []


async def test_llm_provider_requires_owner() -> None:
    """Пустой владелец не создаёт провайдера и не читает каталог."""
    repository = InMemoryUserLLMProviderRepository()
    service = UserLLMProviderService(
        repository=repository,
        policy=UserLLMProviderPolicy(enabled=True),
        clock=lambda: _NOW,
    )

    with pytest.raises(InvalidCommandError):
        await service.add(
            AddUserLLMProviderCommand(
                user_id='',
                label='Anon',
                base_url='https://llm.example.com/v1',
                compatibility='openai_chat',
                default_model='m',
                models=('m',),
            )
        )
    with pytest.raises(InvalidCommandError):
        await service.list_providers(user_id='')

    assert await repository.list_for_user(user_id='') == []


@pytest.mark.parametrize('user_id', ['', ' ', 'u1/../u2', 'u1\\u2', '.', '..', 'u\x001'])
async def test_memory_workspace_and_inbox_require_safe_owner(user_id: str) -> None:
    """Небезопасный/пустой владелец отклоняется до записи в S3 и PostgreSQL."""
    policy = FileMemoryPolicy(enabled=True)
    repository = InMemoryMemoryWorkspaceRepository()
    content = InMemoryMemoryContent()
    workspace = MemoryWorkspaceService(repository=repository, content=content, policy=policy, clock=lambda: _NOW)
    inbox = MemoryInboxService(repository=repository, content=content, policy=policy, clock=lambda: _NOW)

    with pytest.raises(InvalidCommandError):
        await workspace.get_state(user_id)
    with pytest.raises(InvalidCommandError):
        await workspace.save_file(user_id, path='MEMORY.md', content='x', expected_revision=None)
    with pytest.raises(InvalidCommandError):
        await workspace.delete_file(user_id, path='MEMORY.md', expected_revision=None)
    with pytest.raises(InvalidCommandError):
        await workspace.set_controls(user_id, read_paused=True)
    with pytest.raises(InvalidCommandError):
        await workspace.forget_all(user_id)
    with pytest.raises(InvalidCommandError):
        await inbox.add_note(user_id, 'note')
    with pytest.raises(InvalidCommandError):
        await inbox.list_items(user_id)
    with pytest.raises(InvalidCommandError):
        await inbox.discard(user_id, '00000000-0000-0000-0000-000000000001')
    with pytest.raises(InvalidCommandError):
        await inbox.clear_all(user_id)

    assert repository.states == {}
    assert repository.events == []
    assert content.objects == {}


async def test_user_skills_require_safe_owner() -> None:
    """Пользовательские скиллы отклоняют анонимный/небезопасный principal до S3."""
    policy = FileMemoryPolicy(enabled=True)
    content = InMemoryMemoryContent()
    service = UserSkillsService(content, policy)
    fields = UserSkillFields(
        name='План интервью',
        description='Готовит вопросы к интервью.',
        when_to_use='Перед интервью',
        when_not_to_use='Нет данных',
        steps=('Собрать факты',),
        boundaries='Не менять заметки',
        verification='Сверить с фактами',
    )

    with pytest.raises(InvalidCommandError):
        await service.list_skills('')
    with pytest.raises(InvalidCommandError):
        await service.save_skill('', fields=fields)
    with pytest.raises(InvalidCommandError):
        await service.delete_skill('', 'plan-interview')

    assert content.objects == {}


async def test_mcp_requires_owner_before_discovery() -> None:
    """Анонимный MCP-вызов отклоняется до discovery и без мутаций."""
    discovery = _Discovery()
    service = UserMCPService(
        repository=InMemoryUserMCPRepository(),
        discovery=discovery,
        policy=UserMCPPolicy(enabled=True),
        clock=lambda: _NOW,
    )

    with pytest.raises(InvalidCommandError):
        await service.add_server(AddUserMCPServerCommand(user_id='', name='anon', url='https://mcp.example.com/mcp'))
    assert discovery.calls == 0
    with pytest.raises(InvalidCommandError):
        await service.list_servers(UserMCPServersQuery(user_id=''))
    with pytest.raises(InvalidCommandError):
        await service.exposed_tools('')
    with pytest.raises(InvalidCommandError):
        await service.set_tool_enabled(
            SetMCPToolEnabledCommand(user_id='', server_id='srv', tool_name='list_jobs', enabled=True)
        )
