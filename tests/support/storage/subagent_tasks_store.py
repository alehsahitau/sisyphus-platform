"""In-memory двойник хранилища фоновых задач саб-агентов для unit/contract."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.conversations.visibility import CONVERSATION_KIND_SUBAGENT
from src.application.errors import IdempotencyConflictError, VersionConflictError
from src.application.subagent_tasks.dto import SubagentRootUsage
from src.domain.subagent_task import SubagentTaskStatus
from tests.support.storage._locks import ReentrantLock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.domain.subagent_task import SubagentTask, SubagentTaskInput

__all__ = ['InMemorySubagentTaskRepository']

_EPOCH = datetime.min.replace(tzinfo=UTC)


class InMemorySubagentTaskRepository:
    """Задачи и входы поколений в памяти с CAS и откатом транзакции."""

    def __init__(self) -> None:
        """Создать пустое хранилище."""
        self._tasks: dict[str, SubagentTask] = {}
        self._inputs: dict[tuple[str, int], SubagentTaskInput] = {}
        self._lock = ReentrantLock()
        self._conversations: ConversationRepositoryPort | None = None

    def attach_conversations(self, conversations: ConversationRepositoryPort) -> None:
        """Подключить историю для sweep удалённых родительских разговоров."""
        self._conversations = conversations

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[None]:
        """Откатить состояние к снимку при исключении (эмуляция транзакции)."""
        async with self._lock:
            tasks = dict(self._tasks)
            inputs = dict(self._inputs)
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                if not succeeded:
                    self._tasks = tasks
                    self._inputs = inputs

    async def create_with_input(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
    ) -> tuple[SubagentTask, bool]:
        """Атомарно создать задачу и первый вход поколения."""
        if task_input.task_id != task.task_id or task_input.generation != task.generation:
            raise ValueError('Вход не соответствует задаче')
        async with self._lock:
            existing = self._pair_by_source(task_input.source_run_id, task_input.source_tool_call_id)
            if existing is not None:
                stored_input, stored_task = existing
                if stored_input.instruction != task_input.instruction:
                    raise IdempotencyConflictError(
                        'Вызов инструмента уже породил задачу с другой инструкцией.',
                        details={'source_run_id': task_input.source_run_id},
                    )
                return stored_task, False
            if task.task_id in self._tasks:
                raise IdempotencyConflictError(
                    'Задача с таким идентификатором уже существует.',
                    details={'task_id': task.task_id},
                )
            if any(item.task_conversation_id == task.task_conversation_id for item in self._tasks.values()):
                raise IdempotencyConflictError(
                    'Скрытый разговор уже связан с другой задачей.',
                    details={'task_conversation_id': task.task_conversation_id},
                )
            self._tasks[task.task_id] = task
            self._inputs[(task.task_id, task_input.generation)] = task_input
            return task, True

    async def add_generation(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
        *,
        expected_generation: int,
        expected_status: SubagentTaskStatus,
    ) -> tuple[SubagentTask, bool]:
        """Атомарно добавить вход поколения и обновить задачу с CAS."""
        if task_input.task_id != task.task_id or task_input.generation != task.generation:
            raise ValueError('Вход не соответствует задаче')
        async with self._lock:
            existing = self._pair_by_source(task_input.source_run_id, task_input.source_tool_call_id)
            if existing is not None:
                stored_input, stored_task = existing
                if stored_input.task_id != task_input.task_id or stored_input.instruction != task_input.instruction:
                    raise IdempotencyConflictError(
                        'Вызов инструмента уже породил другое поколение или инструкцию.',
                        details={'source_run_id': task_input.source_run_id},
                    )
                return stored_task, False
            current = self._tasks.get(task.task_id)
            if current is None or current.generation != expected_generation or current.status is not expected_status:
                raise VersionConflictError(
                    'Задача изменилась до сохранения поколения.',
                    details={'task_id': task.task_id},
                )
            key = (task.task_id, task_input.generation)
            if key in self._inputs:
                raise VersionConflictError(
                    'Поколение задачи уже занято другим входом.',
                    details={'task_id': task.task_id, 'generation': task_input.generation},
                )
            self._inputs[key] = task_input
            self._tasks[task.task_id] = task
            return task, True

    async def save(
        self,
        task: SubagentTask,
        *,
        expected_generation: int,
        expected_status: SubagentTaskStatus,
    ) -> SubagentTask:
        """Сохранить переход состояния с CAS по поколению и статусу."""
        async with self._lock:
            current = self._tasks.get(task.task_id)
            if current is None or current.generation != expected_generation or current.status is not expected_status:
                raise VersionConflictError(
                    'Задача изменилась или не найдена.',
                    details={'task_id': task.task_id},
                )
            self._tasks[task.task_id] = task
            return task

    async def bind_run(
        self,
        *,
        task_id: str,
        generation: int,
        run_id: str,
        now: datetime,
    ) -> SubagentTask:
        """Привязать дочерний запуск к поколению и сделать его текущим."""
        if not run_id.strip():
            raise ValueError('run_id обязателен')
        async with self._lock:
            task = self._tasks.get(task_id)
            task_input = self._inputs.get((task_id, generation))
            if task_input is None:
                raise VersionConflictError(
                    'Поколение задачи не найдено.',
                    details={'task_id': task_id, 'generation': generation},
                )
            if task_input.run_id not in (None, run_id):
                raise VersionConflictError(
                    'Поколение задачи уже привязано к другому запуску.',
                    details={'task_id': task_id, 'generation': generation},
                )
            if task is None or task.generation != generation:
                raise VersionConflictError(
                    'Задача изменилась до привязки запуска.',
                    details={'task_id': task_id, 'generation': generation},
                )
            if task_input.run_id is None:
                self._inputs[(task_id, generation)] = replace(task_input, run_id=run_id)
            updated = replace(task, current_run_id=run_id, updated_at=now)
            self._tasks[task_id] = updated
            return updated

    async def acknowledge_deliveries(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        deliveries: Mapping[str, int],
        now: datetime,
    ) -> int:
        """Монотонно отметить доставленные поколения задач владельца разговора."""
        async with self._lock:
            updated = 0
            for task_id, generation in deliveries.items():
                task = self._tasks.get(task_id)
                if task is None or task.user_id != user_id or task.parent_conversation_id != parent_conversation_id:
                    continue
                if isinstance(generation, bool) or not isinstance(generation, int):
                    continue
                if generation < 1 or generation > task.settled_generation:
                    continue
                if task.delivered_generation >= generation:
                    continue
                self._tasks[task_id] = replace(
                    task,
                    delivered_generation=generation,
                    updated_at=now,
                )
                updated += 1
            return updated

    async def get(self, task_id: str) -> SubagentTask | None:
        """Вернуть задачу по id без проверки владельца."""
        async with self._lock:
            return self._tasks.get(task_id)

    async def get_for_user(self, *, user_id: str, task_id: str) -> SubagentTask | None:
        """Вернуть задачу владельца; чужую или неизвестную — `None`."""
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.user_id != user_id:
                return None
            return task

    async def get_by_task_conversation_id(self, task_conversation_id: str) -> SubagentTask | None:
        """Вернуть задачу по скрытому разговору воркера."""
        async with self._lock:
            return next(
                (task for task in self._tasks.values() if task.task_conversation_id == task_conversation_id),
                None,
            )

    async def get_by_source_tool_call(
        self,
        *,
        source_run_id: str,
        source_tool_call_id: str,
    ) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу и вход по ключу идемпотентности tool call."""
        async with self._lock:
            existing = self._pair_by_source(source_run_id, source_tool_call_id)
            if existing is None:
                return None
            stored_input, stored_task = existing
            return stored_task, stored_input

    async def get_by_run_id(self, run_id: str) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу и поколение по дочернему запуску."""
        if not run_id:
            return None
        async with self._lock:
            stored_input = next((item for item in self._inputs.values() if item.run_id == run_id), None)
            if stored_input is None:
                return None
            stored_task = self._tasks.get(stored_input.task_id)
            if stored_task is None:
                return None
            return stored_task, stored_input

    async def list_inputs(self, task_id: str) -> tuple[SubagentTaskInput, ...]:
        """Вернуть входы поколений задачи по возрастанию generation."""
        async with self._lock:
            items = [item for item in self._inputs.values() if item.task_id == task_id]
        items.sort(key=lambda item: item.generation)
        return tuple(items)

    async def get_input(self, task_id: str, generation: int) -> SubagentTaskInput | None:
        """Вернуть вход конкретного поколения либо `None`."""
        async with self._lock:
            return self._inputs.get((task_id, generation))

    async def list_active_for_goal(self, goal_id: str, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи, запущенные в контуре цели."""
        async with self._lock:
            items = [
                task
                for task in self._tasks.values()
                if task.goal_id == goal_id and task.status is SubagentTaskStatus.ACTIVE
            ]
        items.sort(key=lambda task: (task.created_at or _EPOCH, task.task_id))
        return tuple(items[: max(0, limit)])

    async def count_active_for_goal(self, goal_id: str) -> int:
        """Сколько активных задач у цели."""
        async with self._lock:
            return sum(
                1
                for task in self._tasks.values()
                if task.goal_id == goal_id and task.status is SubagentTaskStatus.ACTIVE
            )

    async def list_active_for_root_run(self, root_run_id: str, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи корневого запуска."""
        async with self._lock:
            items = [
                task
                for task in self._tasks.values()
                if task.root_run_id == root_run_id and task.status is SubagentTaskStatus.ACTIVE
            ]
        items.sort(key=lambda task: (task.created_at or _EPOCH, task.task_id))
        return tuple(items[: max(0, limit)])

    async def select_undelivered_for_update(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        limit: int = 100,
    ) -> tuple[SubagentTask, ...]:
        """Выбрать недоставленные исходы владельца разговора (in-memory lock транзакции)."""
        items = await self.list_undelivered(parent_conversation_id=parent_conversation_id, limit=limit * 4)
        filtered = [item for item in items if item.user_id == user_id]
        return tuple(filtered[: max(0, limit)])

    async def list_active_for_sweep(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи для sweep."""
        return await self.list_active(limit=limit)

    async def list_undelivered_for_sweep(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть недоставленные исходы для sweep."""
        return await self.list_undelivered(limit=limit)

    async def list_deleted_conversation_tasks(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть задачи удалённого/отсутствующего родителя или недоступного `subagent`-разговора."""
        if self._conversations is None:
            return ()
        async with self._lock:
            snapshot = list(self._tasks.values())
        records = getattr(self._conversations, '_conversations', None)
        deleted_ids = getattr(self._conversations, '_deleted', {})
        if not isinstance(records, dict):
            # Неизвестный двойник: пользуемся только пользовательским чтением.
            deleted: list[SubagentTask] = []
            for task in snapshot:
                if await self._conversations.get(task.parent_conversation_id) is None:
                    deleted.append(task)
        else:
            deleted = []
            for task in snapshot:
                parent = records.get(task.parent_conversation_id)
                hidden = records.get(task.task_conversation_id)
                parent_gone = parent is None or task.parent_conversation_id in deleted_ids
                hidden_gone = (
                    hidden is None
                    or task.task_conversation_id in deleted_ids
                    or hidden.conversation_kind != CONVERSATION_KIND_SUBAGENT
                )
                if parent_gone or hidden_gone:
                    deleted.append(task)
        deleted.sort(key=lambda task: (task.updated_at or _EPOCH, task.task_id))
        return tuple(deleted[: max(0, limit)])

    async def delete_task(self, task_id: str) -> bool:
        """Удалить задачу и каскад её входов; вернуть `True`, если строка была."""
        async with self._lock:
            if self._tasks.pop(task_id, None) is None:
                return False
            for key in [key for key in self._inputs if key[0] == task_id]:
                self._inputs.pop(key, None)
            return True

    async def list_for_conversation(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        status: SubagentTaskStatus | None = None,
        limit: int = 20,
    ) -> tuple[SubagentTask, ...]:
        """Вернуть задачи владельца по родительскому разговору от новых к старым."""
        async with self._lock:
            items = [
                task
                for task in self._tasks.values()
                if task.user_id == user_id
                and task.parent_conversation_id == parent_conversation_id
                and (status is None or task.status is status)
            ]
        items.sort(key=lambda task: (task.created_at or _EPOCH, task.task_id), reverse=True)
        return tuple(items[: max(0, limit)])

    async def list_active(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи для sweep и обслуживания."""
        async with self._lock:
            items = [task for task in self._tasks.values() if task.status is SubagentTaskStatus.ACTIVE]
        items.sort(key=lambda task: (task.updated_at or _EPOCH, task.task_id))
        return tuple(items[: max(0, limit)])

    async def list_overdue(self, *, now: datetime, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи с истёкшим `deadline_at`."""
        async with self._lock:
            items = [
                task
                for task in self._tasks.values()
                if task.status is SubagentTaskStatus.ACTIVE and task.deadline_at <= now
            ]
        items.sort(key=lambda task: (task.deadline_at, task.task_id))
        return tuple(items[: max(0, limit)])

    async def list_pending_dispatch(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи, чьё последнее поколение ещё без запуска."""
        async with self._lock:
            items = []
            for task in self._tasks.values():
                if task.status is not SubagentTaskStatus.ACTIVE:
                    continue
                task_input = self._inputs.get((task.task_id, task.generation))
                if task_input is not None and task_input.run_id is None:
                    items.append(task)
        items.sort(key=lambda task: (task.updated_at or _EPOCH, task.task_id))
        return tuple(items[: max(0, limit)])

    async def list_undelivered(
        self,
        *,
        parent_conversation_id: str | None = None,
        limit: int = 100,
    ) -> tuple[SubagentTask, ...]:
        """Вернуть терминальные задачи с недоставленным исходом."""
        async with self._lock:
            items = [
                task
                for task in self._tasks.values()
                if task.status is not SubagentTaskStatus.ACTIVE
                and task.delivered_generation < task.settled_generation
                and (parent_conversation_id is None or task.parent_conversation_id == parent_conversation_id)
            ]
        items.sort(key=lambda task: (task.finished_at or _EPOCH, task.task_id))
        return tuple(items[: max(0, limit)])

    async def count_active_for_conversation(self, parent_conversation_id: str) -> int:
        """Сколько активных задач у родительского разговора."""
        async with self._lock:
            return sum(
                1
                for task in self._tasks.values()
                if task.parent_conversation_id == parent_conversation_id and task.status is SubagentTaskStatus.ACTIVE
            )

    async def count_active_for_user(self, user_id: str) -> int:
        """Сколько активных задач у владельца."""
        async with self._lock:
            return sum(
                1
                for task in self._tasks.values()
                if task.user_id == user_id and task.status is SubagentTaskStatus.ACTIVE
            )

    async def count_active_for_root_run(self, root_run_id: str) -> int:
        """Сколько активных задач у корневого запуска (fan-in)."""
        async with self._lock:
            return sum(
                1
                for task in self._tasks.values()
                if task.root_run_id == root_run_id and task.status is SubagentTaskStatus.ACTIVE
            )

    async def summarize_root_usage(
        self,
        root_run_id: str,
        *,
        user_id: str | None = None,
    ) -> SubagentRootUsage:
        """Посчитать число привязанных дочерних запусков корня без токенов.

        Токены и стоимость живут в `app.run_metrics` PostgreSQL-адаптера;
        in-memory двойник хранит только связь задачи с запуском.
        """
        async with self._lock:
            task_ids = {
                task.task_id
                for task in self._tasks.values()
                if task.root_run_id == root_run_id and (user_id is None or task.user_id == user_id)
            }
            run_count = sum(
                1
                for (task_id, _generation), item in self._inputs.items()
                if task_id in task_ids and item.run_id is not None
            )
        return SubagentRootUsage(root_run_id=root_run_id, run_count=run_count)

    async def has_active_exclusive_writer(self, parent_conversation_id: str) -> bool:
        """Есть ли у разговора активный эксклюзивный писатель."""
        async with self._lock:
            return any(
                task.parent_conversation_id == parent_conversation_id
                and task.status is SubagentTaskStatus.ACTIVE
                and task.workspace_access.value == 'exclusive'
                for task in self._tasks.values()
            )

    def _pair_by_source(
        self,
        source_run_id: str,
        source_tool_call_id: str,
    ) -> tuple[SubagentTaskInput, SubagentTask] | None:
        """Найти вход по ключу источника и его задачу (вызывается под lock)."""
        stored_input = next(
            (
                item
                for item in self._inputs.values()
                if item.source_run_id == source_run_id and item.source_tool_call_id == source_tool_call_id
            ),
            None,
        )
        if stored_input is None:
            return None
        stored_task = self._tasks.get(stored_input.task_id)
        if stored_task is None:
            return None
        return stored_input, stored_task
