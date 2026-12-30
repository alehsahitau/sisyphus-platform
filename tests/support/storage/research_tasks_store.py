"""In-memory хранилище исследовательских задач для unit/contract-контура."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.application.errors import NotFoundError, VersionConflictError
from src.application.research_tasks.dto import ResearchOverview
from tests.support.storage._locks import ReentrantLock

if TYPE_CHECKING:
    from src.domain.research_task import ResearchTask, ResearchTaskStatus

__all__ = ['InMemoryResearchTaskRepository']

_EPOCH = datetime.min.replace(tzinfo=UTC)


class InMemoryResearchTaskRepository:
    """Карточки исследовательских задач в памяти процесса."""

    def __init__(self) -> None:
        """Создать пустое хранилище."""
        self._items: dict[str, ResearchTask] = {}
        self._lock = ReentrantLock()

    async def create(self, task: ResearchTask) -> ResearchTask:
        """Сохранить задачу; повтор с тем же id возвращает существующую."""
        async with self._lock:
            existing = self._items.get(task.research_task_id)
            if existing is not None:
                return existing
            self._items[task.research_task_id] = task
            return task

    async def get(self, research_task_id: str) -> ResearchTask | None:
        """Вернуть задачу по id."""
        return self._items.get(research_task_id)

    async def get_by_run_id(self, run_id: str) -> ResearchTask | None:
        """Вернуть задачу связанного запуска."""
        if not run_id:
            return None
        for task in self._items.values():
            if task.run_id == run_id:
                return task
        return None

    async def get_by_conversation_id(self, conversation_id: str) -> ResearchTask | None:
        """Вернуть задачу скрытого разговора."""
        if not conversation_id:
            return None
        for task in self._items.values():
            if task.conversation_id == conversation_id:
                return task
        return None

    async def attach_run(
        self,
        *,
        research_task_id: str,
        run_id: str,
        conversation_id: str,
        now: datetime,
    ) -> ResearchTask:
        """Привязать запуск и разговор, не меняя статус."""
        async with self._lock:
            existing = self._items.get(research_task_id)
            if existing is None:
                raise NotFoundError(
                    'Исследовательская задача не найдена.', details={'research_task_id': research_task_id}
                )
            if existing.run_id and existing.run_id != run_id:
                raise VersionConflictError(
                    'Задача уже связана с другим запуском.',
                    details={'research_task_id': research_task_id},
                )
            updated = replace(existing, run_id=run_id, conversation_id=conversation_id, updated_at=now)
            self._items[research_task_id] = updated
            return updated

    async def save(self, task: ResearchTask, *, expected_status: ResearchTaskStatus) -> ResearchTask:
        """Сохранить переход; конфликт статуса или терминал дают ошибку."""
        async with self._lock:
            existing = self._items.get(task.research_task_id)
            if existing is None or existing.status is not expected_status or existing.is_terminal:
                raise VersionConflictError(
                    'Исследовательская задача уже изменилась.',
                    details={'research_task_id': task.research_task_id},
                )
            stored = replace(
                task,
                run_id=task.run_id or existing.run_id,
                conversation_id=task.conversation_id or existing.conversation_id,
            )
            self._items[task.research_task_id] = stored
            return stored

    async def list_for_user(self, *, user_id: str, limit: int) -> tuple[ResearchTask, ...]:
        """Вернуть задачи владельца от новых к старым."""
        owned = [task for task in self._items.values() if task.user_id == user_id]
        owned.sort(key=lambda item: (item.created_at or _EPOCH, item.research_task_id), reverse=True)
        return tuple(owned[: max(0, limit)])

    async def list_overview(self, *, user_id: str, limit: int) -> tuple[ResearchOverview, ...]:
        """Без связанного run-хранилища показывается последнее состояние карточки."""
        tasks = await self.list_for_user(user_id=user_id, limit=limit)
        return tuple(ResearchOverview(title=task.title, status=task.status) for task in tasks)

    def _all(self) -> dict[str, Any]:
        """Вернуть внутренний словарь для диагностики в тестах."""
        return dict(self._items)
