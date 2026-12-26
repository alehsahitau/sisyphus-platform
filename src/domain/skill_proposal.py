"""Доменные перечисления и инварианты предложений скилл-куратора.

Предложение — durable-запись control plane без содержимого скилла: поля формы
(`UserSkillFields`) и обоснование лежат в S3 JSON, а PostgreSQL хранит только
идентификаторы, статусы и отпечатки для CAS и аудита.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    'AUTOMODE_SCOPES',
    'SKILL_AUTOMODE_MAX_CONFIDENCE',
    'SKILL_AUTOMODE_MIN_CONFIDENCE',
    'SKILL_CURATION_TRIGGERS',
    'SKILL_PROPOSAL_ACTIVE_STATUSES',
    'SKILL_PROPOSAL_SCHEMA_VERSION',
    'SkillAppliedMode',
    'SkillAutoMode',
    'SkillAutoModeScope',
    'SkillCurationJobStatus',
    'SkillCurationTrigger',
    'SkillProposalKind',
    'SkillProposalStatus',
]

SKILL_PROPOSAL_SCHEMA_VERSION = 1
SKILL_CURATION_TRIGGERS = frozenset({'schedule', 'manual', 'cron_trigger'})
SKILL_PROPOSAL_ACTIVE_STATUSES = frozenset({'pending', 'applying', 'rolling_back'})
SKILL_AUTOMODE_MIN_CONFIDENCE = 0.5
SKILL_AUTOMODE_MAX_CONFIDENCE = 0.99


class SkillProposalKind(StrEnum):
    """Вид предложения: новый скилл или правка существующего."""

    CREATE = 'create'
    UPDATE = 'update'


class SkillProposalStatus(StrEnum):
    """Durable-статус предложения скилла."""

    PENDING = 'pending'
    APPLYING = 'applying'
    APPLIED = 'applied'
    REJECTED = 'rejected'
    ROLLING_BACK = 'rolling_back'
    ROLLED_BACK = 'rolled_back'


class SkillAutoMode(StrEnum):
    """Исход автоматического решения по предложению."""

    DISABLED = 'disabled'
    ALLOWED = 'allowed'
    BLOCKED = 'blocked'
    ERROR = 'error'
    USER_EDITED = 'user_edited'


class SkillAppliedMode(StrEnum):
    """Кто применил предложение: пользователь или auto-mode."""

    MANUAL = 'manual'
    AUTO = 'auto'


class SkillAutoModeScope(StrEnum):
    """Область auto-mode: только правки или создание вместе с правками."""

    PATCHES_ONLY = 'patches_only'
    CREATE_AND_PATCH = 'create_and_patch'


AUTOMODE_SCOPES = frozenset({scope.value for scope in SkillAutoModeScope})


class SkillCurationTrigger(StrEnum):
    """Источник задачи курации скиллов."""

    SCHEDULE = 'schedule'
    MANUAL = 'manual'
    CRON_TRIGGER = 'cron_trigger'


class SkillCurationJobStatus(StrEnum):
    """Durable-статус задачи курации скиллов."""

    PENDING = 'pending'
    RUNNING = 'running'
    COMPLETED = 'completed'
    NO_CHANGES = 'no_changes'
    DISCARDED = 'discarded'
    FAILED = 'failed'
