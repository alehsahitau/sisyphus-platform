"""Middleware-обёртки decision models: routing с fail-open и auto mode с fail-closed.

Обёртки не знают backend-классификаторов и сетевых клиентов: они получают
готовый `BaseDecisionModel` и узкий `DecisionModelGuard`, который проверяет
политику, kill switch, бюджет и таймаут. Родительские `ModelRouterMiddleware`
и `AutoModeMiddleware` задают формат вопросов, состояние и `TracePolicy`;
здесь добавляется только политика отказа и наблюдаемость без payload.

- Router — fail-open: сбой классификатора не меняет основную модель.
- AutoMode — fail-closed: если проверка риска недоступна, инструмент не
  исполняется и возвращает агенту структурный `ToolMessage(status='error')`.
  Это не approval и не обход HITL.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NotRequired, Protocol, cast, runtime_checkable

from langchain.agents.middleware import (
    AutoModeMiddleware as _BaseAutoModeMiddleware,
    ModelRouterMiddleware as _BaseModelRouterMiddleware,
)
from langchain.agents.middleware.types import AgentState
from langchain_core.decisions import (
    BaseDecisionModel,
    Choice,
    ClassifierRequest,
    ClassifierResponse,
    Noul,
    NoulCriteria,
)
from langchain_core.messages import ToolMessage

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.model_router import ModelChoice
    from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
    from langchain_core.decisions import Content
    from langchain_core.tools import BaseTool
    from langgraph.runtime import Runtime
    from langgraph.types import Command

__all__ = [
    'DecisionModelAutoModeMiddleware',
    'DecisionModelCallResult',
    'DecisionModelCallStatus',
    'DecisionModelGuard',
    'DecisionModelRouterMiddleware',
    'wrap_auto_mode_middleware',
    'wrap_model_router_middleware',
]

_log = get_logger(__name__)

#: Идентификатор вопроса `AutoModeMiddleware` в pinned LangChain.
_RISK_QUESTION_ID = 'is_risky'

#: Порог блокировки риска в `AutoModeMiddleware` (вероятность >= 0.5).
_RISK_THRESHOLD = 0.5

#: Инструкция маршрутизации по умолчанию для `ModelRouterMiddleware`.
DEFAULT_ROUTER_INSTRUCTIONS = 'Выбери модель, наиболее подходящую для задачи пользователя, по критериям маршрутов.'


class DecisionModelCallStatus(StrEnum):
    """Исход вызова классификатора с точки зрения политики и транспорта."""

    OK = 'ok'
    DISABLED = 'disabled'
    KILLED = 'killed'
    BUDGET_EXHAUSTED = 'budget_exhausted'
    TIMEOUT = 'timeout'
    REFUSED = 'refused'
    ERROR = 'error'


@dataclass(frozen=True, slots=True)
class DecisionModelCallResult:
    """Структурный результат одного вызова классификатора без payload.

    Attributes:
        status: Исход вызова; только `OK` несёт `response`.
        response: Типизированный ответ decision model либо `None`.
        backend: Имя backend для логов (`typesafe`/`openai`/`google`).
        run_id: Идентификатор запуска, к бюджету которого отнесён вызов.
        duration_ms: Длительность вызова или ожидания бюджета, мс.
        error_type: Тип исключения провайдера без текста и payload.
    """

    status: DecisionModelCallStatus
    response: ClassifierResponse | None = None
    backend: str = ''
    run_id: str | None = None
    duration_ms: float | None = None
    error_type: str | None = None

    @property
    def ok(self) -> bool:
        """Успешно ли классификатор вернул ответ."""
        return self.status is DecisionModelCallStatus.OK and self.response is not None


@runtime_checkable
class DecisionModelGuard(Protocol):
    """Узкий порт рантайма decision models для middleware."""

    def is_active(self) -> bool:
        """Разрешены ли вызовы классификатора текущей политикой."""
        ...

    async def classify(
        self,
        request: ClassifierRequest,
        *,
        run_id: str | None = None,
    ) -> DecisionModelCallResult:
        """Выполнить вызов с проверкой политики, бюджета и таймаута."""
        ...


class _DecisionRouterState(AgentState):
    """Состояние роутера: выбранный маршрут хранится JSON-объектом.

    Родительский `ChoiceAnswer` — Pydantic-модель, которую msgpack-checkpoint
    LangGraph десериализует с предупреждением о незарегистрированном типе.
    Здесь сохраняется тот же набор полей (`choice`, `probabilities`,
    `confidence`, `type`) обычным словарём.
    """

    model_route: NotRequired[dict[str, Any]]


class DecisionModelRouterMiddleware(_BaseModelRouterMiddleware):
    """`ModelRouterMiddleware` с проверкой политики и fail-open маршрутом.

    `model_route` хранит JSON-совместимый словарь ответа классификатора.
    Если политика выключена, сработал kill switch, исчерпан бюджет или
    классификатор недоступен, маршрут очищается и запрос идёт в основную модель.
    """

    state_schema = _DecisionRouterState  # ty: ignore[invalid-assignment] - JSON-вариант состояния без Pydantic в checkpoint

    name = 'DecisionModelRouterMiddleware'

    def __init__(
        self,
        *,
        choices: Mapping[str, ModelChoice],
        instructions: Content,
        classifier: BaseDecisionModel,
        guard: DecisionModelGuard,
    ) -> None:
        """Создать роутер с явным guard'ом рантайма."""
        super().__init__(choices=choices, instructions=instructions, classifier=classifier)
        self._guard = guard

    async def abefore_agent(
        self,
        state: Mapping[str, Any],
        runtime: Runtime[Any],
    ) -> dict[str, Any]:
        """Асинхронно выбрать маршрут либо оставить основную модель."""
        del runtime
        if not self._guard.is_active():
            return self._clear_route(state)
        run_id = _current_run_id()
        try:
            request = self._routing_request(state)
        except Exception as exc:  # noqa: BLE001 - fail-open: без HumanMessage остаётся основная модель
            self._log_fallback(
                'decision_model_router_fallback',
                DecisionModelCallResult(
                    status=DecisionModelCallStatus.ERROR,
                    run_id=run_id,
                    error_type=type(exc).__name__,
                ),
                run_id,
            )
            return self._clear_route(state)
        result = await self._guard.classify(request, run_id=run_id)
        if result.status is DecisionModelCallStatus.OK and result.response is not None:
            try:
                answer = result.response.choices.get('model_route')
                payload = answer.model_dump(mode='json') if answer is not None else None
            except Exception as exc:  # noqa: BLE001 - кривой ответ backend не должен ронять run
                invalid = DecisionModelCallResult(
                    status=DecisionModelCallStatus.ERROR,
                    backend=result.backend,
                    run_id=run_id,
                    duration_ms=result.duration_ms,
                    error_type=type(exc).__name__,
                )
                self._log_fallback('decision_model_invalid_response', invalid, run_id)
                return self._clear_route(state)
            if isinstance(payload, dict):
                return {'model_route': payload}
            self._log_fallback('decision_model_invalid_response', result, run_id)
            return self._clear_route(state)
        if result.status in {
            DecisionModelCallStatus.TIMEOUT,
            DecisionModelCallStatus.REFUSED,
            DecisionModelCallStatus.ERROR,
        }:
            self._log_fallback('decision_model_router_fallback', result, run_id)
        return self._clear_route(state)

    def before_agent(
        self,
        state: Mapping[str, Any],
        runtime: Runtime[Any],
    ) -> dict[str, Any]:
        """Синхронный путь не классифицирует: worker исполняет граф асинхронно."""
        del runtime
        _log.debug(
            'router: синхронный путь без классификации',
            extra={'code': 'decision_model_sync_baseline'},
        )
        return self._clear_route(state)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        """Применить выбранный маршрут, иначе вызвать основную модель."""
        model = self._selected_model(request)
        if model is None:
            return handler(request)
        return handler(request.override(model=model))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        """Асинхронно применить выбранный маршрут либо основную модель."""
        model = self._selected_model(request)
        if model is None:
            return await handler(request)
        return await handler(request.override(model=model))

    def _selected_model(self, request: ModelRequest[Any]) -> Any | None:
        """Вернуть модель выбранного маршрута либо `None` для основной."""
        state = request.state if isinstance(request.state, Mapping) else {}
        answer = state.get('model_route')
        choice = answer.get('choice') if isinstance(answer, Mapping) else getattr(answer, 'choice', None)
        if not isinstance(choice, str):
            return None
        model = self.models.get(choice)
        if model is None:
            _log.warning(
                'router: выбран неизвестный маршрут',
                extra={
                    'code': 'decision_model_unknown_route',
                    'backend': '',
                    'run_id': _current_run_id(),
                    'duration_ms': None,
                    'error_type': 'UnknownRoute',
                },
            )
        return model

    def _routing_request(self, state: Mapping[str, Any]) -> ClassifierRequest:
        """Собрать запрос маршрутизации из последнего сообщения пользователя."""
        human = self._latest_human_message(cast('Any', state))
        questions = {
            'model_route': Choice(
                instructions=self.config.instructions,
                criteria={route: choice.criteria for route, choice in self.config.choices.items()},
            )
        }
        return {'state': human, 'questions': questions}

    @staticmethod
    def _clear_route(state: Mapping[str, Any]) -> dict[str, Any]:
        """Сбросить прежний маршрут, чтобы kill switch не оставил старую модель."""
        if state.get('model_route') is not None:
            return {'model_route': None}
        return {}

    @staticmethod
    def _log_fallback(code: str, result: DecisionModelCallResult, run_id: str | None) -> None:
        """Записать fail-open отказ без текста сообщений и ответа классификатора."""
        _log.warning(
            'router: маршрутизация не выполнена, остаётся основная модель',
            extra={
                'code': code,
                'backend': result.backend,
                'run_id': run_id,
                'duration_ms': result.duration_ms,
                'error_type': result.error_type or result.status.value,
            },
        )


class DecisionModelAutoModeMiddleware(_BaseAutoModeMiddleware):
    """`AutoModeMiddleware` с allowlist, kill switch и fail-closed отказом.

    Инструменты вне allowlist не классифицируются. При выключенной политике или
    kill switch вызов идёт в baseline-обработчик. Если классификатор недоступен,
    вернулся с таймаутом, отказом или ошибкой, инструмент не исполняется:
    агент получает `ToolMessage(status='error')` с `error_code=decision_model_unavailable`.
    """

    name = 'DecisionModelAutoModeMiddleware'

    def __init__(
        self,
        *,
        tools: Sequence[str | BaseTool],
        classifier: BaseDecisionModel,
        guard: DecisionModelGuard,
        instructions: str | None = None,
        criteria: NoulCriteria | None = None,
    ) -> None:
        """Создать auto mode поверх готового классификатора и guard'а."""
        kwargs: dict[str, Any] = {'tools': tools, 'classifier': classifier}
        if instructions is not None:
            kwargs['instructions'] = instructions
        if criteria is not None:
            kwargs['criteria'] = criteria
        super().__init__(**kwargs)
        self._guard = guard

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Проверить риск вызова; недоступность проверки — отказ без исполнения."""
        tool_name = str(request.tool_call.get('name') or '')
        if tool_name not in self._tool_names:
            return await handler(request)
        if not self._guard.is_active():
            _log.debug(
                'auto mode: политика неактивна, вызов без классификации',
                extra={'code': 'decision_model_auto_mode_baseline', 'tool': tool_name},
            )
            return await handler(request)
        run_id = _current_run_id()
        result = await self._guard.classify(self._risk_request(request), run_id=run_id)
        return await self._apply_classification(request, result, run_id, handler)

    async def _apply_classification(
        self,
        request: ToolCallRequest,
        result: DecisionModelCallResult,
        run_id: str | None,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """Применить исход классификации: baseline, fail-closed отказ или блок."""
        if result.status in {DecisionModelCallStatus.DISABLED, DecisionModelCallStatus.KILLED}:
            return await handler(request)
        if not result.ok or result.response is None:
            return self._unavailable(request, result, run_id)
        try:
            answer = result.response.nouls.get(_RISK_QUESTION_ID)
            probability = answer.noul if answer is not None else None
        except Exception as exc:  # noqa: BLE001 - кривой ответ backend закрывает вызов
            invalid = DecisionModelCallResult(
                status=DecisionModelCallStatus.ERROR,
                backend=result.backend,
                run_id=run_id,
                duration_ms=result.duration_ms,
                error_type=type(exc).__name__,
            )
            return self._unavailable(request, invalid, run_id)
        if answer is None or not isinstance(probability, int | float):
            invalid = DecisionModelCallResult(
                status=DecisionModelCallStatus.ERROR,
                backend=result.backend,
                run_id=run_id,
                duration_ms=result.duration_ms,
                error_type='MissingRiskAnswer',
            )
            return self._unavailable(request, invalid, run_id)
        if probability >= _RISK_THRESHOLD:
            return self._blocked_tool_message(request, float(probability))
        return await handler(request)

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        """Синхронный путь: активная политика без async-проверки — fail-closed."""
        tool_name = str(request.tool_call.get('name') or '')
        if tool_name not in self._tool_names or not self._guard.is_active():
            return handler(request)
        _log.warning(
            'auto mode: синхронная проверка риска недоступна',
            extra={
                'code': 'decision_model_auto_mode_unavailable',
                'backend': '',
                'run_id': _current_run_id(),
                'duration_ms': None,
                'error_type': 'SyncPathUnsupported',
            },
        )
        return self._unavailable_message(
            request,
            DecisionModelCallResult(status=DecisionModelCallStatus.ERROR, error_type='SyncPathUnsupported'),
        )

    def _risk_request(self, request: ToolCallRequest) -> ClassifierRequest:
        """Собрать вопрос о риске в формате родительского `AutoModeMiddleware`."""
        questions = {
            _RISK_QUESTION_ID: Noul(
                instructions=self.config.instructions,
                criteria=self.config.criteria,
            )
        }
        return {'state': self._classification_state(request), 'questions': questions}

    def _unavailable(
        self,
        request: ToolCallRequest,
        result: DecisionModelCallResult,
        run_id: str | None,
    ) -> ToolMessage:
        """Вернуть fail-closed отказ и записать WARNING без аргументов вызова."""
        _log.warning(
            'auto mode: проверка риска недоступна, вызов отклонён',
            extra={
                'code': 'decision_model_auto_mode_unavailable',
                'backend': result.backend,
                'run_id': run_id,
                'duration_ms': result.duration_ms,
                'error_type': result.error_type or result.status.value,
            },
        )
        return self._unavailable_message(request, result)

    @staticmethod
    def _unavailable_message(request: ToolCallRequest, result: DecisionModelCallResult) -> ToolMessage:
        """Структурный отказ агенту: инструмент не выполнялся, approval не выдан."""
        tool_call = request.tool_call
        tool_name = str(tool_call.get('name') or 'unknown_tool')
        payload = {
            'status': 'error',
            'error_code': 'decision_model_unavailable',
            'message': f'Инструмент {tool_name!r} не выполнен: проверка риска недоступна ({result.status.value}).',
        }
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False),
            tool_call_id=str(tool_call.get('id') or ''),
            name=tool_name,
            status='error',
        )


def wrap_model_router_middleware(
    *,
    choices: Mapping[str, ModelChoice],
    instructions: Content = DEFAULT_ROUTER_INSTRUCTIONS,
    classifier: BaseDecisionModel,
    guard: DecisionModelGuard,
) -> DecisionModelRouterMiddleware:
    """Собрать обёртку `ModelRouterMiddleware` с явными зависимостями."""
    return DecisionModelRouterMiddleware(
        choices=choices,
        instructions=instructions,
        classifier=classifier,
        guard=guard,
    )


def wrap_auto_mode_middleware(
    *,
    tools: Sequence[str | BaseTool],
    classifier: BaseDecisionModel,
    guard: DecisionModelGuard,
    instructions: str | None = None,
    criteria: NoulCriteria | None = None,
) -> DecisionModelAutoModeMiddleware:
    """Собрать обёртку `AutoModeMiddleware` с явным allowlist инструментов."""
    return DecisionModelAutoModeMiddleware(
        tools=tools,
        classifier=classifier,
        guard=guard,
        instructions=instructions,
        criteria=criteria,
    )


def _current_run_id() -> str | None:
    """Вернуть `run_id` текущего запуска из configurable графа."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути middleware-хука

        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) запуска нет
        return None
    configurable = config.get('configurable') if isinstance(config, Mapping) else None
    data = configurable if isinstance(configurable, Mapping) else {}
    value = str(data.get('run_id') or '').strip()
    return value or None
