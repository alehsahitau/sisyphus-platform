"""Адаптер скрытого куратора пользовательских скиллов через реестр агентов.

Агент собирается эфемерно без общего checkpointer; вызов не передаёт
`thread_id`/`user_id`, поэтому окно разговоров и ответ модели не оседают в
checkpoint пользователя. Все блоки входа — недоверенные данные.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import ValidationError

from src.agent_core.prompts import isolate_untrusted_block
from src.agent_core.registry import SKILL_CURATOR_ID
from src.agent_core.skills.curator_contract import SkillCuratorDecision as SkillCuratorDecisionSchema
from src.application.skill_curator.curation import SkillCuratorAgentError
from src.application.skill_curator.dto import (
    SkillCuratorAgentDecision,
    SkillCuratorAgentProposal,
    SkillCuratorRequest,
)
from src.application.user_skills.dto import UserSkillFields
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.agent_core.registry import AgentRegistry
    from src.application.skill_curator.dto import SkillCuratorSkill

__all__ = ['RegistrySkillCuratorAgent', 'build_skill_curator_prompt']

_log = get_logger(__name__)


def _format_current_skills(skills: tuple[SkillCuratorSkill, ...]) -> str:
    """Отформатировать текущие скиллы пользователя как данные."""
    if not skills:
        return '(текущих пользовательских скиллов нет)'
    blocks: list[str] = []
    for skill in sorted(skills, key=lambda item: item.skill_id):
        fields = skill.fields
        steps = '\n'.join(f'{index}. {step}' for index, step in enumerate(fields.steps, start=1))
        blocks.append(
            '\n'.join(
                (
                    f'### {skill.skill_id}',
                    f'ревизия: {skill.revision}',
                    f'name: {fields.name}',
                    f'description: {fields.description}',
                    f'when_to_use: {fields.when_to_use}',
                    f'when_not_to_use: {fields.when_not_to_use}',
                    f'steps:\n{steps}',
                    f'boundaries: {fields.boundaries}',
                    f'verification: {fields.verification}',
                )
            )
        )
    return '\n\n'.join(blocks)


def _format_conversations(request: SkillCuratorRequest) -> str:
    """Отформатировать новые разговоры: только user и финальный assistant."""
    if not request.conversations:
        return '(новых завершённых разговоров нет)'
    blocks: list[str] = []
    for index, conversation in enumerate(request.conversations, start=1):
        lines = [f'[Разговор {index} | run_id={conversation.run_id}]']
        for message in conversation.messages:
            role = 'Пользователь' if message.role == 'user' else 'Ассистент'
            lines.append(f'{role}: {message.content}')
        if not conversation.messages:
            lines.append('(сообщений нет)')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def _format_product_memory(files: Mapping[str, str]) -> str:
    """Отформатировать продуктовую память как справочные данные."""
    if not files:
        return '(продуктовая память не передана)'
    return '\n\n'.join(f'### {name}\n{files[name]}' for name in sorted(files))


def build_skill_curator_prompt(request: SkillCuratorRequest) -> str:
    """Собрать вход куратора скиллов из изолированных блоков недоверенных данных."""
    blocks = (
        isolate_untrusted_block('current_skills', _format_current_skills(request.current_skills)),
        isolate_untrusted_block('new_conversations', _format_conversations(request)),
        isolate_untrusted_block('product_memory', _format_product_memory(request.product_memory)),
    )
    header = (
        f'Лимит предложений за задачу: {request.max_proposals}. Лимит источников у предложения: {request.max_sources}.'
    )
    return f'{header}\n\n' + '\n\n'.join(blocks)


class RegistrySkillCuratorAgent:
    """Вызов скрытого куратора скиллов через эфемерный handle реестра."""

    def __init__(self, *, registry: AgentRegistry) -> None:
        """Сохранить реестр для сборки эфемерного графа на каждый вызов."""
        self._registry = registry

    async def curate(self, request: SkillCuratorRequest) -> SkillCuratorAgentDecision:
        """Получить структурированное решение куратора без checkpoint и identity."""
        prompt = build_skill_curator_prompt(request)
        try:
            handle = await self._registry.get_ephemeral_handle(SKILL_CURATOR_ID)
            state = await handle.ainvoke(prompt, metadata={'job_id': str(request.job_id)})
        except Exception as exc:
            if isinstance(exc, SkillCuratorAgentError):
                raise
            raise SkillCuratorAgentError('model_failed') from exc
        raw = state.get('structured_response') if isinstance(state, dict) else None
        if raw is None:
            raise SkillCuratorAgentError('model_empty_response')
        try:
            parsed = (
                raw if isinstance(raw, SkillCuratorDecisionSchema) else SkillCuratorDecisionSchema.model_validate(raw)
            )
        except (ValidationError, TypeError, ValueError) as exc:
            raise SkillCuratorAgentError('model_invalid_response') from exc
        proposals = tuple(
            SkillCuratorAgentProposal(
                action=item.action,
                target_skill_id=item.target_skill_id,
                fields=UserSkillFields(
                    name=item.fields.name,
                    description=item.fields.description,
                    when_to_use=item.fields.when_to_use,
                    when_not_to_use=item.fields.when_not_to_use,
                    steps=tuple(item.fields.steps),
                    boundaries=item.fields.boundaries,
                    verification=item.fields.verification,
                ),
                rationale=item.rationale,
                source_conversation_ids=tuple(item.source_conversation_ids),
            )
            for item in parsed.proposals
        )
        return SkillCuratorAgentDecision(action=parsed.action, proposals=proposals)
