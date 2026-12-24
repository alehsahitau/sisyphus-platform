"""Тесты middleware decision models: router fail-open и auto mode fail-closed."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, cast

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AutoModeMiddleware, ModelChoice, ModelRouterMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.decisions import BaseDecisionModel, ChoiceAnswer, ClassifierResponse
from langchain_core.exceptions import ModelRefusalError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from src.agent_core.agents.middlewares.decision_models import (
    DecisionModelAutoModeMiddleware,
    DecisionModelCallStatus,
    DecisionModelRouterMiddleware,
    wrap_auto_mode_middleware,
    wrap_model_router_middleware,
)
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models import DecisionModelRuntime, DecisionModelRuntimePolicy

_MIDDLEWARE_LOGGER = 'sisyphus.agent_core.agents.middlewares.decision_models'
_SENTINEL = 'SENTINEL-SECRET-42'
_NO_RUNTIME = cast('Any', None)


class _RouterClassifier(BaseDecisionModel):
    """Фейковая классификация маршрута с управляемым исходом."""

    model: str = 'fake-router'
    choice: str = 'fast'
    behavior: str = 'ok'
    delay: float = 0.0
    calls: int = 0

    @property
    def _provider(self) -> str:
        return 'fake'

    def _classify(self, state: Any, questions: Any) -> ClassifierResponse:
        raise RuntimeError('sync path is not used')

    async def _aclassify(self, state: Any, questions: Any) -> ClassifierResponse:
        self.calls += 1
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.behavior == 'error':
            raise RuntimeError(f'router failed on {state}')
        if self.behavior == 'refusal':
            raise ModelRefusalError('refused')
        return ClassifierResponse.model_validate(
            {
                'model': 'fake-router',
                'answers': {
                    'model_route': {
                        'type': 'choice',
                        'choice': self.choice,
                        'probabilities': {'fast': 0.9, 'main': 0.1},
                        'confidence': 0.9,
                    }
                },
            }
        )


class _RiskClassifier(BaseDecisionModel):
    """Фейковая оценка риска инструмента с управляемым исходом."""

    model: str = 'fake-risk'
    probability: float = 0.1
    behavior: str = 'ok'
    answer_present: bool = True
    delay: float = 0.0
    calls: int = 0

    @property
    def _provider(self) -> str:
        return 'fake'

    def _classify(self, state: Any, questions: Any) -> ClassifierResponse:
        raise RuntimeError('sync path is not used')

    async def _aclassify(self, state: Any, questions: Any) -> ClassifierResponse:
        self.calls += 1
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.behavior == 'error':
            raise RuntimeError(f'risk failed on {state}')
        if self.behavior == 'refusal':
            raise ModelRefusalError('refused')
        answers: dict[str, Any] = {}
        if self.answer_present:
            answers['is_risky'] = {'type': 'noul', 'noul': self.probability}
        return ClassifierResponse.model_validate({'model': 'fake-risk', 'answers': answers})


@dataclass
class _RuntimeStub:
    config: dict[str, Any]


class _ToolRequest:
    """Минимальная форма `ToolCallRequest` для unit-проверки auto mode."""

    def __init__(
        self, *, name: str = 'read_memory', args: dict[str, Any] | None = None, call_id: str = 'call-1'
    ) -> None:
        self.tool_call = {'name': name, 'args': args or {}, 'id': call_id}
        self.state = {'messages': [HumanMessage(content=_SENTINEL)]}
        self.tool = None
        self.runtime = _RuntimeStub(config={'metadata': {}})


def _enabled_config(**overrides: Any) -> DecisionModelsConfig:
    base: dict[str, Any] = {
        'enabled': True,
        'backend': 'typesafe',
        'base_url': 'http://127.0.0.1:8080',
        'timeout_ms': 3000,
        'max_calls_per_run': 20,
    }
    base.update(overrides)
    return DecisionModelsConfig(**base)


def _router(
    classifier: _RouterClassifier,
    *,
    config: DecisionModelsConfig | None = None,
    main_model: Any | None = None,
    fast_model: Any | None = None,
) -> tuple[DecisionModelRouterMiddleware, DecisionModelRuntimePolicy, Any, Any]:
    policy = DecisionModelRuntimePolicy(config or _enabled_config())
    runtime = DecisionModelRuntime(classifier=classifier, policy=policy)
    main = main_model or GenericFakeChatModel(messages=iter([AIMessage(content='main-reply')]))
    fast = fast_model or GenericFakeChatModel(messages=iter([AIMessage(content='fast-reply')]))
    middleware = wrap_model_router_middleware(
        choices={
            'fast': ModelChoice(model=fast, criteria='простые задачи'),
            'main': ModelChoice(model=main, criteria='сложные задачи'),
        },
        classifier=classifier,
        guard=runtime,
    )
    return middleware, policy, main, fast


def _auto_mode(
    classifier: _RiskClassifier,
    *,
    tools: tuple[str, ...] = ('read_memory',),
    config: DecisionModelsConfig | None = None,
) -> tuple[DecisionModelAutoModeMiddleware, DecisionModelRuntimePolicy]:
    policy = DecisionModelRuntimePolicy(config or _enabled_config())
    runtime = DecisionModelRuntime(classifier=classifier, policy=policy)
    middleware = wrap_auto_mode_middleware(tools=tools, classifier=classifier, guard=runtime)
    return middleware, policy


async def _ok_tool_handler(request: Any) -> ToolMessage:
    return ToolMessage(content='выполнено', tool_call_id=request.tool_call['id'], name=request.tool_call['name'])


def test_wrappers_keep_trace_policy_and_store_json_route_state() -> None:
    """Роутер хранит JSON-словарь маршрута, не Pydantic-объект в checkpoint."""
    assert 'model_route' in DecisionModelRouterMiddleware.state_schema.__annotations__
    assert DecisionModelRouterMiddleware.trace_policy is ModelRouterMiddleware.trace_policy
    assert DecisionModelAutoModeMiddleware.trace_policy is AutoModeMiddleware.trace_policy


async def test_router_success_sets_route_and_routes_model_call() -> None:
    """Успешная классификация сохраняет `model_route` и подменяет модель."""
    classifier = _RouterClassifier(choice='fast')
    router, _, main, fast = _router(classifier)
    state = {'messages': [HumanMessage(content='простой запрос')]}

    update = await router.abefore_agent(state, _NO_RUNTIME)

    assert update['model_route']['choice'] == 'fast'
    assert classifier.calls == 1
    request = ModelRequest(model=main, messages=[], state=cast('Any', {**state, **update}))
    seen: list[Any] = []

    def _handler(model_request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(model_request.model)
        return ModelResponse(result=[AIMessage(content='ok')])

    router.wrap_model_call(request, _handler)

    assert seen == [fast]


async def test_router_fail_open_on_error_clears_stale_route(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка классификатора не роняет run: маршрут очищен, основная модель."""
    caplog.set_level(logging.WARNING, logger=_MIDDLEWARE_LOGGER)
    classifier = _RouterClassifier(behavior='error')
    router, _, main, _ = _router(classifier)
    stale = ChoiceAnswer(type='choice', choice='fast', probabilities={'fast': 1.0}, confidence=1.0)
    state = {'messages': [HumanMessage(content=_SENTINEL)], 'model_route': stale}

    update = await router.abefore_agent(state, _NO_RUNTIME)

    assert update == {'model_route': None}
    assert classifier.calls == 1
    assert _SENTINEL not in caplog.text
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_router_fallback']
    assert len(records) == 1
    assert records[0].__dict__['backend'] == 'typesafe'
    assert records[0].__dict__['error_type'] == 'RuntimeError'
    assert records[0].__dict__['duration_ms'] is not None

    request = ModelRequest(
        model=main, messages=[], state=cast('Any', {'messages': state['messages'], 'model_route': None})
    )
    seen: list[Any] = []

    def _handler(model_request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(model_request.model)
        return ModelResponse(result=[AIMessage(content='ok')])

    router.wrap_model_call(request, _handler)
    assert seen == [main]


@pytest.mark.parametrize('behavior', ['refusal', 'timeout'])
async def test_router_fail_open_on_refusal_and_timeout(
    behavior: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отказ и таймаут также оставляют основную модель."""
    caplog.set_level(logging.WARNING, logger=_MIDDLEWARE_LOGGER)
    classifier = _RouterClassifier(behavior=behavior, delay=0.2 if behavior == 'timeout' else 0.0)
    config = _enabled_config(timeout_ms=10) if behavior == 'timeout' else _enabled_config()
    router, _, _, _ = _router(classifier, config=config)

    update = await router.abefore_agent({'messages': [HumanMessage(content='запрос')]}, _NO_RUNTIME)

    assert update == {}
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_router_fallback']
    assert len(records) == 1
    assert records[0].__dict__['error_type'] in {'ModelRefusalError', 'TimeoutError'}


@pytest.mark.parametrize('mode', ['killed', 'disabled'])
async def test_router_inactive_policy_skips_classification(mode: str) -> None:
    """Kill switch и выключенная политика не вызывают классификатор."""
    classifier = _RouterClassifier()
    config = DecisionModelsConfig() if mode == 'disabled' else _enabled_config()
    router, policy, _, _ = _router(classifier, config=config)
    if mode == 'killed':
        policy.kill('stop')
    stale = ChoiceAnswer(type='choice', choice='fast', probabilities={'fast': 1.0}, confidence=1.0)

    update = await router.abefore_agent(
        {'messages': [HumanMessage(content='запрос')], 'model_route': stale},
        _NO_RUNTIME,
    )

    assert classifier.calls == 0
    assert update == {'model_route': None}


async def test_router_state_schema_works_in_agent_graph() -> None:
    """Middleware в реальном графе `create_agent` сохраняет route и не ломает схему."""
    classifier = _RouterClassifier(choice='fast')
    router, _, main, _ = _router(
        classifier,
        main_model=GenericFakeChatModel(messages=iter([AIMessage(content='main-reply')])),
        fast_model=GenericFakeChatModel(messages=iter([AIMessage(content='fast-reply')])),
    )
    agent = create_agent(main, tools=[], middleware=[router])

    result = await agent.ainvoke({'messages': [{'role': 'user', 'content': 'простой запрос'}]})

    assert result['model_route']['choice'] == 'fast'
    assert result['messages'][-1].content == 'fast-reply'
    assert classifier.calls == 1


async def test_auto_mode_low_risk_executes_tool() -> None:
    """Низкая вероятность риска пропускает вызов в handler."""
    classifier = _RiskClassifier(probability=0.1)
    middleware, _ = _auto_mode(classifier)
    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return await _ok_tool_handler(request)

    result = await middleware.awrap_tool_call(cast('Any', _ToolRequest()), _handler)

    assert classifier.calls == 1
    assert calls
    assert isinstance(result, ToolMessage)
    assert result.content == 'выполнено'


async def test_auto_mode_high_risk_blocks_without_execution() -> None:
    """Высокая вероятность риска возвращает error ToolMessage, не исполняя инструмент."""
    classifier = _RiskClassifier(probability=0.9)
    middleware, _ = _auto_mode(classifier)
    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return await _ok_tool_handler(request)

    result = await middleware.awrap_tool_call(
        cast('Any', _ToolRequest(name='read_memory', call_id='call-7')),
        _handler,
    )

    assert classifier.calls == 1
    assert calls == []
    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert result.name == 'read_memory'
    assert result.tool_call_id == 'call-7'
    assert 'read_memory' in str(result.content)


async def test_auto_mode_unlisted_tool_bypasses_classification() -> None:
    """Инструмент вне allowlist не классифицируется и исполняется как обычно."""
    classifier = _RiskClassifier(probability=0.99)
    middleware, _ = _auto_mode(classifier, tools=('read_memory',))
    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return await _ok_tool_handler(request)

    result = await middleware.awrap_tool_call(cast('Any', _ToolRequest(name='other_tool')), _handler)

    assert classifier.calls == 0
    assert calls
    assert isinstance(result, ToolMessage)
    assert result.content == 'выполнено'


@pytest.mark.parametrize('behavior', ['error', 'refusal', 'timeout'])
async def test_auto_mode_fail_closed_on_classifier_failure(
    behavior: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой, отказ или таймаут проверки — отказ без исполнения и WARNING."""
    caplog.set_level(logging.WARNING, logger=_MIDDLEWARE_LOGGER)
    classifier = _RiskClassifier(behavior=behavior, delay=0.2 if behavior == 'timeout' else 0.0)
    config = _enabled_config(timeout_ms=10) if behavior == 'timeout' else _enabled_config()
    middleware, _ = _auto_mode(classifier, config=config)
    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return await _ok_tool_handler(request)

    result = await middleware.awrap_tool_call(
        cast('Any', _ToolRequest(name='read_memory', args={'content': _SENTINEL}, call_id='call-9')),
        _handler,
    )

    assert calls == []
    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert result.name == 'read_memory'
    assert result.tool_call_id == 'call-9'
    payload = json.loads(str(result.content))
    assert payload['status'] == 'error'
    assert payload['error_code'] == 'decision_model_unavailable'
    assert _SENTINEL not in str(result.content)
    assert _SENTINEL not in caplog.text
    records = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_model_auto_mode_unavailable'
    ]
    assert len(records) == 1
    extra = records[0].__dict__
    assert {'code', 'backend', 'run_id', 'duration_ms', 'error_type'} <= set(extra)
    assert extra['backend'] == 'typesafe'
    assert extra['duration_ms'] is not None
    assert extra['error_type'] in {'RuntimeError', 'ModelRefusalError', 'TimeoutError'}
    assert 'tool' not in extra


async def test_auto_mode_missing_risk_answer_fails_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Невалидный ответ без `is_risky` не исполняет инструмент."""
    caplog.set_level(logging.WARNING, logger=_MIDDLEWARE_LOGGER)
    classifier = _RiskClassifier(answer_present=False)
    middleware, _ = _auto_mode(classifier)
    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return await _ok_tool_handler(request)

    result = await middleware.awrap_tool_call(cast('Any', _ToolRequest()), _handler)

    assert calls == []
    assert isinstance(result, ToolMessage)
    assert json.loads(str(result.content))['error_code'] == 'decision_model_unavailable'
    assert any(record.__dict__.get('code') == 'decision_model_auto_mode_unavailable' for record in caplog.records)


@pytest.mark.parametrize('mode', ['killed', 'disabled'])
async def test_auto_mode_inactive_policy_runs_baseline(mode: str) -> None:
    """Kill switch и выключенная политика пропускают вызов в baseline."""
    classifier = _RiskClassifier(probability=0.99)
    config = DecisionModelsConfig() if mode == 'disabled' else _enabled_config()
    middleware, policy = _auto_mode(classifier, config=config)
    if mode == 'killed':
        policy.kill('stop')
    calls: list[Any] = []

    async def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return await _ok_tool_handler(request)

    result = await middleware.awrap_tool_call(cast('Any', _ToolRequest()), _handler)

    assert classifier.calls == 0
    assert calls
    assert isinstance(result, ToolMessage)
    assert result.content == 'выполнено'


def test_auto_mode_sync_path_fails_closed_when_active() -> None:
    """Синхронный путь при активной политике не исполняет инструмент без проверки."""
    classifier = _RiskClassifier(probability=0.1)
    middleware, _ = _auto_mode(classifier)
    calls: list[Any] = []

    def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return ToolMessage(content='выполнено', tool_call_id=request.tool_call['id'])

    result = middleware.wrap_tool_call(cast('Any', _ToolRequest()), _handler)

    assert calls == []
    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert json.loads(str(result.content))['error_code'] == 'decision_model_unavailable'


def test_auto_mode_sync_path_baseline_when_inactive() -> None:
    """Синхронный путь при kill switch пропускает вызов в handler."""
    classifier = _RiskClassifier(probability=0.99)
    middleware, policy = _auto_mode(classifier)
    policy.kill('stop')
    calls: list[Any] = []

    def _handler(request: Any) -> ToolMessage:
        calls.append(request)
        return ToolMessage(content='выполнено', tool_call_id=request.tool_call['id'])

    result = middleware.wrap_tool_call(cast('Any', _ToolRequest()), _handler)

    assert calls
    assert isinstance(result, ToolMessage)
    assert result.content == 'выполнено'


async def test_router_budget_exhausted_falls_back_to_main_model() -> None:
    """Исчерпанный бюджет не вызывает классификатор повторно и не роняет роутер."""
    classifier = _RouterClassifier(choice='fast')
    router, _, main, _ = _router(classifier, config=_enabled_config(max_calls_per_run=1))
    state = {'messages': [HumanMessage(content='запрос')]}

    first = await router.abefore_agent(state, _NO_RUNTIME)
    second = await router.abefore_agent(state, _NO_RUNTIME)

    assert first['model_route']['choice'] == 'fast'
    assert second == {}
    assert classifier.calls == 1
    request = ModelRequest(model=main, messages=[], state=cast('Any', {'messages': state['messages']}))
    seen: list[Any] = []

    def _handler(model_request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(model_request.model)
        return ModelResponse(result=[AIMessage(content='ok')])

    router.wrap_model_call(request, _handler)
    assert seen == [main]


async def test_kill_switch_after_route_clears_stale_state_in_next_run() -> None:
    """Поздний kill не применяет ранее сохранённый `model_route`."""
    classifier = _RouterClassifier(choice='fast')
    router, policy, _main, _ = _router(classifier)
    state = {'messages': [HumanMessage(content='запрос')]}
    first = await router.abefore_agent(state, _NO_RUNTIME)
    policy.kill('after-route')

    second = await router.abefore_agent({**state, **first}, _NO_RUNTIME)

    assert first['model_route']['choice'] == 'fast'
    assert second == {'model_route': None}
    assert classifier.calls == 1


async def test_result_status_types_are_public() -> None:
    """Публичный enum статусов доступен для интеграции и тестов."""
    assert DecisionModelCallStatus.OK.value == 'ok'
    assert issubclass(DecisionModelAutoModeMiddleware, AutoModeMiddleware)
    assert issubclass(DecisionModelRouterMiddleware, ModelRouterMiddleware)


def test_router_state_survives_checkpoint_serializer_without_unregistered_types(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`model_route` в состоянии — обычный JSON-словарь без предупреждений checkpoint'а."""
    caplog.set_level(logging.WARNING, logger='langgraph.checkpoint.serde.jsonplus')
    payload = {
        'type': 'choice',
        'choice': 'fast',
        'probabilities': {'fast': 0.9, 'main': 0.1},
        'confidence': 0.9,
    }
    serializer = JsonPlusSerializer()

    encoding, blob = serializer.dumps_typed({'model_route': payload})

    assert serializer.loads_typed((encoding, blob)) == {'model_route': payload}
    assert not [record for record in caplog.records if 'unregistered type' in record.getMessage()]


async def test_router_without_human_message_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    """Отсутствие HumanMessage не роняет run: маршрут очищен, основная модель."""
    caplog.set_level(logging.WARNING, logger=_MIDDLEWARE_LOGGER)
    classifier = _RouterClassifier()
    router, _, _, _ = _router(classifier)

    update = await router.abefore_agent({'messages': []}, _NO_RUNTIME)

    assert update == {}
    assert classifier.calls == 0
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_router_fallback']
    assert len(records) == 1
    assert records[0].__dict__['error_type'] == 'ValueError'
