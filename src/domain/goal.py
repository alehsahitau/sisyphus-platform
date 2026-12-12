"""Цель как доменный агрегат: ограниченный делегированный результат.

Цель живёт в разговоре и не является непрерывно исполняемой задачей: она
собирает дочерние запуски, требует проверяемый артефакт и отдельное решение
пользователя. План (шаги) — часть цели, но не доказательство результата.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

from src.domain.exceptions import DomainError

__all__ = [
    'ARTIFACT_REMOVED_REASON',
    'Goal',
    'GoalArtifactType',
    'GoalBudget',
    'GoalStatus',
    'GoalStep',
    'GoalTransitionError',
]


class GoalStatus(StrEnum):
    """Состояние цели; терминальные значения не переходят дальше."""

    DRAFT = 'draft'
    RUNNING = 'running'
    AWAITING_REVIEW = 'awaiting_review'
    COMPLETED = 'completed'
    DEGRADED = 'degraded'
    REJECTED = 'rejected'
    PAUSED = 'paused'
    CANCELLED = 'cancelled'


#: Терминальные статусы: изменения результата после них невозможны.
#: `rejected` терминален только при удалённом артефакте (см. `is_terminal`).
TERMINAL_GOAL_STATUSES: frozenset[GoalStatus] = frozenset(
    {GoalStatus.COMPLETED, GoalStatus.DEGRADED, GoalStatus.CANCELLED}
)

#: Причина отказа, после которой новая итерация бессмысленна: артефакта нет.
ARTIFACT_REMOVED_REASON = 'artifact_removed'

#: Статусы, при которых разговор считается занятым целью.
BUSY_GOAL_STATUSES: frozenset[GoalStatus] = frozenset({GoalStatus.RUNNING})

#: Статусы, при которых цель считается открытой (одна на разговор).
OPEN_GOAL_STATUSES: frozenset[GoalStatus] = frozenset(
    {GoalStatus.DRAFT, GoalStatus.RUNNING, GoalStatus.AWAITING_REVIEW, GoalStatus.PAUSED}
)


class GoalArtifactType(StrEnum):
    """Тип проверяемого результата цели."""

    DOCUMENT = 'document'


class GoalTransitionError(DomainError):
    """Недопустимый переход статуса цели."""

    code = 'goal_transition_invalid'


#: Разрешённые переходы. `rejected -> draft` — новая итерация в бюджете.
_ALLOWED: dict[GoalStatus, frozenset[GoalStatus]] = {
    GoalStatus.DRAFT: frozenset({GoalStatus.RUNNING, GoalStatus.PAUSED, GoalStatus.CANCELLED}),
    GoalStatus.RUNNING: frozenset(
        {GoalStatus.AWAITING_REVIEW, GoalStatus.DEGRADED, GoalStatus.PAUSED, GoalStatus.CANCELLED}
    ),
    GoalStatus.AWAITING_REVIEW: frozenset(
        {GoalStatus.COMPLETED, GoalStatus.REJECTED, GoalStatus.PAUSED, GoalStatus.CANCELLED}
    ),
    GoalStatus.PAUSED: frozenset({GoalStatus.RUNNING, GoalStatus.CANCELLED}),
    GoalStatus.REJECTED: frozenset({GoalStatus.DRAFT, GoalStatus.CANCELLED}),
    GoalStatus.COMPLETED: frozenset(),
    GoalStatus.DEGRADED: frozenset({GoalStatus.DRAFT, GoalStatus.CANCELLED}),
    GoalStatus.CANCELLED: frozenset(),
}


@dataclass(frozen=True, slots=True)
class GoalStep:
    """Проверяемый шаг цели: не «галочка», а ссылки и результат проверки."""

    content: str
    status: str = 'pending'
    input_refs: tuple[str, ...] = ()
    output_refs: tuple[str, ...] = ()
    verification: str = ''
    blocking_reason: str = ''


@dataclass(frozen=True, slots=True)
class GoalBudget:
    """Лимиты и потребление цели по всем дочерним запускам.

    `None` у лимита означает «не ограничено»; потребление всегда число, чтобы
    агрегат не зависел от наличия тарифа.
    """

    tokens: int | None = None
    cost_usd: float | None = None
    wall_sec: int | None = None
    consumed_tokens: int = 0
    consumed_cost_usd: float = 0.0
    consumed_wall_sec: int = 0

    def exhausted(self) -> bool:
        """Исчерпан ли хотя бы один заданный лимит."""
        if self.tokens is not None and self.consumed_tokens >= self.tokens:
            return True
        if self.cost_usd is not None and self.consumed_cost_usd >= self.cost_usd:
            return True
        return self.wall_sec is not None and self.consumed_wall_sec >= self.wall_sec


@dataclass(frozen=True, slots=True)
class Goal:
    """Ограниченный делегированный результат пользователя.

    Attributes:
        goal_id: Идентификатор цели.
        user_id: Владелец из проверенного principal.
        conversation_id: Разговор, в котором цель видна и блокирует ход.
        agent_id: Разрешённый сервером агент.
        title: Короткое название для карточки.
        result_contract: Что именно должно быть подготовлено.
        status: Текущее состояние.
        profile_version: Версия профиля, на которой строится результат.
        context_ref: Нейтральная ссылка на внешний контекст цели (документ,
            снимок данных, вложение), если цель к нему привязана.
        steps: Проверяемые шаги плана.
        artifact_type/artifact_ref/artifact_version: Ссылка на результат.
        budget: Лимиты и потребление по дочерним запускам.
        blocking_reason: Машинная причина паузы, деградации или отказа.
        created_at/updated_at/decided_at: Время.

    Raises:
        ValueError: Если обязательные поля пусты или артефакт задан частично.
    """

    goal_id: str
    user_id: str
    conversation_id: str
    agent_id: str
    title: str
    result_contract: str
    status: GoalStatus = GoalStatus.DRAFT
    profile_version: int = 0
    context_ref: str = ''
    steps: tuple[GoalStep, ...] = ()
    artifact_type: GoalArtifactType | None = None
    artifact_ref: str = ''
    artifact_version: int = 0
    budget: GoalBudget = field(default_factory=GoalBudget)
    blocking_reason: str = ''
    created_at: datetime | None = None
    updated_at: datetime | None = None
    decided_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить идентификаторы и целостность ссылки на артефакт."""
        for name in ('goal_id', 'user_id', 'conversation_id', 'agent_id', 'title'):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'Цель: пустое поле {name}.')
        artifact_parts = (self.artifact_type is not None, bool(self.artifact_ref), self.artifact_version > 0)
        if any(artifact_parts) and not all(artifact_parts):
            raise ValueError('Цель: ссылка на артефакт задана частично.')
        if not isinstance(self.status, GoalStatus):
            raise ValueError('Цель: неизвестный статус.')

    @property
    def is_terminal(self) -> bool:
        """Завершена ли цель: обычный отказ допускает новую итерацию."""
        if self.status is GoalStatus.REJECTED:
            return self.blocking_reason == ARTIFACT_REMOVED_REASON
        return self.status in TERMINAL_GOAL_STATUSES

    @property
    def blocks_conversation(self) -> bool:
        """Занимает ли цель разговор прямо сейчас."""
        return self.status in BUSY_GOAL_STATUSES

    @property
    def has_artifact(self) -> bool:
        """Есть ли проверяемая ссылка на результат."""
        return self.artifact_type is not None and bool(self.artifact_ref) and self.artifact_version > 0

    def can_transition_to(self, new_status: GoalStatus) -> bool:
        """Разрешён ли переход в `new_status` из текущего состояния цели.

        Учитывает не только карту переходов, но и запрет новой итерации после
        удаления артефакта и требование артефакта для отправки на ревью.
        """
        if new_status not in _ALLOWED[self.status]:
            return False
        if self.status is GoalStatus.REJECTED and self.blocking_reason == ARTIFACT_REMOVED_REASON:
            return False
        return not (new_status is GoalStatus.AWAITING_REVIEW and not self.has_artifact)

    def with_status(self, new_status: GoalStatus, *, reason: str = '') -> Goal:
        """Вернуть копию цели в новом статусе.

        Raises:
            GoalTransitionError: Если переход запрещён правилами агрегата.
        """
        if new_status not in _ALLOWED[self.status]:
            raise GoalTransitionError(f'Переход цели {self.status.value} → {new_status.value} запрещён.')
        if self.status is GoalStatus.REJECTED and self.blocking_reason == ARTIFACT_REMOVED_REASON:
            raise GoalTransitionError('Артефакт цели удалён: новая итерация невозможна.')
        if new_status is GoalStatus.AWAITING_REVIEW and not self.has_artifact:
            raise GoalTransitionError('Цель нельзя отправить на ревью без артефакта.')
        if new_status is GoalStatus.COMPLETED and self.status is not GoalStatus.AWAITING_REVIEW:
            raise GoalTransitionError('Завершить цель может только решение пользователя на ревью.')
        return replace(self, status=new_status, blocking_reason=reason)

    def with_artifact(self, *, artifact_type: GoalArtifactType, artifact_ref: str, artifact_version: int) -> Goal:
        """Привязать проверяемый артефакт к цели.

        Raises:
            ValueError: Если ссылка неполная.
        """
        candidate = replace(
            self,
            artifact_type=artifact_type,
            artifact_ref=str(artifact_ref).strip(),
            artifact_version=int(artifact_version),
        )
        if not candidate.has_artifact:
            raise ValueError('Цель: артефакт должен иметь тип, ссылку и версию.')
        return candidate


def steps_from(raw: object) -> tuple[GoalStep, ...]:
    """Собрать шаги цели из JSONB-значения.

    Битый или чужой формат не роняет чтение цели: шаг пропускается, а не
    подменяется выдуманным содержимым.
    """
    if not isinstance(raw, list):
        return ()
    steps: list[GoalStep] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        content = str(item.get('content') or '').strip()
        if not content:
            continue
        steps.append(
            GoalStep(
                content=content,
                status=str(item.get('status') or 'pending'),
                input_refs=tuple(str(ref) for ref in item.get('input_refs') or ()),
                output_refs=tuple(str(ref) for ref in item.get('output_refs') or ()),
                verification=str(item.get('verification') or ''),
                blocking_reason=str(item.get('blocking_reason') or ''),
            )
        )
    return tuple(steps)
