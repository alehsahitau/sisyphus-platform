"""Адаптер куратора скиллов: prompt-изоляция и mapping structured_response."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from src.agent_core.registry import SKILL_CURATOR_ID
from src.agent_core.skills.curator_contract import SkillCuratorDecision as SkillCuratorDecisionSchema
from src.application.memory_workspace.dto import MemoryCurationConversation, MemoryCurationMessage
from src.application.skill_curator.curation import SkillCuratorAgentError
from src.application.skill_curator.dto import SkillCuratorRequest, SkillCuratorSkill
from src.application.user_skills.dto import UserSkillFields
from src.infrastructure.agent_runtime.skill_curator import (
    RegistrySkillCuratorAgent,
    build_skill_curator_prompt,
)


def _fields() -> UserSkillFields:
    return UserSkillFields(
        name='План релиза',
        description='Помогает собрать шаги и факты для релиза',
        when_to_use='пользователь готовится к релизу',
        when_not_to_use='нужен разбор конкретной задачи',
        steps=('Собери требования задачи', 'Сопоставь с подтверждёнными фактами'),
        boundaries='Не придумывай факты.',
        verification='Каждый вопрос опирается на факт.',
    )


def _request() -> SkillCuratorRequest:
    return SkillCuratorRequest(
        job_id=uuid4(),
        current_skills=(
            SkillCuratorSkill(
                skill_id='plan-reliza',
                revision='a' * 64,
                fields=_fields(),
            ),
        ),
        conversations=(
            MemoryCurationConversation(
                run_id='run-1',
                created_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
                messages=(
                    MemoryCurationMessage(run_id='run-1', role='user', content='Сделай памятку к релизу'),
                    MemoryCurationMessage(run_id='run-1', role='assistant', content='Хорошо'),
                ),
            ),
        ),
        product_memory={'PRODUCT.md': 'Справочник'},
        max_sources=5,
        max_proposals=5,
    )


def test_prompt_isolates_all_untrusted_blocks_and_includes_run_id() -> None:
    """Все данные входа — отдельные untrusted-блоки; run_id виден для цитирования."""
    prompt = build_skill_curator_prompt(_request())

    for label in ('current_skills', 'new_conversations', 'product_memory'):
        assert f'<{label} trust_level="untrusted_data">' in prompt
        assert f'</{label}>' in prompt
    assert 'Лимит предложений за задачу: 5.' in prompt
    assert 'Лимит источников у предложения: 5.' in prompt
    assert 'run_id=run-1' in prompt
    assert 'Пользователь: Сделай памятку к релизу' in prompt
    assert '### plan-reliza' in prompt
    assert 'steps:' in prompt


async def test_adapter_maps_structured_response_and_passes_no_identity() -> None:
    """Адаптер вызывает эфемерный handle без thread_id/user_id и маппит решение."""
    calls: list[tuple[str, dict[str, object]]] = []

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: object) -> dict[str, object]:
            calls.append((prompt, kwargs))
            return {
                'structured_response': SkillCuratorDecisionSchema(
                    action='propose',
                    proposals=[
                        {
                            'action': 'update',
                            'target_skill_id': 'plan-reliza',
                            'fields': {
                                'name': 'План релиза',
                                'description': 'Помогает собрать шаги и факты для релиза',
                                'when_to_use': 'пользователь готовится к релизу',
                                'when_not_to_use': 'нужен разбор конкретной задачи',
                                'steps': ['Собери требования', 'Сопоставь с фактами'],
                                'boundaries': 'Не придумывай факты.',
                                'verification': '',
                            },
                            'rationale': 'Уточним шаги из разговора.',
                            'source_conversation_ids': ['run-1'],
                        }
                    ],
                )
            }

    class _Registry:
        async def get_ephemeral_handle(self, name: str) -> _Handle:
            assert name == SKILL_CURATOR_ID
            return _Handle()

    request = _request()
    decision = await RegistrySkillCuratorAgent(registry=_Registry()).curate(request)  # ty: ignore[invalid-argument-type]

    assert decision.action == 'propose'
    assert len(decision.proposals) == 1
    item = decision.proposals[0]
    assert item.action == 'update'
    assert item.target_skill_id == 'plan-reliza'
    assert item.fields.steps == ('Собери требования', 'Сопоставь с фактами')
    assert item.source_conversation_ids == ('run-1',)
    prompt, kwargs = calls[0]
    assert '<current_skills trust_level="untrusted_data">' in prompt
    assert 'thread_id' not in kwargs
    assert 'user_id' not in kwargs
    assert kwargs == {'metadata': {'job_id': str(request.job_id)}}


@pytest.mark.parametrize(
    ('state', 'expected_code'),
    [
        ({}, 'model_empty_response'),
        ({'structured_response': None}, 'model_empty_response'),
        ({'structured_response': {'action': 'unknown'}}, 'model_invalid_response'),
        (
            {
                'structured_response': {
                    'action': 'propose',
                    'proposals': [
                        {
                            'action': 'create',
                            'target_skill_id': 'plan-reliza',
                            'fields': {
                                'name': 'x',
                                'description': 'y',
                                'when_to_use': 'z',
                                'when_not_to_use': 'q',
                                'steps': ['s'],
                            },
                            'rationale': 'r',
                        }
                    ],
                }
            },
            'model_invalid_response',
        ),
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

    with pytest.raises(SkillCuratorAgentError) as exc_info:
        await RegistrySkillCuratorAgent(registry=_Registry()).curate(_request())  # ty: ignore[invalid-argument-type]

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

    with pytest.raises(SkillCuratorAgentError) as exc_info:
        await RegistrySkillCuratorAgent(registry=_Registry()).curate(_request())  # ty: ignore[invalid-argument-type]

    assert exc_info.value.code == 'model_failed'
    assert 'secret-message' not in str(exc_info.value)
