"""Порт хранения фоновых исследовательских задач.

Чтение по идентификатору не проверяет владельца: ACL живёт в сценариях.
Сохранение оптимистично по ожидаемому статусу и не перезаписывает терминал.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.research_tasks.dto import ResearchOverview
    from src.domain.research_task import ResearchTask, ResearchTaskStatus

__all__ = ['ResearchTaskRepositoryPort']


@runtime_checkable
class ResearchTaskRepositoryPort(Protocol):
    """Хранилище карточек исследовательских задач."""

    async def create(self, task: ResearchTask) -> ResearchTask:
        """Сохранить задачу; повтор с тем же id возвращает существующую."""
        ...

    async def get(self, research_task_id: str) -> ResearchTask | None:
        """Вернуть задачу по id без проверки владельца."""
        ...

    async def get_by_run_id(self, run_id: str) -> ResearchTask | None:
        """Вернуть задачу, связанную с durable-запуском."""
        ...

    async def get_by_conversation_id(self, conversation_id: str) -> ResearchTask | None:
        """Вернуть задачу скрытого разговора."""
        ...

    async def attach_run(
        self,
        *,
        research_task_id: str,
        run_id: str,
        conversation_id: str,
        now: datetime,
    ) -> ResearchTask:
        """Привязать запуск и скрытый разговор, сохранив актуальный статус."""
        ...

    async def save(self, task: ResearchTask, *, expected_status: ResearchTaskStatus) -> ResearchTask:
        """Сохранить переход; конфликт статуса или терминал дают ошибку."""
        ...

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[ResearchTask, ...]:
        """Вернуть задачи владельца от новых к старым."""
        ...

    async def list_overview(self, *, user_id: str, limit: int) -> tuple[ResearchOverview, ...]:
        """Прочитать заголовки и состояния задач вместе с состояниями их запусков."""
        ...
