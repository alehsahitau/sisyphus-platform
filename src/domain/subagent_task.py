"""Фоновые задачи саб-агентов: статусы, поколения и доставка результата.

Задача связывает родительский разговор и запуск со скрытым запуском воркера.
Исполнение, lease и журнал принадлежат run-core; агрегат хранит только то,
что нельзя вывести из запуска: статус, поколения инструкций, отметку доставки
и пробуждение родителя. Терминальный статус не перезаписывается.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from src.domain.exceptions import DomainError

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'DELIVERABLE_SUBAGENT_TASK_STATUSES',
    'MAX_SUBAGENT_TASK_TITLE_CHARS',
    'TERMINAL_SUBAGENT_TASK_STATUSES',
    'SubagentCancelSource',
    'SubagentTask',
    'SubagentTaskInput',
    'SubagentTaskStatus',
    'SubagentTaskTransitionError',
    'SubagentWorkspaceAccess',
]

#: Предел названия задачи для карточки и модели (совпадает с CHECK в SQL).
MAX_SUBAGENT_TASK_TITLE_CHARS = 200


class SubagentTaskStatus(StrEnum):
    """Хранимый статус задачи; терминальные значения не переходят дальше."""

    ACTIVE = 'active'
    SUCCEEDED = 'succeeded'
    FAILED = 'failed'
    CANCELLED = 'cancelled'
    EXPIRED = 'expired'


TERMINAL_SUBAGENT_TASK_STATUSES: frozenset[SubagentTaskStatus] = frozenset(
    {
        SubagentTaskStatus.SUCCEEDED,
        SubagentTaskStatus.FAILED,
        SubagentTaskStatus.CANCELLED,
        SubagentTaskStatus.EXPIRED,
    }
)

#: Терминальные исходы, которые доставляются родителю как результат.
#: Отмена пользователем остаётся локальным фактом и не ждёт доставки.
DELIVERABLE_SUBAGENT_TASK_STATUSES: frozenset[SubagentTaskStatus] = frozenset(
    {
        SubagentTaskStatus.SUCCEEDED,
        SubagentTaskStatus.FAILED,
        SubagentTaskStatus.EXPIRED,
    }
)


class SubagentWorkspaceAccess(StrEnum):
    """Правило записи воркера в workspace родительского разговора."""

    NONE = 'none'
    ARTIFACTS = 'artifacts'
    EXCLUSIVE = 'exclusive'


class SubagentCancelSource(StrEnum):
    """Источник кооперативной отмены задачи."""

    MODEL = 'model'
    USER = 'user'
    CASCADE = 'cascade'


class SubagentTaskTransitionError(DomainError):
    """Недопустимый переход статуса или поколения фоновой задачи."""

    code = 'subagent_task_transition_invalid'


_ALLOWED: dict[SubagentTaskStatus, frozenset[SubagentTaskStatus]] = {
    SubagentTaskStatus.ACTIVE: frozenset(TERMINAL_SUBAGENT_TASK_STATUSES),
    SubagentTaskStatus.SUCCEEDED: frozenset(),
    SubagentTaskStatus.FAILED: frozenset(),
    SubagentTaskStatus.CANCELLED: frozenset(),
    SubagentTaskStatus.EXPIRED: frozenset(),
}


def _require_text(value: object, *, field: str) -> str:
    """Проверить непустую строку; вернуть исходное значение без нормализации."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Фоновая задача: пустое поле {field}.')
    return value


def _optional_text(value: object, *, field: str) -> str | None:
    """Проверить необязательную строку: `None` либо непустое значение."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Фоновая задача: пустое поле {field}.')
    return value


def _require_int(value: object, *, field: str, minimum: int) -> int:
    """Проверить целое число не меньше порога; `bool` не считается числом."""
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f'Фоновая задача: поле {field} должно быть целым >= {minimum}.')
    return value


def _validate_task_fields(task: SubagentTask) -> None:
    """Проверить обязательные и необязательные текстовые поля задачи."""
    for field in (
        'task_id',
        'user_id',
        'parent_conversation_id',
        'parent_run_id',
        'root_run_id',
        'task_conversation_id',
        'agent_name',
        'title',
    ):
        _require_text(getattr(task, field), field=field)
    if len(task.title) > MAX_SUBAGENT_TASK_TITLE_CHARS:
        raise ValueError(f'Фоновая задача: title длиннее {MAX_SUBAGENT_TASK_TITLE_CHARS} символов.')
    for field in ('goal_id', 'current_run_id', 'result_run_id', 'error_code', 'wake_run_id'):
        _optional_text(getattr(task, field), field=field)


def _validate_task_enums_and_numbers(task: SubagentTask) -> None:
    """Проверить закрытые перечисления и монотонность поколений."""
    if not isinstance(task.workspace_access, SubagentWorkspaceAccess):
        raise ValueError('Фоновая задача: неизвестное правило workspace_access.')
    if not isinstance(task.status, SubagentTaskStatus):
        raise ValueError('Фоновая задача: неизвестный статус.')
    if task.cancel_source is not None and not isinstance(task.cancel_source, SubagentCancelSource):
        raise ValueError('Фоновая задача: неизвестный источник отмены.')
    _require_int(task.generation, field='generation', minimum=1)
    _require_int(task.settled_generation, field='settled_generation', minimum=0)
    _require_int(task.delivered_generation, field='delivered_generation', minimum=0)
    _require_int(task.wake_attempts, field='wake_attempts', minimum=0)
    if task.settled_generation > task.generation:
        raise ValueError('Фоновая задача: settled_generation больше generation.')
    if task.delivered_generation > task.settled_generation:
        raise ValueError('Фоновая задача: delivered_generation больше settled_generation.')


def _validate_task_terminal(task: SubagentTask) -> None:
    """Проверить согласованность `status`, `finished_at` и `settled_generation`."""
    if task.status is SubagentTaskStatus.ACTIVE:
        if task.finished_at is not None:
            raise ValueError('Фоновая задача: активная задача не может иметь finished_at.')
        return
    if task.finished_at is None:
        raise ValueError('Фоновая задача: терминальная задача требует finished_at.')
    if task.settled_generation != task.generation:
        raise ValueError('Фоновая задача: терминальная задача требует settled_generation == generation.')


@dataclass(frozen=True, slots=True)
class SubagentTask:
    """Задача фонового саб-агента и её состояние доставки.

    Attributes:
        task_id: Идентификатор задачи для инструментов и UI.
        user_id: Владелец из проверенного principal.
        parent_conversation_id: Разговор, в котором живёт родитель.
        parent_run_id: Запуск, чей tool call создал или обновил задачу.
        root_run_id: Корневой запуск цепочки (расход, fan-in, пробуждение).
        task_conversation_id: Скрытый разговор и thread_id воркера.
        agent_name: Внутреннее имя воркера.
        title: Короткое название для карточки и модели.
        workspace_access: Правило записи воркера в workspace родителя.
        deadline_at: Срок задачи.
        goal_id: Цель, если задача запущена в контуре цели.
        status: Хранимое состояние задачи.
        generation: Текущее поколение инструкции.
        settled_generation: Последнее закрытое поколение.
        delivered_generation: Последнее доставленное родителю поколение.
        current_run_id: Активный или последний запуск поколения.
        result_run_id: Запуск, чьё финальное сообщение — результат.
        error_code: Код отказа терминальной задачи.
        cancel_requested_at: Флаг кооперативной отмены.
        cancel_source: Источник отмены.
        wake_run_id: Continuation-запуск, созданный пробуждением.
        wake_attempts: Число попыток пробуждения.
        wake_after: Отложенное пробуждение.
        created_at/updated_at/finished_at: Времена создания, изменения и финала.

    Raises:
        ValueError: Если поля пусты или нарушены инварианты поколений и терминала.
    """

    task_id: str
    user_id: str
    parent_conversation_id: str
    parent_run_id: str
    root_run_id: str
    task_conversation_id: str
    agent_name: str
    title: str
    workspace_access: SubagentWorkspaceAccess
    deadline_at: datetime
    goal_id: str | None = None
    status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE
    generation: int = 1
    settled_generation: int = 0
    delivered_generation: int = 0
    current_run_id: str | None = None
    result_run_id: str | None = None
    error_code: str | None = None
    cancel_requested_at: datetime | None = None
    cancel_source: SubagentCancelSource | None = None
    wake_run_id: str | None = None
    wake_attempts: int = 0
    wake_after: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    finished_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить идентификаторы, поколения и согласованность терминала."""
        _validate_task_fields(self)
        _validate_task_enums_and_numbers(self)
        _validate_task_terminal(self)

    @property
    def is_terminal(self) -> bool:
        """Завершена ли задача: терминальный статус не перезаписывается."""
        return self.status in TERMINAL_SUBAGENT_TASK_STATUSES

    def can_transition_to(self, new_status: SubagentTaskStatus) -> bool:
        """Разрешён ли переход статуса в пределах текущего поколения."""
        if not isinstance(new_status, SubagentTaskStatus):
            return False
        return new_status in _ALLOWED[self.status]

    def with_status(
        self,
        new_status: SubagentTaskStatus,
        *,
        finished_at: datetime,
        result_run_id: str | None = None,
        error_code: str | None = None,
        updated_at: datetime | None = None,
    ) -> SubagentTask:
        """Вернуть копию с терминальным статусом текущего поколения.

        Raises:
            SubagentTaskTransitionError: Переход запрещён или задача уже терминальна.
        """
        if not self.can_transition_to(new_status):
            raise SubagentTaskTransitionError(
                f'Переход задачи {self.status.value} → {getattr(new_status, "value", new_status)} запрещён.'
            )
        return replace(
            self,
            status=new_status,
            settled_generation=self.generation,
            result_run_id=result_run_id,
            error_code=error_code,
            finished_at=finished_at,
            updated_at=updated_at or self.updated_at,
        )

    def with_new_generation(self, *, updated_at: datetime | None = None) -> SubagentTask:
        """Вернуть активную задачу со следующим поколением для уточнения работы.

        Предыдущий терминал остаётся в истории входов и сообщений; флаги отмены,
        счётчик попыток пробуждения и результат прошлого поколения очищаются,
        иначе новый `active` выглядел бы отменяемым или завершённым до запуска.
        """
        return replace(
            self,
            generation=self.generation + 1,
            status=SubagentTaskStatus.ACTIVE,
            finished_at=None,
            result_run_id=None,
            error_code=None,
            cancel_requested_at=None,
            cancel_source=None,
            wake_run_id=None,
            wake_attempts=0,
            wake_after=None,
            updated_at=updated_at or self.updated_at,
        )

    def with_cancel_requested(
        self,
        *,
        source: SubagentCancelSource,
        requested_at: datetime,
        updated_at: datetime | None = None,
    ) -> SubagentTask:
        """Отметить кооперативную отмену активной задачи (идемпотентно).

        Raises:
            ValueError: Источник отмены неизвестен.
            SubagentTaskTransitionError: Задача уже терминальна.
        """
        if not isinstance(source, SubagentCancelSource):
            raise ValueError('Фоновая задача: неизвестный источник отмены.')
        if self.status is not SubagentTaskStatus.ACTIVE:
            raise SubagentTaskTransitionError('Отменить можно только активную задачу.')
        if self.cancel_requested_at is not None:
            return self
        return replace(
            self,
            cancel_requested_at=requested_at,
            cancel_source=source,
            updated_at=updated_at or self.updated_at,
        )

    def with_delivered_generation(
        self,
        generation: int,
        *,
        updated_at: datetime | None = None,
    ) -> SubagentTask:
        """Монотонно отметить доставку закрытого поколения (`ACK` родителя).

        Raises:
            ValueError: Поколение не положительное или ещё не закрыто задачей.
        """
        _require_int(generation, field='generation', minimum=1)
        if generation > self.settled_generation:
            raise ValueError('Фоновая задача: нельзя доставить незакрытое поколение.')
        target = max(self.delivered_generation, generation)
        if target == self.delivered_generation:
            return self
        return replace(
            self,
            delivered_generation=target,
            updated_at=updated_at or self.updated_at,
        )


@dataclass(frozen=True, slots=True)
class SubagentTaskInput:
    """Инструкция поколения задачи и ключ идемпотентности её tool call.

    Attributes:
        task_id: Задача, к которой относится поколение.
        generation: Номер поколения инструкции.
        instruction: Текст инструкции воркеру (PII).
        source_run_id: Родительский запуск, чей tool call породил вход.
        source_tool_call_id: Идентификатор вызова инструмента.
        run_id: Дочерний запуск поколения после dispatch.
        created_at: Время создания входа.

    Raises:
        ValueError: Если идентификаторы или инструкция пусты либо поколение меньше 1.
    """

    task_id: str
    generation: int
    instruction: str
    source_run_id: str
    source_tool_call_id: str
    run_id: str | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить идентификаторы, инструкцию и номер поколения."""
        for field in ('task_id', 'instruction', 'source_run_id', 'source_tool_call_id'):
            _require_text(getattr(self, field), field=field)
        _require_int(self.generation, field='generation', minimum=1)
        _optional_text(self.run_id, field='run_id')
