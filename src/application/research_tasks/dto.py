"""DTO фоновых исследовательских задач."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.events import RunStatus
    from src.domain.research_task import ResearchTask, ResearchTaskStatus

__all__ = ['CancelResearchTaskCommand', 'CreateResearchTaskCommand', 'ResearchOverview', 'ResearchTaskView']


@dataclass(frozen=True, slots=True)
class ResearchOverview:
    """Лёгкая сводка без вопроса и ссылок на скрытый разговор."""

    title: str
    status: ResearchTaskStatus
    run_status: RunStatus | None = None


@dataclass(frozen=True, slots=True)
class CreateResearchTaskCommand:
    """Входные данные новой карточки исследования.

    Attributes:
        user_id: Владелец из проверенного principal.
        title: Короткое название карточки.
        question: Вопрос исследования.
    """

    user_id: str
    title: str
    question: str


@dataclass(frozen=True, slots=True)
class CancelResearchTaskCommand:
    """Команда отмены исследовательской задачи владельцем.

    Attributes:
        user_id: Владелец из проверенного principal.
        research_task_id: Отменяемая задача.
    """

    user_id: str
    research_task_id: str


@dataclass(frozen=True, slots=True)
class ResearchTaskView:
    """Безопасная проекция карточки задачи для UI.

    Внутренние `run_id` и `conversation_id` не выводятся: скрытый разговор не
    должен попадать в обычные маршруты чата.

    Attributes:
        research_task_id: Идентификатор задачи.
        title: Название карточки.
        question: Вопрос исследования.
        status: Текущий статус.
        error_code: Машинная причина отказа или деградации.
        created_at/updated_at: Времена создания и изменения.
    """

    research_task_id: str
    title: str
    question: str
    status: ResearchTaskStatus
    error_code: str
    created_at: datetime | None
    updated_at: datetime | None

    @classmethod
    def from_task(cls, task: ResearchTask) -> ResearchTaskView:
        """Построить проекцию из агрегата, не раскрывая связанные сущности."""
        return cls(
            research_task_id=task.research_task_id,
            title=task.title,
            question=task.question,
            status=task.status,
            error_code=task.error_code,
            created_at=task.created_at,
            updated_at=task.updated_at,
        )
