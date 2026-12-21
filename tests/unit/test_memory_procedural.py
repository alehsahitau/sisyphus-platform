"""Procedural memory: правила процесса, подтверждение, контекст и запрет pin."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from src.application.errors import InvalidCommandError
from src.application.memory.dto import (
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ListMemoriesQuery,
    ProposeProcedureCommand,
    ReviseMemoryCommand,
    SearchMemoryQuery,
    SetPinnedCommand,
)
from src.application.memory.service import MemoryPolicy, MemoryService
from src.bootstrap.tools.memory_tools import build_memory_tools
from src.domain.memory import MemoryKind, MemoryStatus
from tests.support.storage import (
    InMemoryMemoryJobRepository,
    InMemoryMemoryRepository,
)

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_proc'


def _service(*, enabled: bool = True) -> MemoryService:
    """Собрать сервис с procedural-флагом."""
    return MemoryService(
        repository=InMemoryMemoryRepository(),
        jobs=InMemoryMemoryJobRepository(),
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            procedural_enabled=enabled,
        ),
        clock=lambda: _NOW,
    )


async def test_procedure_is_candidate_until_confirmed() -> None:
    """Правило не применяется без подтверждения."""
    service = _service()
    candidate = await service.propose_procedure(
        ProposeProcedureCommand(user_id=_USER, content='Сначала давай краткий вывод.')
    )

    assert candidate.kind is MemoryKind.PROCEDURAL
    assert candidate.status is MemoryStatus.CANDIDATE
    assert (await service.build_context(user_id=_USER)).procedures == ()

    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    context = await service.build_context(user_id=_USER)

    assert active.status is MemoryStatus.ACTIVE
    assert context.procedures[0]['content'] == 'Сначала давай краткий вывод.'
    assert context.is_empty is False
    assert 'procedures' in context.manifest


async def test_procedure_is_searchable_and_editable() -> None:
    """Правило доступно поиску и исправляется новой ревизией."""
    service = _service()
    candidate = await service.propose_procedure(
        ProposeProcedureCommand(user_id=_USER, content='Сначала краткий вывод.')
    )
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))

    items, _, status = await service.search(SearchMemoryQuery(user_id=_USER, query='краткий'))
    assert status == 'ok'
    assert [item.kind for item in items] == [MemoryKind.PROCEDURAL]

    revised = await service.revise(
        ReviseMemoryCommand(
            user_id=_USER,
            memory_id=active.memory_id,
            expected_revision=active.revision,
            value=None,
            content='Сначала краткий вывод, затем детали.',
        )
    )
    assert revised.content == 'Сначала краткий вывод, затем детали.'
    assert (await service.build_context(user_id=_USER)).procedures[0]['content'] == revised.content


async def test_procedure_cannot_be_pinned_and_can_be_deleted() -> None:
    """Правило нельзя закрепить; удаление убирает его из контекста."""
    service = _service()
    candidate = await service.propose_procedure(ProposeProcedureCommand(user_id=_USER, content='Не предлагать офис.'))
    active = await service.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))

    with pytest.raises(InvalidCommandError):
        await service.set_pinned(SetPinnedCommand(user_id=_USER, memory_id=active.memory_id, pinned=True))

    await service.delete(DeleteMemoryCommand(user_id=_USER, memory_id=active.memory_id))
    assert (await service.build_context(user_id=_USER)).procedures == ()
    assert await service.list_memories(ListMemoriesQuery(user_id=_USER)) == []


async def test_procedure_disabled_flag_rejects_proposal() -> None:
    """При выключенном procedural-флаге правило не создаётся."""
    service = _service(enabled=False)

    with pytest.raises(InvalidCommandError):
        await service.propose_procedure(ProposeProcedureCommand(user_id=_USER, content='Правило'))


async def test_propose_procedure_tool_creates_candidate() -> None:
    """Агентский инструмент создаёт только кандидата."""
    service = _service()
    tool = {item.name: item for item in build_memory_tools(service=service)}['propose_procedure']

    envelope = await tool.ainvoke(
        {'content': 'Сначала уточняй ограничения.'},
        config={'configurable': {'user_id': _USER, 'run_id': 'run-1'}},
    )

    assert envelope['status'] == 'ok'
    assert envelope['data']['status'] == 'candidate'
    assert (await service.build_context(user_id=_USER)).procedures == ()


async def test_propose_procedure_is_idempotent_within_run() -> None:
    """Повтор инструмента в одном run возвращает того же кандидата."""
    service = _service()
    tool = {item.name: item for item in build_memory_tools(service=service)}['propose_procedure']
    config: RunnableConfig = {'configurable': {'user_id': _USER, 'run_id': 'run-1'}}

    first = await tool.ainvoke({'content': 'Сначала краткий вывод.'}, config=config)
    second = await tool.ainvoke({'content': 'Сначала краткий вывод.'}, config=config)

    assert second['data']['memory_id'] == first['data']['memory_id']
    assert len(await service.list_memories(ListMemoriesQuery(user_id=_USER))) == 1


async def test_propose_procedure_dedup_keeps_distinct_runs_apart() -> None:
    """Разные run — разные сегменты: дедуп не склеивает независимые запуски."""
    service = _service()
    tool = {item.name: item for item in build_memory_tools(service=service)}['propose_procedure']

    first = await tool.ainvoke(
        {'content': 'Сначала краткий вывод.'},
        config={'configurable': {'user_id': _USER, 'run_id': 'run-1'}},
    )
    second = await tool.ainvoke(
        {'content': 'Сначала краткий вывод.'},
        config={'configurable': {'user_id': _USER, 'run_id': 'run-2'}},
    )

    assert second['data']['memory_id'] != first['data']['memory_id']
    assert len(await service.list_memories(ListMemoriesQuery(user_id=_USER))) == 2
