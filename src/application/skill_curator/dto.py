"""DTO куратора пользовательских скиллов: настройки, задачи, предложения и auto-mode."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime
    from uuid import UUID

    from src.application.memory_workspace.dto import MemoryCurationConversation
    from src.application.user_skills.dto import UserSkillFields

__all__ = [
    'PreparedSkillProposal',
    'SkillAutoModeDecision',
    'SkillAutoModeRequest',
    'SkillCurationCommit',
    'SkillCurationCommitKind',
    'SkillCurationCommitResult',
    'SkillCurationJob',
    'SkillCurationRequestOutcome',
    'SkillCurationRequestResult',
    'SkillCuratorAgentDecision',
    'SkillCuratorAgentProposal',
    'SkillCuratorRequest',
    'SkillCuratorSkill',
    'SkillCuratorState',
    'SkillFieldDiff',
    'SkillProposal',
    'SkillProposalDetailView',
    'SkillProposalDiffView',
    'SkillProposalPayload',
    'SkillProposalView',
    'UserSkillSettings',
]


@dataclass(frozen=True, slots=True)
class SkillCuratorState:
    """Control-plane состояние куратора скиллов."""

    user_id: str
    update_paused: bool = False
    automode_enabled: bool = False
    automode_scope: str = 'patches_only'
    automode_min_confidence: float = 0.85
    last_curated_at: datetime | None = None
    last_curated_run_created_at: datetime | None = None
    last_curated_run_id: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class UserSkillSettings:
    """Пользовательские настройки курации и auto-mode скиллов."""

    user_id: str
    automode_enabled: bool = False
    automode_scope: str = 'patches_only'
    automode_min_confidence: float = 0.85
    curation_paused: bool = False
    last_curated_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SkillCurationJob:
    """Durable-задача курации скиллов."""

    job_id: UUID
    user_id: str
    trigger: str
    status: str
    lease_until: datetime | None
    attempts: int
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    window_upper_bound: datetime | None = None
    requeue_count: int = 0


class SkillCurationRequestOutcome(StrEnum):
    """Типизированный исход ручного запроса курации скиллов."""

    QUEUED = 'queued'
    ALREADY_RUNNING = 'already_running'
    PAUSED = 'paused'
    DISABLED = 'disabled'
    FAILED = 'failed'


@dataclass(frozen=True, slots=True)
class SkillCurationRequestResult:
    """Ответ на ручной запуск курации скиллов."""

    outcome: str
    job_id: str | None = None
    status: str = ''
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class SkillCuratorSkill:
    """Текущий пользовательский скилл во входе куратора."""

    skill_id: str
    revision: str
    fields: UserSkillFields


@dataclass(frozen=True, slots=True)
class SkillCuratorRequest:
    """Окно данных для одного вызова скрытого куратора скиллов."""

    job_id: UUID
    current_skills: tuple[SkillCuratorSkill, ...]
    conversations: tuple[MemoryCurationConversation, ...]
    product_memory: Mapping[str, str]
    max_sources: int
    max_proposals: int


@dataclass(frozen=True, slots=True)
class SkillCuratorAgentProposal:
    """Сырое предложение модели до доменной нормализации."""

    action: str
    target_skill_id: str | None
    fields: UserSkillFields
    rationale: str
    source_conversation_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkillCuratorAgentDecision:
    """Структурированный ответ куратора скиллов."""

    action: str
    proposals: tuple[SkillCuratorAgentProposal, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class PreparedSkillProposal:
    """Провалидированное предложение с ключами S3 и отпечатками для БД."""

    proposal_id: UUID
    kind: str
    target_skill_id: str | None
    base_revision: str | None
    base_fields: UserSkillFields | None
    proposed_fields: UserSkillFields
    rationale: str
    source_conversation_ids: tuple[str, ...]
    proposed_fingerprint: str
    dedupe_key: str
    object_key: str
    rationale_chars: int
    preview_skill_id: str
    rendered_preview: str


@dataclass(frozen=True, slots=True)
class SkillProposalPayload:
    """JSON-содержимое предложения в S3: только поля формы и метаданные."""

    schema_version: int
    kind: str
    target_skill_id: str | None
    base_revision: str | None
    base_fields: UserSkillFields | None
    proposed_fields: UserSkillFields
    rationale: str
    source_conversation_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SkillProposal:
    """Durable-предложение из PostgreSQL без контента."""

    proposal_id: UUID
    user_id: str
    source_job_id: UUID | None
    kind: str
    target_skill_id: str | None
    status: str
    base_revision: str | None
    proposed_fingerprint: str
    dedupe_key: str
    object_key: str
    rationale_chars: int
    source_conversation_ids: tuple[str, ...]
    auto_mode: str
    auto_reason: str | None
    risk_score: float | None
    applied_mode: str | None
    previous_revision: str | None
    applied_revision: str | None
    applied_skill_id: str | None
    last_error_code: str | None
    created_at: datetime
    updated_at: datetime
    decided_at: datetime | None
    applied_at: datetime | None
    rolled_back_at: datetime | None


@dataclass(frozen=True, slots=True)
class SkillProposalView:
    """Краткое представление предложения для списка."""

    proposal_id: str
    kind: str
    target_skill_id: str | None
    status: str
    auto_mode: str
    auto_reason: str | None
    risk_score: float | None
    applied_mode: str | None
    applied_skill_id: str | None
    applied_revision: str | None
    previous_revision: str | None
    rationale_chars: int
    source_count: int
    last_error_code: str | None
    created_at: datetime | None
    updated_at: datetime | None
    decided_at: datetime | None
    applied_at: datetime | None
    rolled_back_at: datetime | None


@dataclass(frozen=True, slots=True)
class SkillProposalDetailView:
    """Детальное представление предложения с загруженными полями из S3."""

    proposal: SkillProposalView
    content_missing: bool
    base_fields: UserSkillFields | None
    proposed_fields: UserSkillFields | None
    rationale: str | None
    source_conversation_ids: tuple[str, ...]
    base_revision: str | None
    proposed_fingerprint: str


@dataclass(frozen=True, slots=True)
class SkillFieldDiff:
    """Изменение одного поля формы между базой и предложением."""

    field: str
    before: str
    after: str


@dataclass(frozen=True, slots=True)
class SkillProposalDiffView:
    """Серверный diff предложения: поля формы и unified diff собранного `SKILL.md`."""

    proposal_id: str
    kind: str
    target_skill_id: str | None
    preview_skill_id: str
    content_missing: bool
    field_changes: tuple[SkillFieldDiff, ...]
    before_markdown: str
    after_markdown: str
    unified_diff: str


@dataclass(frozen=True, slots=True)
class SkillAutoModeRequest:
    """Факты и настройки для детерминированного auto-mode решения."""

    job_id: UUID
    user_id: str
    proposal_id: UUID
    kind: str
    target_skill_id: str | None
    proposal_text: str
    settings: UserSkillSettings
    source_count: int
    max_sources: int
    base_matches: bool
    scanner_allowed: bool
    tools_changed: bool
    applied_for_job: int
    max_applied_per_job: int


@dataclass(frozen=True, slots=True)
class SkillAutoModeDecision:
    """Исход auto-mode: режим, безопасная причина и оценка риска."""

    auto_mode: str
    auto_reason: str
    risk_score: float | None = None


@dataclass(frozen=True, slots=True)
class SkillCurationCommit:
    """Единая транзакция фиксации предложений, watermark и статуса job."""

    user_id: str
    job_id: UUID
    attempts: int
    proposals: tuple[PreparedSkillProposal, ...]
    watermark_created_at: datetime | None
    watermark_run_id: str | None
    now: datetime


class SkillCurationCommitKind(StrEnum):
    """Исход транзакции фиксации задачи куратора скиллов."""

    COMPLETED = 'completed'
    NO_CHANGES = 'no_changes'
    PAUSED = 'paused'
    DISCARDED = 'discarded'
    FAILED = 'failed'
    JOB_LOST = 'job_lost'


@dataclass(frozen=True, slots=True)
class SkillCurationCommitResult:
    """Результат транзакции фиксации задачи куратора скиллов."""

    kind: SkillCurationCommitKind
    inserted_proposal_ids: tuple[UUID, ...] = ()
    error_code: str | None = None
