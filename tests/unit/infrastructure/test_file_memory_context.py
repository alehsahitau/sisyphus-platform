"""Контекст ядра файловой памяти: JSON-адаптер, деградация и resume-аннулирование."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from langchain_core.messages import SystemMessage

from src.agent_core.registry import AgentRegistry
from src.application.memory_workspace.dto import CoreMemoryStatus
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.bootstrap.factories.runs import memory_context_provider
from src.infrastructure.agent_runtime import RegistryRunExecutor
from src.infrastructure.agent_runtime.file_memory_context import FileMemoryContext, build_file_memory_context_provider
from tests.support.storage.memory_workspace_store import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
)

if TYPE_CHECKING:
    import pytest

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _service(
    *,
    enabled: bool = True,
    content: InMemoryMemoryContent | None = None,
) -> tuple[MemoryWorkspaceService, InMemoryMemoryContent, InMemoryMemoryWorkspaceRepository]:
    repo = InMemoryMemoryWorkspaceRepository()
    store = content or InMemoryMemoryContent()
    service = MemoryWorkspaceService(
        repository=repo,
        content=store,
        policy=FileMemoryPolicy(enabled=enabled),
        clock=lambda: _NOW,
    )
    return service, store, repo


async def _seeded() -> MemoryWorkspaceService:
    service, _store, _repo = _service()
    await service.save_file(
        user_id='u1',
        path='MEMORY.md',
        content='# Ядро\nЗаметка: план проекта\n',
        expected_revision=None,
    )
    return service


def test_context_payload_shape_and_is_empty_contract() -> None:
    context = FileMemoryContext(
        memory_revision=3,
        memory_epoch=1,
        degradation_status='ok',
        text='ядро',
        truncated=True,
    )

    payload = context.to_payload()
    assert payload == {
        'schema_version': 1,
        'memory_revision': 3,
        'memory_epoch': 1,
        'reference': 'memory:rev3:epoch1',
        'degradation_status': 'ok',
        'truncated': True,
        'text': 'ядро',
    }
    assert context.is_empty is False
    assert context.manifest == {
        'memory_revision': 3,
        'memory_epoch': 1,
        'degradation_status': 'ok',
        'truncated': True,
        'chars': 4,
    }
    assert FileMemoryContext(None, None, 'disabled', '').is_empty is True
    assert FileMemoryContext(1, 0, 'ok', '   ').is_empty is True
    assert FileMemoryContext(1, 0, 'read_paused', 'old').is_empty is True


async def test_provider_returns_core_with_revision_epoch_and_text() -> None:
    service = await _seeded()
    provider = memory_context_provider(file_memory=service)
    assert provider is not None

    context = await provider('u1')

    assert isinstance(context, FileMemoryContext)
    assert context.is_empty is False
    assert context.memory_revision == 1
    assert context.memory_epoch == 0
    assert 'план проекта' in context.text
    payload = context.to_payload()
    assert payload['degradation_status'] == 'ok'
    assert payload['reference'] == 'memory:rev1:epoch0'
    assert payload['truncated'] is False


async def test_provider_degrades_to_empty_for_disabled_paused_unavailable_and_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = await _seeded()
    provider = build_file_memory_context_provider(service)

    await service.set_controls('u1', read_paused=True)
    paused = await provider('u1')
    assert paused.is_empty is True
    assert paused.degradation_status == CoreMemoryStatus.READ_PAUSED.value

    await service.set_controls('u1', read_paused=False)
    disabled_service, _store, _repo = _service(enabled=False)
    disabled = await build_file_memory_context_provider(disabled_service)('u1')
    assert disabled.is_empty is True
    assert disabled.degradation_status == CoreMemoryStatus.DISABLED.value

    async def _broken(user_id: str) -> Any:
        del user_id
        raise RuntimeError('db down')

    monkeypatch.setattr(service, 'get_core', _broken)
    failed = await provider('u1')
    assert failed.is_empty is True
    assert failed.degradation_status == CoreMemoryStatus.UNAVAILABLE.value


async def test_executor_wraps_file_memory_context_and_revokes_on_resume_when_paused() -> None:
    service = await _seeded()
    provider = memory_context_provider(file_memory=service)
    assert provider is not None
    executor = RegistryRunExecutor(
        registry=AgentRegistry(),
        memory_context_provider=provider,
    )

    prompt = await executor._prompt_with_memory('Разбери задачу', 'u1')
    assert '<memory_context trust_level="untrusted_data">' in prompt
    assert 'план проекта' in prompt
    assert 'user_request' in prompt

    await service.set_controls('u1', read_paused=True)
    paused_prompt = await executor._prompt_with_memory('Разбери задачу', 'u1')
    assert '<memory_context' not in paused_prompt
    revoked = await executor._resume_memory_message('u1')
    assert isinstance(revoked, SystemMessage)
    assert 'read_paused' in revoked.content
    assert 'отозван' in revoked.content

    await service.set_controls('u1', read_paused=False)
    refreshed = await executor._resume_memory_message('u1')
    assert isinstance(refreshed, SystemMessage)
    assert '<memory_context trust_level="untrusted_data">' in refreshed.content
    assert 'план проекта' in refreshed.content
