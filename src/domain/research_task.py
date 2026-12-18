"""Фоновая исследовательская задача как доменный агрегат.

Карточка задачи связана один-к-одному с обычным durable-запуском: агрегат
хранит только пользовательский контракт и итоговый статус, а исполнение,
lease и журнал принадлежат run-core. Терминальный статус не перезаписывается
повторной доставкой финала.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

from src.domain.exceptions import DomainError

__all__ = [
    'RESEARCH_AGENT_ID',
    'TERMINAL_RESEARCH_TASK_STATUSES',
    'ResearchTask',
    'ResearchTaskStatus',
    'ResearchTaskTransitionError',
]

#: Единственный разрешённый агент фонового исследования.
RESEARCH_AGENT_ID = 'research_assistant'


class ResearchTaskStatus(StrEnum):
    """Состояние фоновой задачи; терминальные значения не переходят дальше."""

    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETED = 'completed'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    DEGRADED = 'degraded'


TERMINAL_RESEARCH_TASK_STATUSES: frozenset[ResearchTaskStatus] = frozenset(
    {
        ResearchTaskStatus.COMPLETED,
        ResearchTaskStatus.FAILED,
        ResearchTaskStatus.CANCELLED,
        ResearchTaskStatus.DEGRADED,
    }
)

_ALLOWED: dict[ResearchTaskStatus, frozenset[ResearchTaskStatus]] = {
    # Запуск может успеть завершиться до первого наблюдения `running`: финал
    # принимается из `queued`, иначе результат терялся бы в гонке с worker'ом.
    ResearchTaskStatus.QUEUED: frozenset(
        {
            ResearchTaskStatus.RUNNING,
            ResearchTaskStatus.COMPLETED,
            ResearchTaskStatus.FAILED,
            ResearchTaskStatus.CANCELLED,
            ResearchTaskStatus.DEGRADED,
        }
    ),
    ResearchTaskStatus.RUNNING: frozenset(
        {
            ResearchTaskStatus.COMPLETED,
            ResearchTaskStatus.FAILED,
            ResearchTaskStatus.CANCELLED,
            ResearchTaskStatus.DEGRADED,
        }
    ),
    ResearchTaskStatus.COMPLETED: frozenset(),
    ResearchTaskStatus.FAILED: frozenset(),
    ResearchTaskStatus.CANCELLED: frozenset(),
    ResearchTaskStatus.DEGRADED: frozenset(),
}


class ResearchTaskTransitionError(DomainError):
    """Недопустимый переход статуса исследовательской задачи."""

    code = 'research_task_transition_invalid'


@dataclass(frozen=True, slots=True)
class ResearchTask:
    """Карточка фоновой исследовательской задачи.

    Attributes:
        research_task_id: Идентификатор задачи.
        user_id: Владелец из проверенного principal.
        title: Короткое название карточки.
        question: Вопрос исследования; недоверенный пользовательский ввод.
        agent_id: Серверно закреплённый системный агент.
        status: Текущее состояние.
        run_id: Durable-запуск, связанный с задачей один-к-одному.
        conversation_id: Скрытый разговор запуска; наружу не отдаётся.
        error_code: Машинная причина отказа или деградации.
        created_at/updated_at: Время создания и последнего изменения.

    Raises:
        ValueError: Если обязательные поля пусты или ссылка запуска неполная.
    """

    research_task_id: str
    user_id: str
    title: str
    question: str
    agent_id: str = RESEARCH_AGENT_ID
    status: ResearchTaskStatus = ResearchTaskStatus.QUEUED
    run_id: str = ''
    conversation_id: str = ''
    error_code: str = ''
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить идентификаторы, агента и целостность ссылки на запуск."""
        for name in ('research_task_id', 'user_id', 'title', 'question', 'agent_id'):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'Исследовательская задача: пустое поле {name}.')
        if self.agent_id != RESEARCH_AGENT_ID:
            raise ValueError('Исследовательская задача: разрешён только системный агент research_assistant.')
        if not isinstance(self.status, ResearchTaskStatus):
            raise ValueError('Исследовательская задача: неизвестный статус.')
        if self.run_id and not self.conversation_id:
            raise ValueError('Исследовательская задача: запуск без скрытого разговора недопустим.')

    @property
    def is_terminal(self) -> bool:
        """Завершена ли задача без возможности смены итогового статуса."""
        return self.status in TERMINAL_RESEARCH_TASK_STATUSES

    def can_transition_to(self, new_status: ResearchTaskStatus) -> bool:
        """Разрешён ли переход в указанный статус из текущего."""
        return new_status in _ALLOWED[self.status]

    def with_status(self, new_status: ResearchTaskStatus, *, error_code: str = '') -> ResearchTask:
        """Вернуть копию задачи в новом статусе с машинной причиной.

        Raises:
            ResearchTaskTransitionError: Если переход запрещён или задача уже терминальна.
        """
        if new_status not in _ALLOWED[self.status]:
            raise ResearchTaskTransitionError(f'Переход задачи {self.status.value} → {new_status.value} запрещён.')
        return replace(self, status=new_status, error_code=str(error_code or '').strip())

    def with_run(self, *, run_id: str, conversation_id: str) -> ResearchTask:
        """Привязать durable-запуск и скрытый разговор, не меняя статус.

        Raises:
            ValueError: Если идентификаторы пусты или расходятся с уже привязанными.
        """
        target_run = str(run_id or '').strip()
        target_conversation = str(conversation_id or '').strip()
        if not target_run or not target_conversation:
            raise ValueError('Исследовательская задача: запуск и разговор обязательны.')
        if self.run_id and self.run_id != target_run:
            raise ValueError('Исследовательская задача: запуск уже привязан к другой задаче.')
        if self.conversation_id and self.conversation_id != target_conversation:
            raise ValueError('Исследовательская задача: разговор уже привязан к другой задаче.')
        return replace(self, run_id=target_run, conversation_id=target_conversation)
