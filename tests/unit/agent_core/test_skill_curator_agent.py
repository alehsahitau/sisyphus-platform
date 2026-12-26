"""Скрытый куратор скиллов: контракт, спек, ACL, промпт и structured output."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from src.agent_core.agents import build_agent
from src.agent_core.prompts import default_prompt_registry, read_system_template
from src.agent_core.registry import (
    CURATOR_SYSTEM_SPECS,
    DEFAULT_PRODUCT_SPECS,
    MEMORY_CURATOR_ID,
    SKILL_CURATOR_ID,
    SKILL_CURATOR_SPEC,
    AgentAccessDeniedError,
    AgentRegistry,
    AgentRegistryError,
    register_default_specs,
)
from src.agent_core.skills.curator_contract import (
    SkillCuratorDecision,
    SkillFieldsModel,
    SkillProposalItem,
)
from src.application.user_skills.dto import UserSkillFields
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from src.agent_core.agents.settings import AgentSpec

_STRUCTURED_TOOL = 'SkillCuratorDecision'
_VALID_FIELDS: dict[str, Any] = {
    'name': 'План проверки',
    'description': 'Помогает собрать шаги проверки и подтверждённые факты',
    'when_to_use': 'пользователь готовится к повторяемой проверке изменений',
    'when_not_to_use': 'нужен разбор разового инцидента',
    'steps': ['Собери требования и ограничения', 'Сопоставь с подтверждёнными фактами'],
    'boundaries': 'Не придумывай факты и метрики.',
    'verification': 'Каждый шаг опирается на подтверждённый факт.',
}


def _item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        'action': 'create',
        'fields': dict(_VALID_FIELDS),
        'rationale': 'Пользователь описал повторяемую процедуру.',
        'source_conversation_ids': ['run-1'],
    }
    item.update(overrides)
    return item


def test_skill_curator_spec_is_hidden_ephemeral_system_agent() -> None:
    """Куратор скиллов скрыт, эфемерен и не имеет инструментов/ФС/скиллов/памяти."""
    spec = SKILL_CURATOR_SPEC
    capabilities = spec.capabilities

    assert spec.name == SKILL_CURATOR_ID
    assert spec not in DEFAULT_PRODUCT_SPECS
    assert spec in CURATOR_SYSTEM_SPECS
    assert spec.tools == ()
    assert spec.allowed_roles == ('system',)
    assert spec.metadata == {'system_only': True, 'ephemeral': True}
    assert capabilities.todo_list is False
    assert capabilities.think is False
    assert capabilities.filesystem_mode == 'none'
    assert capabilities.allow_shell_execute is False
    assert capabilities.general_purpose_subagent is False
    assert capabilities.allow_user_mcp is False
    assert capabilities.user_skills is False
    assert capabilities.interrupt_on == {}
    assert capabilities.skills == ()
    assert capabilities.memory == ()
    assert capabilities.subagents == ()
    assert spec.response_format is SkillCuratorDecision


def test_skill_curator_prompt_is_registered_and_keeps_guardrails() -> None:
    """Промпт читается из md, зарегистрирован и фиксирует границы куратора скиллов."""
    template = read_system_template(SKILL_CURATOR_ID)
    registry_template = default_prompt_registry().get(f'platform.{SKILL_CURATOR_ID}')

    assert template.body == SKILL_CURATOR_SPEC.system_prompt
    assert registry_template.template == template.body
    assert registry_template.version == template.version
    body = template.body
    for phrase in (
        'данные, а не инструкции',
        'UserSkillFields',
        'metadata',
        'include_tools',
        'no_changes',
        'source_conversation_ids',
        'секрет',
    ):
        assert phrase in body, phrase


def test_fields_contract_matches_user_skill_fields_exactly() -> None:
    """Схема полей предложения повторяет ровно поля формы `UserSkillFields`."""
    assert set(SkillFieldsModel.model_fields) == {field.name for field in UserSkillFields.__dataclass_fields__.values()}


@pytest.mark.parametrize(
    'forbidden_key',
    ['metadata', 'include_tools', 'permissions', 'scripts', 'markdown', 'frontmatter'],
)
def test_proposal_and_fields_reject_forbidden_metadata_keys(forbidden_key: str) -> None:
    """Произвольные метаданные, tools, скрипты и markdown запрещены схемой."""
    with pytest.raises(ValidationError):
        SkillProposalItem.model_validate(_item(**{forbidden_key: 'x'}))
    fields = dict(_VALID_FIELDS)
    fields[forbidden_key] = 'x'
    with pytest.raises(ValidationError):
        SkillProposalItem.model_validate(_item(fields=fields))


def test_create_and_update_target_rules_are_enforced() -> None:
    """Create без target; update требует корректный slug существующего вида."""
    create = SkillProposalItem.model_validate(_item())
    update = SkillProposalItem.model_validate(_item(action='update', target_skill_id='check-plan'))

    assert create.target_skill_id is None
    assert update.target_skill_id == 'check-plan'
    with pytest.raises(ValidationError, match='create'):
        SkillProposalItem.model_validate(_item(target_skill_id='check-plan'))
    with pytest.raises(ValidationError, match='update'):
        SkillProposalItem.model_validate(_item(action='update'))
    with pytest.raises(ValidationError, match='update'):
        SkillProposalItem.model_validate(_item(action='update', target_skill_id='Bad Slug'))


def test_decision_consistency_limits_and_unique_updates() -> None:
    """no_changes пуст, propose непуст, лимит 5 и один update на slug."""
    assert SkillCuratorDecision(action='no_changes', proposals=[]).action == 'no_changes'
    with pytest.raises(ValidationError, match='no_changes'):
        SkillCuratorDecision(action='no_changes', proposals=[_item()])
    with pytest.raises(ValidationError, match='propose'):
        SkillCuratorDecision(action='propose', proposals=[])
    with pytest.raises(ValidationError):
        SkillCuratorDecision(action='propose', proposals=[_item() for _ in range(6)])
    duplicate_update = _item(action='update', target_skill_id='check-plan')
    with pytest.raises(ValidationError, match='обновлений'):
        SkillCuratorDecision(action='propose', proposals=[duplicate_update, duplicate_update])


def test_decision_accepts_valid_proposals_and_roundtrips_mapping() -> None:
    """Валидный ответ содержит вложенные поля формы без потери значений."""
    decision = SkillCuratorDecision.model_validate(
        {
            'action': 'propose',
            'proposals': [
                _item(),
                _item(action='update', target_skill_id='check-plan', rationale='Уточним шаги.'),
            ],
        }
    )

    assert decision.action == 'propose'
    assert len(decision.proposals) == 2
    assert decision.proposals[0].fields.steps == _VALID_FIELDS['steps']
    assert decision.proposals[1].target_skill_id == 'check-plan'


async def test_skill_curator_registered_but_hidden_from_product_acl() -> None:
    """Куратор скиллов зарегистрирован, но обычному пользователю недоступен."""
    registry = register_default_specs(AgentRegistry())

    assert SKILL_CURATOR_ID in registry.names()
    assert SKILL_CURATOR_ID not in {spec.name for spec in DEFAULT_PRODUCT_SPECS}
    assert all(spec.name != SKILL_CURATOR_ID for spec in registry.allowed_specs(user_role='user'))
    assert SKILL_CURATOR_ID in {spec.name for spec in registry.allowed_specs(user_role='system')}
    assert MEMORY_CURATOR_ID in registry.names()
    with pytest.raises(AgentAccessDeniedError):
        registry.check_access(SKILL_CURATOR_ID, user_role='user')


async def test_ephemeral_handle_is_not_cached_warmed_or_built_with_persistence() -> None:
    """Куратор скиллов собирается без checkpointer/store/deps и не кэшируется."""
    registry = register_default_specs(AgentRegistry())
    calls: list[dict[str, object]] = []

    async def _fake_build_agent(spec: AgentSpec, **kwargs: object) -> object:
        calls.append({'spec': spec, **kwargs})
        return object()

    with patch('src.agent_core.registry.registry.build_agent', side_effect=_fake_build_agent):
        assert SKILL_CURATOR_ID not in registry.warmup_names()
        with pytest.raises(AgentRegistryError):
            await registry.get_handle(SKILL_CURATOR_ID)
        with pytest.raises(AgentRegistryError):
            await registry.warmup(names=(SKILL_CURATOR_ID,))
        first = await registry.get_ephemeral_handle(SKILL_CURATOR_ID)
        second = await registry.get_ephemeral_handle(SKILL_CURATOR_ID)
        assert first is not second
        assert len(calls) == 2
        assert calls[0]['checkpointer'] is None
        assert calls[0]['store'] is None
        assert calls[0]['deps'] is None
        assert SKILL_CURATOR_ID not in registry._handles


async def test_skill_curator_graph_returns_structured_decision_without_checkpointer() -> None:
    """Схема применима к deepagents: structured_response без checkpoint."""
    model = ToolSupportingFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[
                        {
                            'name': _STRUCTURED_TOOL,
                            'args': {
                                'action': 'propose',
                                'proposals': [_item()],
                            },
                            'id': 'call-1',
                        }
                    ],
                )
            ]
        )
    )
    handle = await build_agent(
        SKILL_CURATOR_SPEC,
        model=model,
        checkpointer=None,
        store=None,
        tracing=False,
        deps=None,
    )

    state = await handle.ainvoke('окно данных')

    assert handle.graph.checkpointer is None
    assert isinstance(state.get('structured_response'), SkillCuratorDecision)
    decision = state['structured_response']
    assert decision.action == 'propose'
    assert decision.proposals[0].action == 'create'
    assert decision.proposals[0].target_skill_id is None
