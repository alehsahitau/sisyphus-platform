"""Адаптер скрытого куратора: prompt-изоляция и mapping structured_response."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from src.agent_core.memory.curator_contract import CuratorDecision as CuratorDecisionSchema
from src.agent_core.registry import MEMORY_CURATOR_ID
from src.application.memory_workspace.curation import MemoryCurationAgentError
from src.application.memory_workspace.dto import (
    CuratorRequest,
    MemoryCurationConversation,
    MemoryCurationMessage,
    MemoryUserEdit,
)
from src.infrastructure.agent_runtime.memory_curator import (
    AgentCoreProductMemorySource,
    RegistryMemoryCuratorAgent,
    build_curator_prompt,
)


def _request() -> CuratorRequest:
    return CuratorRequest(
        job_id=uuid4(),
        active_revision=3,
        memory_files={'MEMORY.md': 'ядро'},
        user_edits=(MemoryUserEdit(revision_id=4, parent_revision=3, deleted=('notes.md',)),),
        conversations=(
            MemoryCurationConversation(
                run_id='run-1',
                created_at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
                messages=(
                    MemoryCurationMessage(run_id='run-1', role='user', content='Хочу remote'),
                    MemoryCurationMessage(run_id='run-1', role='assistant', content='Понял'),
                ),
            ),
        ),
        inbox_notes=('Запомни про remote',),
        product_memory={'PRODUCT.md': 'Справочник'},
        max_input_chars=60000,
    )


def test_prompt_isolates_all_untrusted_blocks_and_marks_revision() -> None:
    """Все данные входа — отдельные untrusted-блоки; активная ревизия видны в шапке."""
    prompt = build_curator_prompt(_request())

    for label in ('active_memory', 'user_edits', 'new_conversations', 'inbox_notes', 'product_memory'):
        assert f'<{label} trust_level="untrusted_data">' in prompt
        assert f'</{label}>' in prompt
    assert 'Активная ревизия памяти: 3.' in prompt
    assert 'Пользователь: Хочу remote' in prompt
    assert 'Ассистент: Понял' in prompt
    assert 'notes.md' in prompt


def test_product_memory_source_returns_validated_library() -> None:
    """Источник продуктовой памяти отдаёт проверенные файлы библиотеки."""
    files = AgentCoreProductMemorySource().load_files()

    assert 'PRODUCT.md' in files
    assert files['PRODUCT.md'].strip()


async def test_adapter_maps_structured_response_and_passes_no_identity() -> None:
    """Адаптер вызывает эфемерный handle без thread_id/user_id и маппит решение."""
    calls: list[tuple[str, dict[str, object]]] = []

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: object) -> dict[str, object]:
            calls.append((prompt, kwargs))
            return {
                'structured_response': CuratorDecisionSchema(
                    action='update',
                    operations=[{'action': 'write', 'path': 'MEMORY.md', 'content': 'новое ядро'}],
                )
            }

    class _Registry:
        async def get_ephemeral_handle(self, name: str) -> _Handle:
            assert name == MEMORY_CURATOR_ID
            return _Handle()

    request = _request()
    decision = await RegistryMemoryCuratorAgent(registry=_Registry()).curate(request)  # ty: ignore[invalid-argument-type]

    assert decision.action == 'update'
    assert decision.operations[0].path == 'MEMORY.md'
    assert len(calls) == 1
    prompt, kwargs = calls[0]
    assert '<active_memory trust_level="untrusted_data">' in prompt
    assert 'thread_id' not in kwargs
    assert 'user_id' not in kwargs
    assert kwargs == {'metadata': {'job_id': str(request.job_id)}}


@pytest.mark.parametrize(
    ('state', 'expected_code'),
    [
        ({}, 'model_empty_response'),
        ({'structured_response': None}, 'model_empty_response'),
        ({'structured_response': {'action': 'unknown'}}, 'model_invalid_response'),
    ],
)
async def test_adapter_turns_missing_or_invalid_response_into_error(
    state: dict[str, object],
    expected_code: str,
) -> None:
    """Пустой/невалидный structured_response — ошибка, а не no_changes."""

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: object) -> dict[str, object]:
            del prompt, kwargs
            return state

    class _Registry:
        async def get_ephemeral_handle(self, name: str) -> _Handle:
            del name
            return _Handle()

    with pytest.raises(MemoryCurationAgentError) as exc_info:
        await RegistryMemoryCuratorAgent(registry=_Registry()).curate(_request())  # ty: ignore[invalid-argument-type]

    assert exc_info.value.code == expected_code


async def test_adapter_wraps_model_failure_with_safe_code() -> None:
    """Исключение графа/модели превращается в model_failed без утечки текста."""

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: object) -> dict[str, object]:
            del prompt, kwargs
            raise RuntimeError('provider secret-message')

    class _Registry:
        async def get_ephemeral_handle(self, name: str) -> _Handle:
            del name
            return _Handle()

    with pytest.raises(MemoryCurationAgentError) as exc_info:
        await RegistryMemoryCuratorAgent(registry=_Registry()).curate(_request())  # ty: ignore[invalid-argument-type]

    assert exc_info.value.code == 'model_failed'
    assert 'secret-message' not in str(exc_info.value)
