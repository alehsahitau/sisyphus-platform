"""Контракт структурированного ответа скрытого куратора скиллов.

Модель предлагает создать новый пользовательский скилл или обновить
существующий. Единственный источник истины о содержимом — поля формы
`UserSkillFields`; `metadata`, `include_tools`, `permissions`, скрипты,
произвольный Markdown и frontmatter запрещены схемой (`extra='forbid'`).
Сервер сам собирает `SKILL.md` из полей и повторно проверяет лимиты.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    'MAX_CURATOR_PROPOSALS',
    'MAX_CURATOR_RATIONALE_CHARS',
    'MAX_CURATOR_SOURCES',
    'MAX_SKILL_BOUNDARIES_CHARS',
    'MAX_SKILL_DESCRIPTION_CHARS',
    'MAX_SKILL_NAME_CHARS',
    'MAX_SKILL_STEPS',
    'MAX_SKILL_STEP_CHARS',
    'MAX_SKILL_VERIFICATION_CHARS',
    'MAX_SKILL_WHEN_CHARS',
    'SKILL_SLUG_PATTERN',
    'SkillCuratorDecision',
    'SkillFieldsModel',
    'SkillProposalItem',
]

MAX_CURATOR_PROPOSALS = 5
MAX_CURATOR_SOURCES = 10
MAX_CURATOR_RATIONALE_CHARS = 2000
MAX_SKILL_NAME_CHARS = 120
MAX_SKILL_DESCRIPTION_CHARS = 300
MAX_SKILL_WHEN_CHARS = 500
MAX_SKILL_STEPS = 20
MAX_SKILL_STEP_CHARS = 500
MAX_SKILL_BOUNDARIES_CHARS = 1500
MAX_SKILL_VERIFICATION_CHARS = 1500
SKILL_SLUG_PATTERN = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')

_Step = Annotated[str, Field(min_length=1, max_length=MAX_SKILL_STEP_CHARS)]
_SourceId = Annotated[str, Field(min_length=1, max_length=256)]


class SkillFieldsModel(BaseModel):
    """Ровно поля формы `UserSkillFields` без технических метаданных."""

    model_config = ConfigDict(extra='forbid')

    name: str = Field(min_length=1, max_length=MAX_SKILL_NAME_CHARS)
    description: str = Field(min_length=1, max_length=MAX_SKILL_DESCRIPTION_CHARS)
    when_to_use: str = Field(min_length=1, max_length=MAX_SKILL_WHEN_CHARS)
    when_not_to_use: str = Field(min_length=1, max_length=MAX_SKILL_WHEN_CHARS)
    steps: list[_Step] = Field(min_length=1, max_length=MAX_SKILL_STEPS)
    boundaries: str = Field(default='', max_length=MAX_SKILL_BOUNDARIES_CHARS)
    verification: str = Field(default='', max_length=MAX_SKILL_VERIFICATION_CHARS)


class SkillProposalItem(BaseModel):
    """Одно предложение: создать скилл или обновить существующий slug."""

    model_config = ConfigDict(extra='forbid')

    action: Literal['create', 'update']
    target_skill_id: str | None = Field(default=None, max_length=64)
    fields: SkillFieldsModel
    rationale: str = Field(min_length=1, max_length=MAX_CURATOR_RATIONALE_CHARS)
    source_conversation_ids: list[_SourceId] = Field(default_factory=list, max_length=MAX_CURATOR_SOURCES)

    @model_validator(mode='after')
    def _validate_target(self) -> SkillProposalItem:
        """Create не адресуется существующему slug; update требует валидный slug."""
        if self.action == 'create':
            if self.target_skill_id is not None:
                raise ValueError('create не допускает target_skill_id')
            return self
        target = self.target_skill_id
        if target is None or SKILL_SLUG_PATTERN.fullmatch(target) is None:
            raise ValueError('update требует target_skill_id корректного slug')
        return self


class SkillCuratorDecision(BaseModel):
    """Итог куратора: список предложений либо честный `no_changes`."""

    model_config = ConfigDict(extra='forbid')

    action: Literal['propose', 'no_changes']
    proposals: list[SkillProposalItem] = Field(default_factory=list, max_length=MAX_CURATOR_PROPOSALS)

    @model_validator(mode='after')
    def _validate_action_proposals(self) -> SkillCuratorDecision:
        """`no_changes` несовместим с предложениями, `propose` требует хотя бы одного."""
        if self.action == 'no_changes' and self.proposals:
            raise ValueError('no_changes не допускает proposals')
        if self.action == 'propose' and not self.proposals:
            raise ValueError('propose требует хотя бы одного предложения')
        targets = [item.target_skill_id for item in self.proposals if item.target_skill_id is not None]
        if len(targets) != len(set(targets)):
            raise ValueError('нельзя предлагать несколько обновлений одного скилла в одном ответе')
        return self
