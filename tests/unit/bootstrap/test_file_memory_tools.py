"""Инструменты файловой памяти: поиск по активным файлам и заметка в inbox."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from src.agent_core.agents.settings import AgentCapabilities, PreActionReviewerSpec
from src.application.memory_workspace.inbox import MemoryInboxService
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.application.tool_events import tool_affects
from src.bootstrap.tools.file_memory_tools import build_file_memory_tools
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.bootstrap.tools.tool_catalog import HITL_EXEMPT_SIDE_EFFECTS, TOOL_CRITICALITY, side_effect_tool_names
from tests.support.storage.memory_workspace_store import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
)

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
_CONFIG: Any = {'configurable': {'user_id': 'u1', 'run_id': 'run-1'}}


def _stack(
    *,
    policy: FileMemoryPolicy | None = None,
    content: InMemoryMemoryContent | None = None,
) -> tuple[MemoryWorkspaceService, MemoryInboxService, Any, InMemoryMemoryContent]:
    repo = InMemoryMemoryWorkspaceRepository()
    store = content or InMemoryMemoryContent()
    effective = policy or FileMemoryPolicy(enabled=True, inbox_max_items=2)
    workspace = MemoryWorkspaceService(repository=repo, content=store, policy=effective, clock=lambda: _NOW)
    inbox = MemoryInboxService(repository=repo, content=store, policy=effective, clock=lambda: _NOW)
    return workspace, inbox, repo, store


async def _seeded() -> tuple[dict[str, Any], MemoryWorkspaceService, MemoryInboxService, Any, InMemoryMemoryContent]:
    workspace, inbox, repo, store = _stack()
    await workspace.save_file(
        user_id='u1',
        path='MEMORY.md',
        content='# Заметки\nПлан проекта\nЦель: завершить проект\n',
        expected_revision=None,
    )
    await workspace.save_file(
        user_id='u1',
        path='topics/notes.md',
        content='Тема: сроки\nПлан: этапы\n',
        expected_revision=1,
    )
    tools = {tool.name: tool for tool in build_file_memory_tools(workspace=workspace, inbox=inbox)}
    return tools, workspace, inbox, repo, store


def test_tool_names_bundles_and_policy_catalogue() -> None:
    main = BUNDLES['assistant']
    assert {'search_memory', 'propose_memory_note'} <= set(main)
    assert {'propose_memory', 'propose_procedure'}.isdisjoint(main)
    research = BUNDLES['research_assistant']
    assert {'search_memory', 'propose_memory_note', 'propose_memory', 'propose_procedure'}.isdisjoint(research)
    assert TOOL_CRITICALITY['propose_memory_note'] == 'side-effect'
    assert 'propose_memory_note' in HITL_EXEMPT_SIDE_EFFECTS
    assert 'propose_memory_note' in side_effect_tool_names()
    assert tool_affects('propose_memory_note') == 'memory'
    with pytest.raises(ValueError, match='propose_memory_note'):
        AgentCapabilities(
            retryable_tools=('propose_memory_note',),
            side_effect_tools=side_effect_tool_names(),
        )
    with pytest.raises(ValueError, match='наследовать write-инструменты'):
        PreActionReviewerSpec(
            name='reviewer_probe',
            description='Проверка наследования.',
            system_prompt='Ты ревьюер.',
            inherit_tools=True,
            inherit_tool_names=('propose_memory_note',),
            capabilities=AgentCapabilities(side_effect_tools=side_effect_tool_names()),
        )


def test_file_memory_tools_have_only_new_names() -> None:
    workspace, inbox, _repo, _store = _stack()
    names = {tool.name for tool in build_file_memory_tools(workspace=workspace, inbox=inbox)}

    assert names == {'search_memory', 'propose_memory_note'}


async def test_search_memory_finds_files_with_virtual_paths_and_revision() -> None:
    tools, workspace, _inbox, _repo, _store = await _seeded()

    envelope = await tools['search_memory'].ainvoke({'query': 'план', 'limit': 5}, config=_CONFIG)

    assert envelope['status'] == 'ok'
    data = envelope['data']
    assert data['memory_revision'] == 2
    assert data['degradation_status'] == 'ok'
    paths = [item['path'] for item in data['items']]
    assert paths == ['MEMORY.md', 'topics/notes.md']
    for item in data['items']:
        assert item['revision'] == 2
        assert item['path'].startswith('users/') is False
        assert f'@{item["revision"]}' in item['locator'] or 'rev' in item['locator']
        assert 'план' in item['excerpt'].casefold()
    assert envelope['provenance']['trust_level'] == 'untrusted_data'
    snapshot = await workspace.get_snapshot('u1')
    assert snapshot.revision == 2


async def test_search_memory_empty_result_is_not_missing_skill_and_empty_query_lists_files() -> None:
    tools, _workspace, _inbox, _repo, _store = await _seeded()

    empty = await tools['search_memory'].ainvoke({'query': 'квантовая'}, config=_CONFIG)
    assert empty['status'] == 'ok'
    assert empty['data']['items'] == []
    assert 'не значит' in empty['hint']

    listed = await tools['search_memory'].ainvoke({'query': '', 'limit': 10}, config=_CONFIG)
    assert [item['path'] for item in listed['data']['items']] == ['MEMORY.md', 'topics/notes.md']


async def test_search_memory_degrades_honestly_when_paused_or_disabled() -> None:
    tools, workspace, _inbox, _repo, _store = await _seeded()
    await workspace.set_controls('u1', read_paused=True)

    paused = await tools['search_memory'].ainvoke({'query': 'План'}, config=_CONFIG)
    assert paused['status'] == 'degraded'
    assert paused['error_code'] == 'read_paused'
    assert paused['data']['degradation_status'] == 'read_paused'
    assert paused['data']['items'] == []
    assert 'приостановлено' in paused['hint']

    workspace_disabled, inbox_disabled, _repo2, _store2 = _stack(policy=FileMemoryPolicy(enabled=False))
    disabled_tool = {
        tool.name: tool for tool in build_file_memory_tools(workspace=workspace_disabled, inbox=inbox_disabled)
    }['search_memory']
    disabled = await disabled_tool.ainvoke({'query': 'План'}, config=_CONFIG)
    assert disabled['status'] == 'degraded'
    assert disabled['error_code'] == 'disabled'
    assert disabled['data']['items'] == []


async def test_search_memory_unavailable_storage_is_degraded_envelope() -> None:
    content = InMemoryMemoryContent()
    workspace, inbox, _repo, _store = _stack(content=content)
    await workspace.save_file(user_id='u1', path='MEMORY.md', content='План', expected_revision=None)
    tools = {tool.name: tool for tool in build_file_memory_tools(workspace=workspace, inbox=inbox)}
    content.fail_read = RuntimeError('s3 down')

    envelope = await tools['search_memory'].ainvoke({'query': 'План'}, config=_CONFIG)

    assert envelope['status'] == 'degraded'
    assert envelope['error_code'] == 'unavailable'
    assert envelope['data']['items'] == []


async def test_search_memory_requires_principal() -> None:
    tools, _workspace, _inbox, _repo, _store = await _seeded()

    envelope = await tools['search_memory'].ainvoke({'query': 'План'}, config={'configurable': {}})

    assert envelope['status'] == 'denied'
    assert envelope['error_code'] == 'unauthenticated'


async def test_propose_memory_note_writes_only_to_inbox_with_principal_and_run() -> None:
    tools, workspace, inbox, _repo, _store = await _seeded()
    before = await workspace.get_snapshot('u1')

    envelope = await tools['propose_memory_note'].ainvoke(
        {'text': '  Запомнить про отчёт  ', 'reason': 'сказал пользователь'},
        config=_CONFIG,
    )

    assert envelope['status'] == 'ok'
    assert set(envelope['data']) == {'inbox_id', 'status'}
    assert envelope['data']['status'] == 'pending'
    assert 'ждёт актуализации' in envelope['hint']
    assert 'не является фактом' in envelope['hint']
    items = await inbox.list_items('u1')
    assert len(items) == 1
    assert items[0].text == 'Запомнить про отчёт'
    assert items[0].source_run_id == 'run-1'
    assert str(items[0].inbox_id) == envelope['data']['inbox_id']
    assert await workspace.get_snapshot('u1') == before


async def test_propose_memory_note_is_owner_scoped_and_has_no_source_run_without_run() -> None:
    tools, _workspace, inbox, _repo, _store = await _seeded()

    await tools['propose_memory_note'].ainvoke(
        {'text': 'заметка пользователя'},
        config={'configurable': {'user_id': 'u1'}},
    )
    await tools['propose_memory_note'].ainvoke(
        {'text': 'чужая заметка'},
        config={'configurable': {'user_id': 'u2', 'run_id': 'run-2'}},
    )

    u1 = await inbox.list_items('u1')
    u2 = await inbox.list_items('u2')
    assert [item.text for item in u1] == ['заметка пользователя']
    assert u1[0].source_run_id is None
    assert [item.text for item in u2] == ['чужая заметка']
    assert u2[0].source_run_id == 'run-2'


async def test_propose_memory_note_errors_are_envelopes_for_limit_empty_s3_and_principal() -> None:
    tools, workspace, inbox, _repo, store = await _seeded()
    tool = tools['propose_memory_note']

    missing = await tool.ainvoke({'text': 'x'}, config={'configurable': {}})
    assert missing['status'] == 'denied'
    assert missing['error_code'] == 'unauthenticated'

    blank = await tool.ainvoke({'text': '   '}, config=_CONFIG)
    assert blank['status'] == 'error'
    assert blank['error_code'] == 'invalid_argument'

    first = await tool.ainvoke({'text': 'one'}, config=_CONFIG)
    second = await tool.ainvoke({'text': 'two'}, config=_CONFIG)
    third = await tool.ainvoke({'text': 'three'}, config=_CONFIG)
    assert first['status'] == second['status'] == 'ok'
    assert third['status'] == 'error'
    assert third['error_code'] == 'limit_reached'
    assert len(await inbox.list_items('u1')) == 2

    store.fail_write = RuntimeError('s3 down')
    failed = await tool.ainvoke({'text': 'four'}, config=_CONFIG)
    assert failed['status'] == 'error'
    assert failed['error_code'] == 'unavailable'
    assert len(await inbox.list_items('u1')) == 2
    assert len([key for key in store.objects if '/inbox/' in key]) == 2
    assert (await workspace.get_snapshot('u1')).revision == 2
