"""Уведомление пользователя как доменное значение.

Уведомление — транспорт значимого события, а не источник истины об артефакте:
оно ссылается на цель и не содержит её текста. Поэтому в домене нет ни PII,
ни форматирования — только тип, ссылка и время.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = ['Notification', 'NotificationArtifactType', 'NotificationKind']


class NotificationKind(StrEnum):
    """Закрытый набор значимых событий, о которых сообщается пользователю."""

    GOAL_READY = 'goal.ready'
    MEMORY_UPDATED = 'memory.updated'
    TRIGGER_AWAITING_DECISION = 'trigger.awaiting_decision'
    TRIGGER_PAUSED_FAILURES = 'trigger.paused_failures'
    TRIGGER_BUDGET_EXHAUSTED = 'trigger.budget_exhausted'
    SKILL_PROPOSAL_READY = 'skill.proposal_ready'
    SKILL_AUTO_APPLIED = 'skill.auto_applied'
    SUBAGENT_TASK_READY = 'subagent_task_ready'


class NotificationArtifactType(StrEnum):
    """Тип артефакта, к которому ведёт уведомление."""

    GOAL = 'goal'
    MEMORY_REVISION = 'memory_revision'
    USER_TRIGGER = 'user_trigger'
    SKILL_PROPOSAL = 'skill_proposal'
    SUBAGENT_TASK = 'subagent_task'


#: Какой артефакт порождает каждый вид уведомления. Сервер не принимает пару
#: «вид + произвольный артефакт»: иначе карточка вела бы не туда.
_ARTIFACT_BY_KIND: dict[NotificationKind, NotificationArtifactType] = {
    NotificationKind.GOAL_READY: NotificationArtifactType.GOAL,
    NotificationKind.MEMORY_UPDATED: NotificationArtifactType.MEMORY_REVISION,
    NotificationKind.TRIGGER_AWAITING_DECISION: NotificationArtifactType.USER_TRIGGER,
    NotificationKind.TRIGGER_PAUSED_FAILURES: NotificationArtifactType.USER_TRIGGER,
    NotificationKind.TRIGGER_BUDGET_EXHAUSTED: NotificationArtifactType.USER_TRIGGER,
    NotificationKind.SKILL_PROPOSAL_READY: NotificationArtifactType.SKILL_PROPOSAL,
    NotificationKind.SKILL_AUTO_APPLIED: NotificationArtifactType.SKILL_PROPOSAL,
    NotificationKind.SUBAGENT_TASK_READY: NotificationArtifactType.SUBAGENT_TASK,
}


def artifact_for(kind: NotificationKind) -> NotificationArtifactType:
    """Вернуть тип артефакта, закреплённый за видом уведомления."""
    return _ARTIFACT_BY_KIND[kind]


@dataclass(frozen=True, slots=True)
class Notification:
    """Запись уведомления владельца.

    Attributes:
        notification_id: Идентификатор записи.
        user_id: Владелец из проверенного principal.
        kind: Значимое событие из закрытого набора.
        artifact_type: Тип артефакта, к которому ведёт уведомление.
        artifact_id: Идентификатор артефакта; не текст и не PII.
        created_at: Серверное время создания.
        read_at: Время прочтения; `None` — непрочитано.

    Raises:
        ValueError: Если идентификаторы пусты или вид не соответствует артефакту.
    """

    notification_id: str
    user_id: str
    kind: NotificationKind
    artifact_type: NotificationArtifactType
    artifact_id: str
    created_at: datetime
    read_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить обязательные поля и соответствие вида артефакту."""
        for field_name in ('notification_id', 'user_id', 'artifact_id'):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'Уведомление: пустое поле {field_name}.')
        expected = artifact_for(self.kind)
        if self.artifact_type is not expected:
            raise ValueError(
                f'Уведомление: вид {self.kind.value} ведёт к {expected.value}, а не к {self.artifact_type.value}.'
            )

    @property
    def is_read(self) -> bool:
        """Прочитано ли уведомление."""
        return self.read_at is not None
