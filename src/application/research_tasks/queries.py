"""Запросы исследовательских задач: карточка, список и итоговый ответ."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.events import RunStatus
from src.application.research_tasks.dto import ResearchOverview, ResearchTaskView
from src.application.research_tasks.progress import terminal_status_for_run
from src.application.shared.query_limits import MAX_WORKSPACE_PAGE
from src.domain.research_task import TERMINAL_RESEARCH_TASK_STATUSES, ResearchTaskStatus

if TYPE_CHECKING:
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.domain.research_task import ResearchTask

__all__ = ['GetResearchTaskQuery', 'GetResearchTaskResultQuery', 'ListResearchTasksQuery']


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь исследовательской задачи.')
    return user_id.strip()


def _require_task_id(research_task_id: str) -> str:
    """Проверить непустой идентификатор задачи."""
    if not isinstance(research_task_id, str) or not research_task_id.strip():
        raise InvalidCommandError('Не указана исследовательская задача.')
    return research_task_id.strip()


async def _owned_task(tasks: ResearchTaskRepositoryPort, *, actor: str, task_id: str) -> ResearchTask:
    """Вернуть задачу владельца или единый отказ, не раскрывая существование."""
    task = await tasks.get(task_id)
    if task is None or task.user_id != actor:
        raise NotFoundError('Исследовательская задача не найдена.', details={'research_task_id': task_id})
    return task


class GetResearchTaskQuery:
    """Одна исследовательская задача владельца."""

    def __init__(self, *, tasks: ResearchTaskRepositoryPort) -> None:
        """Собрать запрос."""
        self._tasks = tasks

    async def execute(self, *, user_id: str, research_task_id: str) -> ResearchTaskView:
        """Вернуть карточку задачи владельца.

        Raises:
            InvalidCommandError: Пустой пользователь или идентификатор.
            NotFoundError: Задача не найдена или принадлежит другому.
        """
        actor = _require_user(user_id)
        task = await _owned_task(self._tasks, actor=actor, task_id=_require_task_id(research_task_id))
        return ResearchTaskView.from_task(task)


class ListResearchTasksQuery:
    """Список исследовательских задач владельца от новых к старым."""

    def __init__(self, *, tasks: ResearchTaskRepositoryPort) -> None:
        """Собрать запрос."""
        self._tasks = tasks

    async def overview(self, *, user_id: str, limit: int = 50) -> tuple[ResearchOverview, ...]:
        """Сверить отображение с запуском без записи статуса или завершения ещё не привязанной задачи."""
        actor = _require_user(user_id)
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError('Недопустимый размер сводки исследований.')
        rows = await self._tasks.list_overview(user_id=actor, limit=limit)
        result: list[ResearchOverview] = []
        for row in rows:
            status = row.status
            if status not in TERMINAL_RESEARCH_TASK_STATUSES and row.run_status is not None:
                if row.run_status in {RunStatus.RUNNING, RunStatus.AWAITING_DECISION}:
                    status = ResearchTaskStatus.RUNNING
                else:
                    status = terminal_status_for_run(row.run_status) or status
            result.append(ResearchOverview(title=row.title, status=status))
        return tuple(result)

    async def execute(self, *, user_id: str, limit: int = 50) -> tuple[ResearchTaskView, ...]:
        """Вернуть карточки задач владельца.

        Raises:
            InvalidCommandError: Пустой пользователь или `limit` вне диапазона.
        """
        actor = _require_user(user_id)
        if not 1 <= limit <= MAX_WORKSPACE_PAGE:
            raise InvalidCommandError(
                f'Размер страницы задач должен быть в диапазоне 1..{MAX_WORKSPACE_PAGE}.',
                details={'limit': limit},
            )
        items = await self._tasks.list_for_user(user_id=actor, limit=limit)
        return tuple(ResearchTaskView.from_task(task) for task in items)


class GetResearchTaskResultQuery:
    """Итоговый текст ассистента задачи, доступный только её владельцу."""

    def __init__(
        self,
        *,
        tasks: ResearchTaskRepositoryPort,
        conversations: ConversationRepositoryPort,
    ) -> None:
        """Собрать запрос.

        Args:
            tasks: Хранилище задач (источник владельца и скрытого разговора).
            conversations: История разговоров для чтения ответа по запуску.
        """
        self._tasks = tasks
        self._conversations = conversations

    async def execute(self, *, user_id: str, research_task_id: str) -> str | None:
        """Вернуть финальный ответ ассистента либо `None`, если его ещё нет.

        Скрытый разговор читается по идентификатору из задачи только после
        проверки владельца задачи; обычные маршруты чата его не видят.

        Raises:
            InvalidCommandError: Пустой пользователь или идентификатор.
            NotFoundError: Задача не найдена или принадлежит другому.
        """
        actor = _require_user(user_id)
        task = await _owned_task(self._tasks, actor=actor, task_id=_require_task_id(research_task_id))
        if not task.run_id or not task.conversation_id:
            return None
        message = await self._conversations.get_message_by_run(task.run_id, role='assistant')
        if message is None or message.conversation_id != task.conversation_id:
            return None
        text = message.content.strip()
        return text or None
