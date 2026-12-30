"""Контракт ядра для durable async-делегирования саб-агентам.

`agent_core` не импортирует `application`: порт `SubagentTaskPort` и его DTO
объявлены здесь, а durable/local адаптеры связываются composition root.
Идентичность запуска (`user_id`, разговор, `run_id`, lease) в порт не входит:
адаптер берёт её из серверного run-контекста, поэтому аргументов идентичности
в схемах инструментов нет.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from src.agent_core.agents.settings import AsyncSubAgentSpec

__all__ = [
    'ASYNC_TASK_SIDE_EFFECT_TOOLS',
    'ASYNC_TASK_TOOL_NAMES',
    'AsyncSubAgentSpec',
    'SubagentTaskError',
    'SubagentTaskPort',
    'TaskEvent',
    'TaskHandle',
    'TaskOutcome',
    'TaskSnapshot',
    'tool_call_id_from_config',
]

#: Пять инструментов фонового делегирования; `task`/`task_*` не публикуются.
ASYNC_TASK_TOOL_NAMES: tuple[str, ...] = (
    'start_async_task',
    'check_async_task',
    'update_async_task',
    'cancel_async_task',
    'list_async_tasks',
)

#: Инструменты, меняющие состояние задач: без авторетрая и HITL не требуют.
ASYNC_TASK_SIDE_EFFECT_TOOLS: frozenset[str] = frozenset({'start_async_task', 'update_async_task', 'cancel_async_task'})


@dataclass(frozen=True, slots=True)
class TaskHandle:
    """Краткий ответ старта или уточнения фоновой задачи.

    Attributes:
        task_id: Идентификатор задачи для последующих вызовов.
        status: Модельный статус (`pending`, `running`, ...).
        generation: Номер поколения инструкции после операции.
        queued: Ждёт ли поколение запуска (текущий запуск ещё не завершён).
    """

    task_id: str
    status: str
    generation: int
    queued: bool = False


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    """Снимок задачи для `check`, `cancel` и `list` без скрытых run-ссылок.

    Attributes:
        task_id: Идентификатор задачи.
        agent_name: Внутреннее имя воркера.
        title: Короткое название задачи.
        status: Модельный статус (`pending`, `running`, `cancelling`, `success`,
            `error`, `cancelled`, `timeout`).
        generation: Текущее поколение инструкции.
        result_text: Фрагмент результата по `offset` (пусто для `list`).
        next_offset: Смещение следующего фрагмента либо `None`.
        caveat: Системная оговорка к результату.
        error_code: Код отказа терминальной задачи.
    """

    task_id: str
    agent_name: str
    title: str
    status: str
    generation: int
    result_text: str = ''
    next_offset: int | None = None
    caveat: str = ''
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """Готовый исход задачи для доставки родителю.

    Attributes:
        task_id: Идентификатор задачи.
        generation: Поколение, чей исход готов.
        agent_name: Внутреннее имя воркера.
        title: Короткое название задачи.
        status: Терминальный модельный статус (`success`, `error`, `cancelled`,
            `timeout`).
        caveat: Системная оговорка к результату.
        error_code: Код отказа терминальной задачи.
        result_excerpt: Выдержка результата до лимита сообщения.
    """

    task_id: str
    generation: int
    agent_name: str
    title: str
    status: str
    caveat: str = ''
    error_code: str | None = None
    result_excerpt: str = ''


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """JSON-совместимые метаданные уведомления о готовой задаче.

    Передаются в `add_notification_metadata(data=...)`; не содержат текста
    инструкции и полного результата.
    """

    task_id: str
    generation: int
    agent_name: str
    title: str
    status: str
    caveat: str = ''
    error_code: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """Вернуть словарь для `additional_kwargs['lc_data']`."""
        payload: dict[str, Any] = {
            'task_id': self.task_id,
            'generation': self.generation,
            'agent_name': self.agent_name,
            'title': self.title,
            'status': self.status,
        }
        if self.caveat:
            payload['caveat'] = self.caveat
        if self.error_code:
            payload['error_code'] = self.error_code
        return payload


class SubagentTaskError(Exception):
    """Ожидаемый структурный отказ порта фоновых задач.

    Инструменты возвращают его модели как envelope `{status: error, error_code,
    message, next_action}`; неожиданные исключения уходят в `ToolErrorMiddleware`.
    """

    def __init__(self, code: str, message: str, *, next_action: str = '') -> None:
        """Создать отказ с машинным кодом и следующим допустимым действием."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.next_action = next_action


@runtime_checkable
class SubagentTaskPort(Protocol):
    """Порт управления фоновыми задачами для `DurableSubAgentMiddleware`."""

    async def start(self, *, agent: str, instruction: str, tool_call_id: str) -> TaskHandle:
        """Принять задачу и вернуть её идентификатор; повтор tool call идемпотентен."""
        ...

    async def check(self, *, task_id: str, offset: int) -> TaskSnapshot:
        """Вернуть статус и фрагмент результата без блокирующего ожидания."""
        ...

    async def update(self, *, task_id: str, instruction: str, tool_call_id: str) -> TaskHandle:
        """Добавить поколение инструкции существующей задаче."""
        ...

    async def cancel(self, *, task_id: str) -> TaskSnapshot:
        """Запросить отмену задачи моделью."""
        ...

    async def list(self, *, status: str | None) -> tuple[TaskSnapshot, ...]:
        """Вернуть до 20 задач текущего разговора без текстов результатов."""
        ...

    async def pending_outcomes(self, *, limit: int) -> tuple[TaskOutcome, ...]:
        """Вернуть готовые недоставленные исходы текущего разговора."""
        ...

    async def acknowledge(self, *, deliveries: Mapping[str, int]) -> None:
        """Монотонно подтвердить доставку поколений родителю."""
        ...


def tool_call_id_from_config(config: Mapping[str, Any] | None) -> str:
    """Вернуть id вызова инструмента из metadata родительского `RunnableConfig`."""
    if not isinstance(config, Mapping):
        return ''
    metadata = config.get('metadata')
    if not isinstance(metadata, Mapping):
        return ''
    return str(metadata.get('lc_tool_call_id') or '').strip()
