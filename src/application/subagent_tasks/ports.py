"""Порт хранилища фоновых задач саб-агентов и их поколений инструкций.

Чтение по `task_id` без `user_id` предназначено внутренним сценариям
worker'а и каскадной очистки; пользовательские действия адресуют задачу через
`get_for_user` и `list_for_conversation`. Запись переходов оптимистична по
поколению и статусу, а доставка результата обновляется монотонно.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from src.application.subagent_tasks.dto import SubagentRootUsage
    from src.domain.subagent_task import (
        SubagentTask,
        SubagentTaskInput,
        SubagentTaskStatus,
    )


@runtime_checkable
class SubagentBudgetGuardPort(Protocol):
    """Проверка остатка пользовательского бюджета перед стартом задачи."""

    async def ensure_available(self, *, user_id: str) -> None:
        """Пропустить старт либо поднять типизированный отказ бюджета."""
        ...


@runtime_checkable
class SubagentParentDeliveryPort(Protocol):
    """Чтение `subagent_deliveries` из последнего checkpoint родителя.

    Адаптер поверх LangGraph-checkpointer читает состояние графа треда
    (`thread_id == conversation_id`) и возвращает отображение
    `task_id → generation`, уже доставленное модели; без checkpointer
    возвращается пустое отображение, а повторная доставка всё равно
    отфильтруется состоянием графа.
    """

    async def deliveries(self, *, user_id: str, conversation_id: str) -> Mapping[str, int]:
        """Вернуть доставленные поколения задач из checkpoint родителя."""
        ...


@runtime_checkable
class SubagentFollowupAuthorizerPort(Protocol):
    """Повторная серверная проверка прав и доступности агента/модели для пробуждения."""

    async def authorize(self, *, user_id: str, agent_id: str, provider: str, model: str) -> bool:
        """Разрешено ли создать continuation-запуск с этими агентом и моделью."""
        ...


@runtime_checkable
class SubagentGoalProgressPort(Protocol):
    """Учёт расхода дочернего запуска в бюджете цели и возобновление решения."""

    async def charge_subagent_run(
        self,
        *,
        goal_id: str,
        run_id: str,
        tokens: int,
        cost_usd: float | None,
        wall_sec: int,
    ) -> bool:
        """Начислить расход запуска цели ровно один раз."""
        ...

    async def resume_after_subagent_tasks(self, *, goal_id: str) -> None:
        """Возобновить отложенное решение цели после закрытия её задач."""
        ...


__all__ = [
    'SubagentBudgetGuardPort',
    'SubagentFollowupAuthorizerPort',
    'SubagentGoalProgressPort',
    'SubagentParentDeliveryPort',
    'SubagentTaskRepositoryPort',
]


@runtime_checkable
class SubagentTaskRepositoryPort(Protocol):
    """Owner-scoped хранилище задач и входов поколений."""

    async def create_with_input(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
    ) -> tuple[SubagentTask, bool]:
        """Атомарно создать задачу и первый вход поколения.

        Повтор `(source_run_id, source_tool_call_id)` с той же инструкцией
        возвращает существующую задачу и `False`; тот же ключ с другой
        инструкцией поднимает `IdempotencyConflictError`. Задача и вход
        появляются одной транзакцией, иначе падение не оставляет сироту.

        Returns:
            Пару `(сохранённая задача, создана ли она этим вызовом)`.
        """
        ...

    async def add_generation(
        self,
        task: SubagentTask,
        task_input: SubagentTaskInput,
        *,
        expected_generation: int,
        expected_status: SubagentTaskStatus,
    ) -> tuple[SubagentTask, bool]:
        """Атомарно добавить вход нового поколения и обновить задачу с CAS.

        `task` и `task_input` описывают новое состояние: `task_input.task_id`
        совпадает с задачей, а `task_input.generation == task.generation`. CAS по
        `(task_id, expected_generation, expected_status)` не даёт перезаписать
        конкурентный переход или терминал. Повтор ключа источника с той же
        инструкцией возвращает текущую сохранённую задачу и `False`.

        Returns:
            Пару `(сохранённая задача, добавлено ли поколение этим вызовом)`.
        """
        ...

    async def save(
        self,
        task: SubagentTask,
        *,
        expected_generation: int,
        expected_status: SubagentTaskStatus,
    ) -> SubagentTask:
        """Сохранить переход состояния с optimistic CAS по поколению и статусу.

        Raises:
            VersionConflictError: Строка не найдена или изменилась конкурентно.
        """
        ...

    async def bind_run(
        self,
        *,
        task_id: str,
        generation: int,
        run_id: str,
        now: datetime,
    ) -> SubagentTask:
        """Привязать дочерний запуск к поколению и сделать его текущим.

        Заполняет `app.subagent_task_inputs.run_id` поколения и
        `app.subagent_tasks.current_run_id` в одной транзакции. Повтор с тем же
        `run_id` идемпотентен.

        Raises:
            VersionConflictError: Поколение занято другим запуском или задача изменилась.
        """
        ...

    async def acknowledge_deliveries(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        deliveries: Mapping[str, int],
        now: datetime,
    ) -> int:
        """Монотонно отметить доставленные поколения задач владельца разговора.

        `deliveries` — отображение `task_id → generation`. Отметка растёт только
        вверх и не выше `settled_generation`; чужие, удалённые и неизвестные
        задачи игнорируются. Возвращает число обновлённых задач.
        """
        ...

    async def get(self, task_id: str) -> SubagentTask | None:
        """Вернуть задачу по id без проверки владельца."""
        ...

    async def get_for_user(self, *, user_id: str, task_id: str) -> SubagentTask | None:
        """Вернуть задачу владельца; чужую или неизвестную — `None`."""
        ...

    async def get_by_task_conversation_id(self, task_conversation_id: str) -> SubagentTask | None:
        """Вернуть задачу по скрытому разговору воркера."""
        ...

    async def get_by_source_tool_call(
        self,
        *,
        source_run_id: str,
        source_tool_call_id: str,
    ) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу и вход по ключу идемпотентности tool call."""
        ...

    async def get_by_run_id(self, run_id: str) -> tuple[SubagentTask, SubagentTaskInput] | None:
        """Найти задачу и поколение по дочернему запуску."""
        ...

    async def list_inputs(self, task_id: str) -> tuple[SubagentTaskInput, ...]:
        """Вернуть входы поколений задачи по возрастанию generation."""
        ...

    async def get_input(self, task_id: str, generation: int) -> SubagentTaskInput | None:
        """Вернуть вход конкретного поколения либо `None`."""
        ...

    async def list_for_conversation(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        status: SubagentTaskStatus | None = None,
        limit: int = 20,
    ) -> tuple[SubagentTask, ...]:
        """Вернуть задачи владельца по родительскому разговору от новых к старым."""
        ...

    async def list_active(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи для sweep и обслуживания."""
        ...

    async def list_overdue(self, *, now: datetime, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи с истёкшим `deadline_at`."""
        ...

    async def list_pending_dispatch(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи, чьё последнее поколение ещё без запуска."""
        ...

    async def list_undelivered(
        self,
        *,
        parent_conversation_id: str | None = None,
        limit: int = 100,
    ) -> tuple[SubagentTask, ...]:
        """Вернуть терминальные задачи с недоставленным исходом.

        `parent_conversation_id` сужает выборку разговором пробуждения;
        `None` оставляет глобальный выбор для sweep.
        """
        ...

    async def select_undelivered_for_update(
        self,
        *,
        user_id: str,
        parent_conversation_id: str,
        limit: int = 100,
    ) -> tuple[SubagentTask, ...]:
        """Выбрать недоставленные исходы владельца разговора под `FOR UPDATE SKIP LOCKED`.

        Вызывается внутри транзакции пробуждения: строки заблокированы до
        commit, поэтому два конкурентных пробуждения не создают два запуска.
        """
        ...

    async def list_active_for_sweep(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи для sweep под `FOR UPDATE SKIP LOCKED`."""
        ...

    async def list_undelivered_for_sweep(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть недоставленные исходы для sweep под `FOR UPDATE SKIP LOCKED`."""
        ...

    async def list_deleted_conversation_tasks(self, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть задачи удалённых родительских или скрытых разговоров."""
        ...

    async def list_active_for_goal(self, goal_id: str, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи, запущенные в контуре цели."""
        ...

    async def count_active_for_goal(self, goal_id: str) -> int:
        """Сколько активных задач у цели."""
        ...

    async def list_active_for_root_run(self, root_run_id: str, *, limit: int = 100) -> tuple[SubagentTask, ...]:
        """Вернуть активные задачи корневого запуска (предупреждение о дубле)."""
        ...

    async def delete_task(self, task_id: str) -> bool:
        """Удалить задачу и каскад её входов; вернуть `True`, если строка была."""
        ...

    async def count_active_for_conversation(self, parent_conversation_id: str) -> int:
        """Сколько активных задач у родительского разговора."""
        ...

    async def count_active_for_user(self, user_id: str) -> int:
        """Сколько активных задач у владельца."""
        ...

    async def count_active_for_root_run(self, root_run_id: str) -> int:
        """Сколько активных задач у корневого запуска (fan-in)."""
        ...

    async def summarize_root_usage(
        self,
        root_run_id: str,
        *,
        user_id: str | None = None,
    ) -> SubagentRootUsage:
        """Собрать агрегат расхода дочерних запусков по `root_run_id`.

        При заданном `user_id` запрос ограничен задачами владельца.
        """
        ...

    async def has_active_exclusive_writer(self, parent_conversation_id: str) -> bool:
        """Есть ли у разговора активный эксклюзивный писатель."""
        ...
