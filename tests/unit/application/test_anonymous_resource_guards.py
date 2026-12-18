"""Анонимный principal в пользовательских сценариях: отказ до записи."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from tests.support.storage import (
    InMemoryMemoryRepository,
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
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ForgetAllMemoryCommand,
    ListMemoriesQuery,
    ProposeMemoryCommand,
    SearchMemoryQuery,
    SetMemoryControlsCommand,
)
from src.application.memory.service import MemoryPolicy, MemoryService
from src.domain.memory import AssertionMode, MemoryOrigin, ScopeType

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


class _Discovery:
    """MCP discovery-заглушка: анонимное добавление не должно её вызывать."""

    def __init__(self) -> None:
        self.calls = 0

    async def list_tools(self, *, url: str, token: str | None) -> list[Any]:
        del url, token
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


async def test_memory_requires_owner() -> None:
    """Аноним не пишет и не читает память."""
    repository = InMemoryMemoryRepository()
    service = MemoryService(
        repository=repository,
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            episodic_enabled=True,
            semantic_candidates_enabled=True,
        ),
        clock=lambda: _NOW,
    )
    memory_id = uuid4()

    with pytest.raises(InvalidCommandError):
        await service.propose(
            ProposeMemoryCommand(
                user_id='',
                slot_key='task.output_format',
                value='markdown',
                origin_type=MemoryOrigin.USER_MESSAGE,
                assertion_mode=AssertionMode.EXPLICIT,
                scope_type=ScopeType.GLOBAL,
                source_segment_id='seg-anon',
            )
        )
    with pytest.raises(InvalidCommandError):
        await service.confirm(ConfirmMemoryCommand(user_id='', memory_id=memory_id))
    with pytest.raises(InvalidCommandError):
        await service.delete(DeleteMemoryCommand(user_id='', memory_id=memory_id))
    with pytest.raises(InvalidCommandError):
        await service.forget_all(ForgetAllMemoryCommand(user_id=''))
    with pytest.raises(InvalidCommandError):
        await service.set_controls(SetMemoryControlsCommand(user_id='', read_paused=True, write_paused=True))
    with pytest.raises(InvalidCommandError):
        await service.search(SearchMemoryQuery(user_id='', query='markdown'))
    with pytest.raises(InvalidCommandError):
        await service.list_memories(ListMemoriesQuery(user_id=''))
    with pytest.raises(InvalidCommandError):
        await service.build_context(user_id='')

    assert await repository.list_records(user_id='', include_history=True) == []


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
