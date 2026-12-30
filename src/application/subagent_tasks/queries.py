"""Owner-scoped запросы фоновых задач: карточки, список и фрагмент результата."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.events import EventKind
from src.application.subagent_tasks.dto import (
    SubagentTaskResultView,
    SubagentTaskView,
)
from src.application.subagent_tasks.settings import SubagentTaskSettings

if TYPE_CHECKING:
    from src.application.conversations.dto import MessageRecord
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from src.domain.subagent_task import SubagentTask, SubagentTaskStatus

__all__ = ['GetSubagentTaskQuery', 'GetSubagentTaskResultQuery', 'ListSubagentTasksQuery']

_MAX_PAGE = 100
_MAX_RESULT_CHUNK = 100_000


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь фоновой задачи.')
    return user_id.strip()


def _require_task_id(task_id: str) -> str:
    """Проверить непустой идентификатор задачи."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise InvalidCommandError('Не указана фоновая задача.')
    return task_id.strip()


class _ResultReader:
    """Чтение результата задачи из скрытого разговора с проверкой владельца."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        events: RunEventStorePort | None = None,
    ) -> None:
        self._conversations = conversations
        self._events = events

    async def message(self, task: SubagentTask) -> MessageRecord | None:
        """Вернуть финальное сообщение задачи только из её скрытого разговора."""
        if not task.result_run_id:
            return None
        message = await self._conversations.get_message_by_run(task.result_run_id, role='assistant')
        if message is None or message.conversation_id != task.task_conversation_id:
            return None
        return message

    async def result(self, task: SubagentTask) -> tuple[str, str]:
        """Вернуть текст и caveat результата: историю или терминальное событие."""
        message = await self.message(task)
        text = message.content if message is not None else ''
        caveat = message.caveat if message is not None else ''
        if self._events is None or not task.result_run_id:
            return text, caveat
        event = await self._events.find_last(run_id=task.result_run_id, kind=EventKind.RUN_TERMINAL)
        if event is None:
            return text, caveat
        payload = event.payload
        if not text:
            text = str(payload.get('final_text') or '')
        if not caveat:
            caveat = str(payload.get('answer_caveat') or payload.get('degraded_reason') or '')
        return text, caveat


class GetSubagentTaskQuery:
    """Одна карточка задачи владельца с безопасной выдержкой результата."""

    def __init__(
        self,
        *,
        subagent_tasks: SubagentTaskRepositoryPort,
        conversations: ConversationRepositoryPort,
        runs: RunRepositoryPort | None = None,
        events: RunEventStorePort | None = None,
        settings: SubagentTaskSettings | None = None,
    ) -> None:
        """Собрать запрос."""
        self._tasks = subagent_tasks
        self._runs = runs
        self._settings = settings or SubagentTaskSettings()
        self._results = _ResultReader(conversations=conversations, events=events)

    async def execute(self, *, user_id: str, task_id: str) -> SubagentTaskView:
        """Вернуть карточку задачи владельца; чужая неотличима от отсутствующей.

        Raises:
            InvalidCommandError: Пустой пользователь или идентификатор.
            NotFoundError: Задача не найдена или принадлежит другому.
        """
        actor = _require_user(user_id)
        target = _require_task_id(task_id)
        task = await self._tasks.get_for_user(user_id=actor, task_id=target)
        if task is None:
            raise NotFoundError('Фоновая задача не найдена.', details={'task_id': target})
        current_status = await self._current_run_status(task)
        content, caveat = await self._results.result(task)
        excerpt = content[: self._settings.result_message_chars]
        return SubagentTaskView.from_task(
            task,
            current_run_status=current_status,
            result_excerpt=excerpt,
            caveat=caveat,
        )

    async def _current_run_status(self, task: SubagentTask) -> str | None:
        """Вернуть статус текущего запуска активной задачи, если он доступен."""
        if self._runs is None or not task.current_run_id or task.is_terminal:
            return None
        run = await self._runs.get(task.current_run_id)
        return run.status.value if run is not None else None


class ListSubagentTasksQuery:
    """Список карточек задач владельца в разговоре."""

    def __init__(
        self,
        *,
        subagent_tasks: SubagentTaskRepositoryPort,
        runs: RunRepositoryPort | None = None,
    ) -> None:
        """Собрать запрос."""
        self._tasks = subagent_tasks
        self._runs = runs

    async def execute(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        status: SubagentTaskStatus | None = None,
        limit: int = 20,
    ) -> tuple[SubagentTaskView, ...]:
        """Вернуть задачи владельца от новых к старым без текста результатов.

        Raises:
            InvalidCommandError: Пустой владелец/разговор или недопустимый `limit`.
        """
        actor = _require_user(user_id)
        if not isinstance(parent_conversation_id, str) or not parent_conversation_id.strip():
            raise InvalidCommandError('Не указан разговор фоновых задач.')
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_PAGE:
            raise InvalidCommandError(
                f'Размер страницы фоновых задач должен быть в диапазоне 1..{_MAX_PAGE}.',
                details={'limit': limit},
            )
        tasks = await self._tasks.list_for_conversation(
            user_id=actor,
            parent_conversation_id=parent_conversation_id.strip(),
            status=status,
            limit=limit,
        )
        views: list[SubagentTaskView] = []
        for task in tasks:
            current_status = None
            if self._runs is not None and task.current_run_id and not task.is_terminal:
                run = await self._runs.get(task.current_run_id)
                current_status = run.status.value if run is not None else None
            views.append(SubagentTaskView.from_task(task, current_run_status=current_status))
        return tuple(views)


class GetSubagentTaskResultQuery:
    """Фрагмент финального результата задачи владельца для `check` и карточки."""

    def __init__(
        self,
        *,
        subagent_tasks: SubagentTaskRepositoryPort,
        conversations: ConversationRepositoryPort,
        settings: SubagentTaskSettings | None = None,
        runs: RunRepositoryPort | None = None,
        events: RunEventStorePort | None = None,
    ) -> None:
        """Собрать запрос."""
        self._tasks = subagent_tasks
        self._runs = runs
        self._settings = settings or SubagentTaskSettings()
        self._results = _ResultReader(conversations=conversations, events=events)

    async def execute(
        self,
        *,
        user_id: str,
        task_id: str,
        offset: int = 0,
        limit: int | None = None,
    ) -> SubagentTaskResultView:
        """Вернуть текстовый фрагмент результата; чужой `task_id` — `not_found`.

        Raises:
            InvalidCommandError: Пустой пользователь/идентификатор или offset/limit вне границ.
            NotFoundError: Задача не найдена или принадлежит другому.
        """
        actor = _require_user(user_id)
        target = _require_task_id(task_id)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise InvalidCommandError('Смещение результата должно быть неотрицательным.', details={'offset': offset})
        chunk_limit = self._settings.check_chunk_chars if limit is None else limit
        if (
            isinstance(chunk_limit, bool)
            or not isinstance(chunk_limit, int)
            or not 1 <= chunk_limit <= _MAX_RESULT_CHUNK
        ):
            raise InvalidCommandError(
                'Размер фрагмента результата вне допустимых границ.',
                details={'limit': chunk_limit},
            )
        task = await self._tasks.get_for_user(user_id=actor, task_id=target)
        if task is None:
            raise NotFoundError('Фоновая задача не найдена.', details={'task_id': target})
        content, caveat = await self._results.result(task)
        text = content[offset : offset + chunk_limit]
        next_offset = offset + len(text) if offset + len(text) < len(content) else None
        current_status = None
        if self._runs is not None and task.current_run_id and not task.is_terminal:
            run = await self._runs.get(task.current_run_id)
            current_status = run.status.value if run is not None else None
        return SubagentTaskResultView(
            task_id=task.task_id,
            public_status=SubagentTaskView.from_task(task, current_run_status=current_status).public_status,
            text=text,
            offset=offset,
            next_offset=next_offset,
            caveat=caveat,
            error_code=task.error_code,
        )
