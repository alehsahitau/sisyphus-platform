"""Middleware durable async-делегирования: пять инструментов и доставка исходов.

Инструменты работают через узкий порт `SubagentTaskPort`; идентичность запуска
и владелец берутся адаптером из серверного run-контекста, поэтому схемы
инструментов не содержат `user_id`, `conversation_id`, `parent_run_id` или
workspace. Готовые результаты доставляются перед ближайшим вызовом модели
(`abefore_model`) и подтверждаются после checkpoint (`aafter_agent`); состояние
`subagent_deliveries` хранит максимум поколения по задаче и дедуплицирует
повторную доставку.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, NotRequired

from langchain.agents.middleware.types import AgentMiddleware, AgentState
from langchain_core.messages import HumanMessage, SystemMessage, add_notification_metadata
from langchain_core.runnables import RunnableConfig  # noqa: TC002 - LangChain инспектирует аннотацию для инъекции config
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from src.agent_core.agents.async_subagents import (
    AsyncSubAgentSpec,
    SubagentTaskError,
    SubagentTaskPort,
    TaskEvent,
    TaskHandle,
    TaskOutcome,
    TaskSnapshot,
    tool_call_id_from_config,
)
from src.agent_core.prompts import async_subagent_rules, isolate_untrusted_block
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ModelRequest, ModelResponse

__all__ = [
    'DurableSubAgentMiddleware',
    'DurableSubAgentState',
    'create_durable_subagent_middleware',
    'merge_max_generation',
]

_log = get_logger(__name__)

_DEFAULT_MAX_OUTCOMES = 10
_DEFAULT_MAX_RESULT_CHARS = 6000
_DEFAULT_TIMEOUT_SEC = 5.0
_NOTIFICATION_SOURCE = 'async_subagent'
_RESULT_BLOCK_LABEL = 'subagent_result'


def merge_max_generation(
    left: Mapping[str, int] | None,
    right: Mapping[str, int] | None,
) -> dict[str, int]:
    """Слить отметки доставки, сохранив максимум поколения по каждой задаче."""
    merged: dict[str, int] = {}
    for source in (left, right):
        if not isinstance(source, Mapping):
            continue
        for task_id, generation in source.items():
            if not isinstance(task_id, str) or not task_id:
                continue
            if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
                continue
            if generation > merged.get(task_id, 0):
                merged[task_id] = generation
    return merged


class DurableSubAgentState(AgentState):
    """Состояние графа с монотонной отметкой доставленных исходов задач."""

    subagent_deliveries: Annotated[NotRequired[dict[str, int]], merge_max_generation]


class StartAsyncTaskArgs(BaseModel):
    """Аргументы `start_async_task` без полей идентичности."""

    model_config = ConfigDict(extra='forbid')

    description: str = Field(
        min_length=1, description='Самодостаточная инструкция задачи: цель, входы, формат, проверка.'
    )
    subagent_type: str = Field(min_length=1, description='Тип воркера из списка доступных в описании инструмента.')


class CheckAsyncTaskArgs(BaseModel):
    """Аргументы `check_async_task`."""

    model_config = ConfigDict(extra='forbid')

    task_id: str = Field(min_length=1, description='Идентификатор задачи из start_async_task.')
    offset: int = Field(default=0, ge=0, description='Смещение фрагмента результата.')


class UpdateAsyncTaskArgs(BaseModel):
    """Аргументы `update_async_task`."""

    model_config = ConfigDict(extra='forbid')

    task_id: str = Field(min_length=1, description='Идентификатор уточняемой задачи.')
    message: str = Field(min_length=1, description='Уточнение той же работы для нового поколения.')


class CancelAsyncTaskArgs(BaseModel):
    """Аргументы `cancel_async_task`."""

    model_config = ConfigDict(extra='forbid')

    task_id: str = Field(min_length=1, description='Идентификатор отменяемой задачи.')


class ListAsyncTasksArgs(BaseModel):
    """Аргументы `list_async_tasks`."""

    model_config = ConfigDict(extra='forbid')

    status_filter: str | None = Field(
        default=None,
        description='Необязательный фильтр статуса: pending, running, cancelling, success, error, cancelled, timeout.',
    )


class DurableSubAgentMiddleware(AgentMiddleware[DurableSubAgentState, Any, Any]):
    """Публиковать пять инструментов фонового делегирования и доставлять исходы."""

    state_schema = DurableSubAgentState

    def __init__(
        self,
        *,
        port: SubagentTaskPort,
        subagents: Sequence[AsyncSubAgentSpec] = (),
        max_outcomes: int = _DEFAULT_MAX_OUTCOMES,
        max_result_chars: int = _DEFAULT_MAX_RESULT_CHARS,
        timeout_sec: float = _DEFAULT_TIMEOUT_SEC,
        prompt_rules: str | None = None,
    ) -> None:
        """Собрать middleware с портом и списком допустимых воркеров.

        Args:
            port: Порт управления фоновыми задачами.
            subagents: Спеки воркеров, доступных `start_async_task`.
            max_outcomes: Сколько исходов доставлять за один вызов модели.
            max_result_chars: Предел текста результата в сообщении.
            timeout_sec: Таймаут чтения исходов и ACK.
            prompt_rules: Явный текст правил; `None` — шаблон из `PromptRegistry`.
        """
        super().__init__()
        self._port = port
        self._subagents = tuple(subagents)
        self._by_type: dict[str, AsyncSubAgentSpec] = {}
        for spec in self._subagents:
            for key in (spec.agent_type, spec.name):
                existing = self._by_type.get(key)
                if existing is not None and existing is not spec:
                    raise ValueError(f'дублируется тип async-воркера {key!r}')
                self._by_type[key] = spec
        self._max_outcomes = max(1, int(max_outcomes))
        self._max_result_chars = max(1, int(max_result_chars))
        self._timeout_sec = max(0.1, float(timeout_sec))
        self._prompt_rules = async_subagent_rules() if prompt_rules is None else prompt_rules
        self.tools = self._build_tools()

    def _build_tools(self) -> tuple[StructuredTool, ...]:
        """Собрать пять инструментов; других инструментов делегирования нет."""
        return (
            StructuredTool.from_function(
                coroutine=self._start_tool,
                name='start_async_task',
                description=self._start_description(),
                args_schema=StartAsyncTaskArgs,
            ),
            StructuredTool.from_function(
                coroutine=self._check_tool,
                name='check_async_task',
                description=(
                    'Вернуть статус фоновой задачи и фрагмент результата по offset. '
                    'Не блокирует; для продолжения используй next_offset.'
                ),
                args_schema=CheckAsyncTaskArgs,
            ),
            StructuredTool.from_function(
                coroutine=self._update_tool,
                name='update_async_task',
                description=(
                    'Уточнить ту же фоновую задачу новым поколением инструкции. '
                    'Возвращает generation и признак queued/started.'
                ),
                args_schema=UpdateAsyncTaskArgs,
            ),
            StructuredTool.from_function(
                coroutine=self._cancel_tool,
                name='cancel_async_task',
                description='Запросить отмену фоновой задачи; вернуть cancelled или cancelling.',
                args_schema=CancelAsyncTaskArgs,
            ),
            StructuredTool.from_function(
                coroutine=self._list_tool,
                name='list_async_tasks',
                description='Показать до 20 фоновых задач этого разговора без текстов результатов.',
                args_schema=ListAsyncTasksArgs,
            ),
        )

    def _start_description(self) -> str:
        """Описание `start_async_task` со списком доступных типов воркеров."""
        if not self._subagents:
            return 'Запустить фоновую задачу саб-агента; возвращает task_id сразу.'
        options = '; '.join(f'{spec.agent_type} — {spec.description}' for spec in self._subagents)
        return (
            'Запустить фоновую задачу саб-агента и сразу вернуть task_id. '
            f'Инструкция должна быть самодостаточной. Доступные типы: {options}.'
        )

    async def _start_tool(
        self,
        description: str,
        subagent_type: str,
        runnable_config: RunnableConfig,
    ) -> dict[str, Any]:
        """Запустить задачу выбранного типа."""
        spec = self._resolve_subagent(subagent_type)
        if spec is None:
            return self._error(
                'delegation_disabled',
                'Неизвестный тип фоновой задачи.',
                next_action=self._available_types_hint(),
            )
        tool_call_id = tool_call_id_from_config(runnable_config)
        if not tool_call_id:
            return self._error(
                'delegation_disabled',
                'Инструмент доступен только внутри активного запуска.',
                next_action='Повтори вызов из активного хода.',
            )
        try:
            handle = await self._port.start(
                agent=spec.agent_type,
                instruction=description,
                tool_call_id=tool_call_id,
            )
        except SubagentTaskError as exc:  # observability noqa L2: ожидаемый отказ возвращается модели
            return self._error(exc.code, exc.message, next_action=exc.next_action)
        return self._ok(self._handle_payload(handle))

    async def _check_tool(self, task_id: str, offset: int = 0) -> dict[str, Any]:
        """Вернуть статус и фрагмент результата задачи."""
        try:
            snapshot = await self._port.check(task_id=task_id, offset=offset)
        except SubagentTaskError as exc:  # observability noqa L2: ожидаемый отказ возвращается модели
            return self._error(exc.code, exc.message, next_action=exc.next_action)
        return self._ok(self._snapshot_payload(snapshot))

    async def _update_tool(
        self,
        task_id: str,
        message: str,
        runnable_config: RunnableConfig,
    ) -> dict[str, Any]:
        """Добавить поколение инструкции задаче."""
        tool_call_id = tool_call_id_from_config(runnable_config)
        if not tool_call_id:
            return self._error(
                'delegation_disabled',
                'Инструмент доступен только внутри активного запуска.',
                next_action='Повтори вызов из активного хода.',
            )
        try:
            handle = await self._port.update(
                task_id=task_id,
                instruction=message,
                tool_call_id=tool_call_id,
            )
        except SubagentTaskError as exc:  # observability noqa L2: ожидаемый отказ возвращается модели
            return self._error(exc.code, exc.message, next_action=exc.next_action)
        payload = self._handle_payload(handle)
        payload['started'] = not handle.queued
        return self._ok(payload)

    async def _cancel_tool(self, task_id: str) -> dict[str, Any]:
        """Запросить отмену задачи."""
        try:
            snapshot = await self._port.cancel(task_id=task_id)
        except SubagentTaskError as exc:  # observability noqa L2: ожидаемый отказ возвращается модели
            return self._error(exc.code, exc.message, next_action=exc.next_action)
        payload = self._snapshot_payload(snapshot)
        payload['cancelling'] = snapshot.status == 'cancelling'
        return self._ok(payload)

    async def _list_tool(self, status_filter: str | None = None) -> dict[str, Any]:
        """Вернуть до 20 задач разговора без текстов результатов."""
        try:
            snapshots = await self._port.list(status=status_filter)
        except SubagentTaskError as exc:  # observability noqa L2: ожидаемый отказ возвращается модели
            return self._error(exc.code, exc.message, next_action=exc.next_action)
        return self._ok({'tasks': [self._summary_payload(item) for item in snapshots[:20]]})

    def _resolve_subagent(self, name: str) -> AsyncSubAgentSpec | None:
        """Найти спеку по короткому типу или внутреннему id."""
        return self._by_type.get(name.strip())

    def _available_types_hint(self) -> str:
        """Подсказать доступные типы воркеров."""
        if not self._subagents:
            return 'Доступных типов фоновых задач нет.'
        return 'Доступные типы: ' + ', '.join(spec.agent_type for spec in self._subagents) + '.'

    @staticmethod
    def _handle_payload(handle: TaskHandle) -> dict[str, Any]:
        """Сериализовать краткий ответ порта."""
        return {
            'task_id': handle.task_id,
            'status': handle.status,
            'generation': handle.generation,
            'queued': handle.queued,
        }

    @staticmethod
    def _snapshot_payload(snapshot: TaskSnapshot) -> dict[str, Any]:
        """Сериализовать снимок задачи для модели."""
        return {
            'task_id': snapshot.task_id,
            'agent_name': snapshot.agent_name,
            'title': snapshot.title,
            'status': snapshot.status,
            'generation': snapshot.generation,
            'result_text': snapshot.result_text,
            'next_offset': snapshot.next_offset,
            'caveat': snapshot.caveat,
            'error_code': snapshot.error_code,
        }

    @staticmethod
    def _summary_payload(snapshot: TaskSnapshot) -> dict[str, Any]:
        """Сериализовать задачу для `list_async_tasks` без текста результата."""
        return {
            'task_id': snapshot.task_id,
            'agent_name': snapshot.agent_name,
            'title': snapshot.title,
            'status': snapshot.status,
            'generation': snapshot.generation,
            'caveat': snapshot.caveat,
            'error_code': snapshot.error_code,
        }

    @staticmethod
    def _ok(data: dict[str, Any]) -> dict[str, Any]:
        """Успешный envelope инструмента."""
        return {'status': 'ok', 'data': data}

    @staticmethod
    def _error(code: str, message: str, *, next_action: str) -> dict[str, Any]:
        """Структурный отказ инструмента с следующим допустимым действием."""
        return {
            'status': 'error',
            'error_code': code,
            'message': message,
            'next_action': next_action,
        }

    def _with_rules(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Добавить правила фонового делегирования в системный промпт один раз."""
        rules = self._prompt_rules.strip()
        if not rules:
            return request
        current = request.system_message
        text = current.text if current is not None else ''
        if rules in text:
            return request
        combined = f'{text}\n\n{rules}' if text.strip() else rules
        return request.override(system_message=SystemMessage(content=combined))

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        """Синхронный вариант: добавить правила и передать запрос дальше."""
        return handler(self._with_rules(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        """Асинхронный вариант: добавить правила и передать запрос дальше."""
        return await handler(self._with_rules(request))

    async def abefore_model(self, state: DurableSubAgentState, runtime: Any) -> dict[str, Any] | None:
        """Подтвердить прошлую доставку и вставить свежие исходы перед моделью."""
        del runtime
        delivered = merge_max_generation(None, state.get('subagent_deliveries'))
        if delivered:
            await self._ack_best_effort(delivered)
        outcomes = await self._pending_best_effort(limit=self._max_outcomes)
        fresh = _fresh_outcomes(outcomes, delivered)
        if not fresh:
            return None
        return {
            'messages': [self._to_message(outcome) for outcome in fresh],
            'subagent_deliveries': {outcome.task_id: outcome.generation for outcome in fresh},
        }

    async def aafter_agent(self, state: DurableSubAgentState, runtime: Any) -> dict[str, Any] | None:
        """Подтвердить доставку после завершения хода."""
        del runtime
        delivered = merge_max_generation(None, state.get('subagent_deliveries'))
        if delivered:
            await self._ack_best_effort(delivered)
        return None

    async def _pending_best_effort(self, *, limit: int) -> tuple[TaskOutcome, ...]:
        """Прочитать исходы с таймаутом; сбой не роняет ход."""
        try:
            outcomes = await asyncio.wait_for(
                self._port.pending_outcomes(limit=limit),
                timeout=self._timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001 - доставка не должна ронять ход
            _log.error(
                'не удалось прочитать готовые фоновые задачи',
                extra={'error_type': type(exc).__name__},
            )
            return ()
        return tuple(outcomes)

    async def _ack_best_effort(self, deliveries: Mapping[str, int]) -> None:
        """Подтвердить доставку; потерянный ACK безопасен и повторится."""
        if not deliveries:
            return
        try:
            await asyncio.wait_for(
                self._port.acknowledge(deliveries=dict(deliveries)),
                timeout=self._timeout_sec,
            )
        except Exception as exc:  # noqa: BLE001 - ACK повторится на следующем шаге
            _log.warning(
                'подтверждение доставки фоновых задач не записано',
                extra={'error_type': type(exc).__name__, 'count': len(deliveries)},
            )

    def _to_message(self, outcome: TaskOutcome) -> HumanMessage:
        """Собрать недоверенное уведомление с готовым исходом задачи."""
        raw_excerpt = outcome.result_excerpt or ''
        excerpt = raw_excerpt[: self._max_result_chars]
        truncated = len(raw_excerpt) > len(excerpt) or len(excerpt) >= self._max_result_chars
        lines = [f'Фоновая задача {outcome.task_id} ({outcome.agent_name}) завершена: {outcome.status}.']
        if outcome.caveat:
            lines.append(f'Оговорка: {outcome.caveat}')
        if outcome.error_code:
            lines.append(f'Код ошибки: {outcome.error_code}')
        body = f'Название: {outcome.title}\nРезультат:\n{excerpt or "Результат пуст."}'
        lines.append(isolate_untrusted_block(_RESULT_BLOCK_LABEL, body))
        if truncated:
            lines.append(
                f'Результат обрезан. Продолжение: check_async_task(task_id="{outcome.task_id}", offset={len(excerpt)}).'
            )
        else:
            lines.append(f'Полный статус и результат: check_async_task(task_id="{outcome.task_id}").')
        message = HumanMessage(
            content='\n'.join(lines),
            id=f'subagent:{outcome.task_id}:{outcome.generation}',
        )
        event = TaskEvent(
            task_id=outcome.task_id,
            generation=outcome.generation,
            agent_name=outcome.agent_name,
            title=outcome.title,
            status=outcome.status,
            caveat=outcome.caveat,
            error_code=outcome.error_code,
        )
        return add_notification_metadata(message, source=_NOTIFICATION_SOURCE, data=event.to_payload())


def _fresh_outcomes(
    outcomes: Sequence[TaskOutcome],
    delivered: Mapping[str, int],
) -> list[TaskOutcome]:
    """Оставить по одному свежему исходу на задачу с максимальным поколением."""
    latest: dict[str, TaskOutcome] = {}
    for outcome in outcomes:
        if not outcome.task_id or outcome.generation < 1:
            continue
        current = latest.get(outcome.task_id)
        if current is None or outcome.generation > current.generation:
            latest[outcome.task_id] = outcome
    return [item for item in latest.values() if delivered.get(item.task_id, 0) < item.generation]


def create_durable_subagent_middleware(
    *,
    port: SubagentTaskPort,
    subagents: Sequence[AsyncSubAgentSpec] = (),
    max_outcomes: int = _DEFAULT_MAX_OUTCOMES,
    max_result_chars: int = _DEFAULT_MAX_RESULT_CHARS,
    timeout_sec: float = _DEFAULT_TIMEOUT_SEC,
    prompt_rules: str | None = None,
) -> DurableSubAgentMiddleware:
    """Создать middleware фонового делегирования."""
    return DurableSubAgentMiddleware(
        port=port,
        subagents=subagents,
        max_outcomes=max_outcomes,
        max_result_chars=max_result_chars,
        timeout_sec=timeout_sec,
        prompt_rules=prompt_rules,
    )
