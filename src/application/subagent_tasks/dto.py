"""DTO фоновых задач саб-агентов: команды, результаты и безопасные проекции."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.domain.subagent_task import (
    DELIVERABLE_SUBAGENT_TASK_STATUSES,
    SubagentCancelSource,
    SubagentTaskStatus,
)

if TYPE_CHECKING:
    from datetime import datetime

    from src.domain.subagent_task import SubagentTask, SubagentWorkspaceAccess

__all__ = [
    'CancelSubagentTaskCommand',
    'CancelSubagentTaskResult',
    'DispatchOutcome',
    'SettleOutcome',
    'StartSubagentTaskCommand',
    'StartSubagentTaskResult',
    'SubagentRootUsage',
    'SubagentTaskResultView',
    'SubagentTaskView',
    'UpdateSubagentTaskCommand',
    'UpdateSubagentTaskResult',
    'WakeOutcome',
]


def _public_status(task: SubagentTask, current_run_status: str | None) -> str:  # noqa: PLR0911 - явный маппинг статусов
    """Перевести хранимый статус и статус запуска в модельное/UI-значение."""
    if task.status is SubagentTaskStatus.ACTIVE:
        if task.cancel_requested_at is not None:
            return 'cancelling'
        if current_run_status == 'running':
            return 'running'
        return 'pending'
    if task.status is SubagentTaskStatus.SUCCEEDED:
        return 'success'
    if task.status is SubagentTaskStatus.FAILED:
        return 'error'
    if task.status is SubagentTaskStatus.CANCELLED:
        return 'cancelled'
    return 'timeout'


@dataclass(frozen=True, slots=True)
class SubagentTaskView:
    """Безопасная карточка задачи без скрытых разговоров и run-идентификаторов.

    Attributes:
        task_id: Идентификатор задачи для действий и карточки.
        agent_name: Внутреннее имя воркера.
        title: Короткое название задачи.
        status: Хранимый статус задачи.
        workspace_access: Правило записи воркера в workspace.
        generation: Текущее поколение инструкции.
        error_code: Код отказа терминальной задачи.
        deadline_at: Срок задачи.
        created_at/updated_at/finished_at: Времена жизненного цикла.
        public_status: Модельный/UI-статус (`pending`/`running`/...).
        cancel_requested: Выставлен ли флаг кооперативной отмены.
        result_excerpt: Безопасная выдержка результата владельцу.
        caveat: Системная оговорка к результату.
        has_result: Есть ли готовый результат для открытия владельцем.
        result_undelivered: Ждёт ли терминальный исход доставки родителю.
    """

    task_id: str
    agent_name: str
    title: str
    status: SubagentTaskStatus
    workspace_access: SubagentWorkspaceAccess
    generation: int
    error_code: str | None
    deadline_at: datetime
    created_at: datetime | None
    updated_at: datetime | None
    finished_at: datetime | None
    public_status: str = 'pending'
    cancel_requested: bool = False
    result_excerpt: str = ''
    caveat: str = ''
    has_result: bool = False
    result_undelivered: bool = False

    @classmethod
    def from_task(
        cls,
        task: SubagentTask,
        *,
        current_run_status: str | None = None,
        result_excerpt: str = '',
        caveat: str = '',
    ) -> SubagentTaskView:
        """Построить проекцию из агрегата, не раскрывая скрытые ссылки."""
        return cls(
            task_id=task.task_id,
            agent_name=task.agent_name,
            title=task.title,
            status=task.status,
            workspace_access=task.workspace_access,
            generation=task.generation,
            error_code=task.error_code,
            deadline_at=task.deadline_at,
            created_at=task.created_at,
            updated_at=task.updated_at,
            finished_at=task.finished_at,
            public_status=_public_status(task, current_run_status),
            cancel_requested=task.cancel_requested_at is not None,
            result_excerpt=result_excerpt,
            caveat=caveat,
            has_result=task.status is SubagentTaskStatus.SUCCEEDED and task.result_run_id is not None,
            result_undelivered=(
                task.status in DELIVERABLE_SUBAGENT_TASK_STATUSES
                and task.delivered_generation < task.settled_generation
            ),
        )


@dataclass(frozen=True, slots=True)
class SubagentRootUsage:
    """Агрегат расхода дочерних запусков одного корневого запуска.

    Считается по `app.subagent_tasks.root_run_id` и связке
    `app.subagent_task_inputs.run_id` с `app.run_metrics`; к строке родителя
    расход не прибавляется, чтобы исключить двойной учёт.

    Attributes:
        root_run_id: Корневой запуск, относительно которого собран агрегат.
        run_count: Число дочерних запусков, привязанных к поколениям задач.
        input_tokens/output_tokens/total_tokens: Суммы токенов по метрикам.
        cost_usd: Сумма известных стоимостей (без `NULL`-строк).
        priced_runs/unpriced_runs: Покрытие тарифом строк `app.run_metrics`.
        wall_ms: Суммарное wall clock дочерних запусков, миллисекунды.
    """

    root_run_id: str
    run_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    priced_runs: int = 0
    unpriced_runs: int = 0
    wall_ms: int = 0


@dataclass(frozen=True, slots=True)
class SubagentTaskResultView:
    """Фрагмент результата задачи для `check` и карточки владельца."""

    task_id: str
    public_status: str
    text: str
    offset: int
    next_offset: int | None
    caveat: str
    error_code: str | None


@dataclass(frozen=True, slots=True)
class StartSubagentTaskCommand:
    """Серверный контекст старта задачи из tool call родительского запуска."""

    user_id: str
    parent_conversation_id: str
    parent_run_id: str
    worker_id: str
    attempt: int
    agent_name: str
    instruction: str
    tool_call_id: str
    title: str = ''


@dataclass(frozen=True, slots=True)
class StartSubagentTaskResult:
    """Итог старта: задача, была ли она создана, и ждёт ли она запуска."""

    task: SubagentTaskView
    created: bool
    queued: bool


@dataclass(frozen=True, slots=True)
class UpdateSubagentTaskCommand:
    """Серверный контекст уточнения существующей задачи."""

    user_id: str
    parent_conversation_id: str
    parent_run_id: str
    worker_id: str
    attempt: int
    task_id: str
    instruction: str
    tool_call_id: str


@dataclass(frozen=True, slots=True)
class UpdateSubagentTaskResult:
    """Итог уточнения: новое поколение и признак ожидания запуска."""

    task: SubagentTaskView
    added: bool
    queued: bool


@dataclass(frozen=True, slots=True)
class CancelSubagentTaskCommand:
    """Команда отмены задачи владельцем или серверным каскадом."""

    actor_user_id: str
    task_id: str
    source: SubagentCancelSource = SubagentCancelSource.USER
    parent_conversation_id: str = ''


@dataclass(frozen=True, slots=True)
class CancelSubagentTaskResult:
    """Итог отмены: фактическая карточка и признак кооперативной остановки."""

    task: SubagentTaskView
    cancelling: bool


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Результат попытки создать запуск для ожидающего поколения."""

    task_id: str
    run_id: str | None = None
    created: bool = False
    queued: bool = False


@dataclass(frozen=True, slots=True)
class SettleOutcome:
    """Результат закрытия поколения по терминальному запуску."""

    task_id: str
    settled: bool = False
    stale: bool = False
    dispatched: bool = False
    task: SubagentTask | None = None


@dataclass(frozen=True, slots=True)
class WakeOutcome:
    """Результат пробуждения простаивающего родителя."""

    wake_run_id: str | None = None
    attempted: int = 0
    notified: int = 0
    deferred: bool = False
    skipped_reason: str = ''
