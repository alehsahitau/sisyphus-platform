"""CognitiveGearshift middleware: передачи, hysteresis, breaker и граф."""

from __future__ import annotations

import json
import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool as tool_decorator
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallResult, DecisionModelCallStatus
from src.agent_core.agents.middlewares.gearshift import (
    GEARSHIFT_EFFORT_STATE_KEY,
    GEARSHIFT_GEAR_KEY,
    GEARSHIFT_REQUESTED_MODEL_KEY,
    GEARSHIFT_REQUESTED_REASONING_KEY,
    GEARSHIFT_STATE_KEY,
    GearshiftMiddleware,
    GearshiftPolicy,
)
from src.agent_core.harness.reasoning import ReasoningEffortMiddleware

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest

_RUN_ID = 'run-1'
_SECRET = 'СЕКРЕТНЫЙ-ТЕКСТ-ЗАПРОСА'  # noqa: S105 - тестовый маркер
_RUNTIME = cast('Any', None)


class _Guard:
    """Двойник guard с последовательностью результатов и записью вызовов."""

    def __init__(
        self,
        *,
        results: list[DecisionModelCallResult] | None = None,
        active: bool = True,
        error: Exception | None = None,
    ) -> None:
        self._results: list[DecisionModelCallResult] = list(results or [])
        self._active = active
        self._error = error
        self.calls: list[tuple[ClassifierRequest, str | None]] = []

    def is_active(self) -> bool:
        """Вернуть активность политики."""
        return self._active

    async def classify(
        self,
        request: ClassifierRequest,
        *,
        run_id: str | None = None,
    ) -> DecisionModelCallResult:
        """Записать вызов и вернуть следующий результат."""
        self.calls.append((request, run_id))
        if self._error is not None:
            raise self._error
        if not self._results:
            return _ok(1.8)
        if len(self._results) == 1:
            return self._results[0]
        return self._results.pop(0)


def _ok(score: Any = 1.8, backend: str = 'typesafe') -> DecisionModelCallResult:
    response = cast('Any', SimpleNamespace(scores={'complexity': SimpleNamespace(score=score)}))
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=response,
        backend=backend,
        duration_ms=5.0,
    )


def _configurable(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        'run_id': _RUN_ID,
        GEARSHIFT_REQUESTED_MODEL_KEY: 'auto',
        GEARSHIFT_REQUESTED_REASONING_KEY: 'auto',
        GEARSHIFT_GEAR_KEY: 'low',
    }
    values.update(overrides)
    monkeypatch.setattr('langgraph.config.get_config', lambda: {'configurable': values})
    return values


def _state(*, messages: list[Any] | None = None) -> dict[str, Any]:
    return {'messages': list(messages or [HumanMessage(content=_SECRET)])}


def _policy(**overrides: Any) -> GearshiftPolicy:
    base: dict[str, Any] = {
        'classify_every_calls': 1,
        'min_dwell_calls': 0,
        'max_shifts': 3,
        'breaker_repeats': 2,
    }
    base.update(overrides)
    return GearshiftPolicy(**base)


async def test_inactive_without_auto_or_initial_gear_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без auto-запроса или начальной передачи middleware не меняет state/model."""
    # Arrange
    _configurable(
        monkeypatch,
        **{GEARSHIFT_REQUESTED_MODEL_KEY: 'glm-5', GEARSHIFT_REQUESTED_REASONING_KEY: 'low'},
    )
    guard = _Guard(results=[_ok(1.9)])
    middleware = GearshiftMiddleware(guard=guard, policy=_policy(), models_by_gear={'high': cast('Any', object())})
    state = _state()

    # Act
    update = await middleware.abefore_model(state, _RUNTIME)
    sync_update = middleware.before_model(state, _RUNTIME)

    # Assert
    assert update == {}
    assert sync_update == {}
    assert guard.calls == []

    _configurable(monkeypatch, **{GEARSHIFT_GEAR_KEY: ''})
    assert await middleware.abefore_model(state, _RUNTIME) == {}
    assert guard.calls == []


async def test_inactive_clears_stale_gearshift_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Новый не-auto запуск снимает прежнюю передачу и effort из checkpoint."""
    # Arrange
    _configurable(
        monkeypatch,
        **{GEARSHIFT_REQUESTED_MODEL_KEY: 'explicit', GEARSHIFT_REQUESTED_REASONING_KEY: 'low'},
    )
    middleware = GearshiftMiddleware(guard=_Guard(), policy=_policy())
    state = {
        'messages': [HumanMessage(content=_SECRET)],
        GEARSHIFT_STATE_KEY: {'gear': 'high', 'run_id': 'old'},
        GEARSHIFT_EFFORT_STATE_KEY: 'high',
    }

    # Act
    update = await middleware.abefore_model(state, _RUNTIME)

    # Assert
    assert update[GEARSHIFT_EFFORT_STATE_KEY] == ''
    assert update[GEARSHIFT_STATE_KEY]['disabled'] is True


async def test_first_call_starts_from_initial_gear_without_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Первый вызов использует initial gear приёма и не тратит классификатор."""
    # Arrange
    _configurable(monkeypatch, **{GEARSHIFT_GEAR_KEY: 'standard'})
    guard = _Guard(results=[_ok(1.9)])
    policy = GearshiftPolicy(
        classify_every_calls=1,
        min_dwell_calls=2,
        max_shifts=2,
        effort_low='low',
        effort_standard='',
        effort_high='high',
    )
    middleware = GearshiftMiddleware(guard=guard, policy=policy, models_by_gear={})

    # Act
    update = await middleware.abefore_model(_state(), _RUNTIME)

    # Assert
    assert guard.calls == []
    gear_state = update[GEARSHIFT_STATE_KEY]
    assert gear_state['gear'] == 'standard'
    assert gear_state['shifts_used'] == 0
    assert gear_state['calls_since_shift'] == 1
    assert gear_state['calls_since_classify'] == 1
    assert gear_state['classified'] is True
    assert gear_state['disabled'] is False
    assert update[GEARSHIFT_EFFORT_STATE_KEY] == 'auto'


async def test_explicit_reasoning_keeps_effort_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """При явном reasoning middleware не выставляет gearshift_effort."""
    # Arrange
    _configurable(
        monkeypatch,
        **{GEARSHIFT_REQUESTED_MODEL_KEY: 'auto', GEARSHIFT_REQUESTED_REASONING_KEY: 'medium'},
    )
    middleware = GearshiftMiddleware(guard=_Guard(), policy=_policy())

    # Act
    update = await middleware.abefore_model(_state(), _RUNTIME)

    # Assert
    assert update[GEARSHIFT_EFFORT_STATE_KEY] == ''


async def test_planned_shift_respects_dwell_and_max_shifts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Плановый сдвиг идёт на ступень, соблюдает dwell и лимит run."""
    # Arrange
    _configurable(monkeypatch)
    guard = _Guard(results=[_ok(1.8), _ok(1.8), _ok(1.8)])
    middleware = GearshiftMiddleware(
        guard=guard,
        policy=_policy(classify_every_calls=1, min_dwell_calls=2, max_shifts=2),
        models_by_gear={},
    )
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    after_shift = state[GEARSHIFT_STATE_KEY]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    after_dwell = state[GEARSHIFT_STATE_KEY]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    after_second = state[GEARSHIFT_STATE_KEY]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    after_limit = state[GEARSHIFT_STATE_KEY]

    # Assert
    assert after_shift['gear'] == 'standard'
    assert after_shift['shifts_used'] == 1
    assert after_dwell['gear'] == 'standard'
    assert after_dwell['shifts_used'] == 1
    assert after_second['gear'] == 'high'
    assert after_second['shifts_used'] == 2
    assert after_limit['gear'] == 'high'
    assert after_limit['shifts_used'] == 2
    assert len(guard.calls) == 3


async def test_downshift_steps_toward_low(monkeypatch: pytest.MonkeyPatch) -> None:
    """Понижение идёт по одной ступени: high → standard → low."""
    # Arrange
    _configurable(monkeypatch, **{GEARSHIFT_GEAR_KEY: 'high'})
    guard = _Guard(results=[_ok(0.1), _ok(0.1)])
    middleware = GearshiftMiddleware(
        guard=guard,
        policy=_policy(classify_every_calls=1, min_dwell_calls=0, max_shifts=3),
    )
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    step_one = state[GEARSHIFT_STATE_KEY]['gear']
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    step_two = state[GEARSHIFT_STATE_KEY]['gear']

    # Assert
    assert step_one == 'standard'
    assert step_two == 'low'
    assert len(guard.calls) == 2


async def test_classifier_status_failure_keeps_gear_and_warns(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Не-OK статус не сдвигает передачу, сбрасывает интервал и пишет WARNING."""
    # Arrange
    _configurable(monkeypatch)
    caplog.set_level('WARNING', logger='sisyphus.agent_core.agents.middlewares.gearshift')
    guard = _Guard(
        results=[
            DecisionModelCallResult(
                status=DecisionModelCallStatus.BUDGET_EXHAUSTED,
                backend='typesafe',
                error_type='BudgetExhausted',
            )
        ]
    )
    middleware = GearshiftMiddleware(guard=guard, policy=_policy(classify_every_calls=1))
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    update = await middleware.abefore_model(state, _RUNTIME)

    # Assert
    gear_state = update[GEARSHIFT_STATE_KEY]
    assert gear_state['gear'] == 'low'
    assert gear_state['shifts_used'] == 0
    assert gear_state['calls_since_classify'] == 0
    records = [record for record in caplog.records if record.__dict__.get('code') == 'gearshift_classifier_fallback']
    assert len(records) == 1
    assert records[0].__dict__['reason'] == 'decision_model_budget_exhausted'
    assert _SECRET not in caplog.text


@pytest.mark.parametrize(
    'response',
    [
        None,
        type('Response', (), {'scores': {'complexity': {'score': math.nan}}})(),
        type('Response', (), {'scores': {'complexity': {'score': 2.5}}})(),
    ],
)
async def test_invalid_classifier_answer_keeps_current_gear(
    monkeypatch: pytest.MonkeyPatch,
    response: Any,
) -> None:
    """Пустой/NaN/вне диапазона ответ не сдвигает передачу."""
    # Arrange
    _configurable(monkeypatch)
    result = DecisionModelCallResult(status=DecisionModelCallStatus.OK, response=response, backend='typesafe')
    middleware = GearshiftMiddleware(guard=_Guard(results=[result]), policy=_policy())
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    update = await middleware.abefore_model(state, _RUNTIME)

    # Assert
    assert update[GEARSHIFT_STATE_KEY]['gear'] == 'low'
    assert update[GEARSHIFT_STATE_KEY]['shifts_used'] == 0


async def test_classifier_exception_and_inactive_guard_keep_gear(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Исключение классификатора и kill switch не роняют run и не меняют передачу."""
    # Arrange
    _configurable(monkeypatch)
    caplog.set_level('WARNING', logger='sisyphus.agent_core.agents.middlewares.gearshift')
    middleware = GearshiftMiddleware(guard=_Guard(error=RuntimeError('boom')), policy=_policy())
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    failed = await middleware.abefore_model(state, _RUNTIME)
    inactive = GearshiftMiddleware(guard=_Guard(active=False), policy=_policy())
    state2 = _state()
    state2 = {**state2, **(await inactive.abefore_model(state2, _RUNTIME))}
    killed = await inactive.abefore_model(state2, _RUNTIME)

    # Assert
    assert failed[GEARSHIFT_STATE_KEY]['gear'] == 'low'
    assert killed[GEARSHIFT_STATE_KEY]['gear'] == 'low'
    fallback = [record for record in caplog.records if record.__dict__.get('code') == 'gearshift_classifier_fallback']
    assert len(fallback) >= 2
    assert any(record.__dict__['error_type'] == 'RuntimeError' for record in fallback)
    assert any(record.__dict__['error_type'] == 'GuardInactive' for record in fallback)


async def test_semantic_breaker_opens_and_forces_high_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Повтор сигнатур открывает breaker, поднимает передачу до high один раз."""
    # Arrange
    _configurable(monkeypatch)
    caplog.set_level('WARNING', logger='sisyphus.agent_core.agents.middlewares.gearshift')
    guard = _Guard()
    high_model = object()
    policy = GearshiftPolicy(
        classify_every_calls=99,
        min_dwell_calls=0,
        max_shifts=3,
        breaker_repeats=2,
    )
    middleware = GearshiftMiddleware(guard=guard, policy=policy, models_by_gear={'high': cast('Any', high_model)})
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state['messages'] = [*state['messages'], AIMessage(content='одинаковый ответ')]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    sig_state = state[GEARSHIFT_STATE_KEY]
    state['messages'] = [*state['messages'], AIMessage(content='одинаковый ответ')]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    broken = state[GEARSHIFT_STATE_KEY]
    state['messages'] = [*state['messages'], AIMessage(content='одинаковый ответ')]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    still_open = state[GEARSHIFT_STATE_KEY]

    # Assert
    assert sig_state['breaker_open'] is False
    assert broken['breaker_open'] is True
    assert broken['gear'] == 'high'
    assert broken['breaker_gear'] == 'high'
    assert broken['shifts_used'] == 1
    assert still_open['gear'] == 'high'
    assert still_open['shifts_used'] == 1
    assert guard.calls == []
    breaker_logs = [record for record in caplog.records if record.__dict__.get('code') == 'gearshift_breaker_open']
    assert len(breaker_logs) == 1
    extra = breaker_logs[0].__dict__
    assert extra['run_id'] == _RUN_ID
    assert extra['gear'] == 'high'
    assert extra['from_gear'] == 'low'
    assert extra['repeats'] == 2


async def test_breaker_does_not_classify_and_resets_on_new_human(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При открытом breaker классификатор не вызывается; новый human сбрасывает его."""
    # Arrange
    _configurable(monkeypatch)
    guard = _Guard(results=[_ok(0.1), _ok(0.1)])
    policy = GearshiftPolicy(
        classify_every_calls=1,
        min_dwell_calls=0,
        max_shifts=3,
        breaker_repeats=2,
    )
    middleware = GearshiftMiddleware(guard=guard, policy=policy)
    state = _state()
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state['messages'] = [*state['messages'], AIMessage(content='повтор')]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state['messages'] = [*state['messages'], AIMessage(content='повтор')]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    assert state[GEARSHIFT_STATE_KEY]['breaker_open'] is True
    calls_at_open = len(guard.calls)

    # Act: ещё один ход модели с другой сигнатурой, breaker остаётся открыт
    state['messages'] = [*state['messages'], AIMessage(content='новый ответ')]
    await middleware.abefore_model(state, _RUNTIME)
    assert len(guard.calls) == calls_at_open

    # Act: новый пользовательский ход сбрасывает breaker и классифицируется
    state['messages'] = [*state['messages'], HumanMessage(content='Новая задача')]
    update = await middleware.abefore_model(state, _RUNTIME)

    # Assert
    gear_state = update[GEARSHIFT_STATE_KEY]
    assert gear_state['breaker_open'] is False
    assert gear_state['breaker_gear'] == ''
    assert gear_state['signatures'] == []
    assert len(guard.calls) == calls_at_open + 1
    state_payload = cast('dict[str, Any]', guard.calls[-1][0]['state'])
    assert state_payload['prompt'] == 'Новая задача'


async def test_breaker_opens_without_available_shift_or_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Детерминированный breaker открывается без guard и при исчерпанном max_shifts."""
    # Arrange
    _configurable(monkeypatch)
    middleware = GearshiftMiddleware(
        guard=None,
        policy=GearshiftPolicy(
            classify_every_calls=99,
            min_dwell_calls=0,
            max_shifts=0,
            breaker_repeats=2,
        ),
    )
    state = _state()

    # Act
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state['messages'] = [*state['messages'], AIMessage(content='loop')]
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state['messages'] = [*state['messages'], AIMessage(content='loop')]
    update = await middleware.abefore_model(state, _RUNTIME)

    # Assert
    gear_state = update[GEARSHIFT_STATE_KEY]
    assert gear_state['breaker_open'] is True
    assert gear_state['gear'] == 'low'
    assert gear_state['shifts_used'] == 0


async def test_state_contains_only_hashes_and_no_prompt_or_tool_args(monkeypatch: pytest.MonkeyPatch) -> None:
    """Состояние передачи JSON-совместимо и не содержит текста запроса/инструментов."""
    # Arrange
    _configurable(monkeypatch)
    middleware = GearshiftMiddleware(
        guard=_Guard(results=[_ok(1.8)]),
        policy=_policy(classify_every_calls=1, breaker_repeats=2),
    )
    state = _state(messages=[HumanMessage(content=_SECRET)])
    state = {**state, **(await middleware.abefore_model(state, _RUNTIME))}
    state['messages'] = [
        *state['messages'],
        AIMessage(
            content='ответ модели',
            tool_calls=[{'name': 'read_cv', 'args': {'query': 'аргумент-секрет'}, 'id': 'call-1'}],
        ),
        ToolMessage(content='результат инструмента', tool_call_id='call-1', name='read_cv'),
    ]

    # Act
    update = await middleware.abefore_model(state, _RUNTIME)

    # Assert
    serialized = json.dumps(update, ensure_ascii=False)
    assert _SECRET not in serialized
    assert 'аргумент-секрет' not in serialized
    assert 'результат инструмента' not in serialized
    assert 'ответ модели' not in serialized
    serializer = JsonPlusSerializer()
    encoding, blob = serializer.dumps_typed(update)
    restored = serializer.loads_typed((encoding, blob))
    assert restored[GEARSHIFT_STATE_KEY]['gear'] == 'standard'
    assert len(restored[GEARSHIFT_STATE_KEY]['signatures']) == 1


async def test_model_override_uses_gear_and_respects_inactive_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """awrap_model_call подменяет модель по передаче только в активном auto."""
    # Arrange
    base = GenericFakeChatModel(messages=iter([AIMessage(content='base')]))
    high = GenericFakeChatModel(messages=iter([AIMessage(content='high')]))
    _configurable(monkeypatch)
    middleware = GearshiftMiddleware(guard=_Guard(), policy=_policy(), models_by_gear={'high': high})
    request = ModelRequest(
        model=base,
        messages=[],
        state=cast('Any', {GEARSHIFT_STATE_KEY: {'gear': 'high'}}),
    )
    seen: list[Any] = []

    async def _handler(req: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(req.model)
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    await middleware.awrap_model_call(request, _handler)
    _configurable(
        monkeypatch,
        **{GEARSHIFT_REQUESTED_MODEL_KEY: 'explicit', GEARSHIFT_REQUESTED_REASONING_KEY: 'auto'},
    )
    await middleware.awrap_model_call(request, _handler)

    # Assert
    assert seen == [high, base]


def test_sync_wrap_model_call_uses_selected_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Синхронный путь безопасно применяет модель передачи без классификатора."""
    # Arrange
    base = GenericFakeChatModel(messages=iter([AIMessage(content='base')]))
    high = GenericFakeChatModel(messages=iter([AIMessage(content='high')]))
    _configurable(monkeypatch)
    middleware = GearshiftMiddleware(guard=_Guard(), policy=_policy(), models_by_gear={'high': high})
    request = ModelRequest(
        model=base,
        messages=[],
        state=cast('Any', {GEARSHIFT_STATE_KEY: {'gear': 'high'}}),
    )
    seen: list[Any] = []

    def _handler(req: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(req.model)
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    middleware.wrap_model_call(request, _handler)

    # Assert
    assert seen == [high]


class _ProbeModel(GenericFakeChatModel):
    """Fake-модель, записывающая имя ступени и kwargs генерации."""

    label: str = 'base'
    model_name: str = 'probe'
    reasoning_effort: str | None = None

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """Сохранить tools и reasoning_effort, чтобы граф с инструментами их видел."""
        self._bound_tools = list(tools)
        self._bound_settings = dict(kwargs)
        return self

    def _generate(
        self,
        messages: Any,
        stop: Any = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        settings = {**getattr(self, '_bound_settings', {}), **kwargs}
        calls.append((self.label, dict(settings)))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


calls: list[tuple[str, dict[str, Any]]] = []


@tool_decorator
def probe_tool() -> str:
    """Вернуть фиксированный результат для проверки смены передачи."""
    return 'tool-result'


async def test_real_graph_applies_gear_model_and_reasoning_effort() -> None:
    """В реальном графе create_agent передача выбирает модель и reasoning_effort."""
    # Arrange
    calls.clear()
    base = _ProbeModel(messages=iter([AIMessage(content='base')]), label='base')
    high = _ProbeModel(messages=iter([AIMessage(content='high')]), label='high')
    middleware = GearshiftMiddleware(
        guard=_Guard(),
        policy=GearshiftPolicy(),
        models_by_gear={'low': base, 'high': high},
    )
    reasoning = ReasoningEffortMiddleware(level_provider=lambda: 'auto')
    agent = create_agent(high, tools=[], middleware=[middleware, reasoning])
    config = {
        'configurable': {
            'run_id': _RUN_ID,
            GEARSHIFT_REQUESTED_MODEL_KEY: 'auto',
            GEARSHIFT_REQUESTED_REASONING_KEY: 'auto',
            GEARSHIFT_GEAR_KEY: 'low',
            'reasoning': 'auto',
            'model_reasoning_capability': {
                'supported': True,
                'levels': ['low', 'high'],
                'model': 'probe',
            },
        }
    }

    # Act
    result = await agent.ainvoke(
        {'messages': [{'role': 'user', 'content': _SECRET}]},
        config=cast('Any', config),
    )

    # Assert
    assert result['messages'][-1].content == 'base'
    assert result[GEARSHIFT_STATE_KEY]['gear'] == 'low'
    assert result[GEARSHIFT_EFFORT_STATE_KEY] == 'low'
    assert calls == [('base', {'reasoning_effort': 'low'})]
    assert _SECRET not in str(result[GEARSHIFT_STATE_KEY])


async def test_real_graph_switches_to_high_after_planned_shift() -> None:
    """После классификации граф вызывает модель и effort следующей передачи."""
    # Arrange
    calls.clear()
    mid = _ProbeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'probe_tool', 'args': {}, 'id': 'call-1'}],
                )
            ]
        ),
        label='mid',
    )
    high = _ProbeModel(messages=iter([AIMessage(content='high')]), label='high')
    guard = _Guard(results=[_ok(1.9), _ok(1.9)])
    middleware = GearshiftMiddleware(
        guard=guard,
        policy=GearshiftPolicy(classify_every_calls=1, min_dwell_calls=0, max_shifts=3),
        models_by_gear={'standard': mid, 'high': high},
    )
    reasoning = ReasoningEffortMiddleware(level_provider=lambda: 'auto')
    agent = create_agent(mid, tools=[probe_tool], middleware=[middleware, reasoning])
    config = {
        'configurable': {
            'run_id': _RUN_ID,
            GEARSHIFT_REQUESTED_MODEL_KEY: 'auto',
            GEARSHIFT_REQUESTED_REASONING_KEY: 'auto',
            GEARSHIFT_GEAR_KEY: 'standard',
            'reasoning': 'auto',
            'model_reasoning_capability': {
                'supported': True,
                'levels': ['low', 'high'],
                'model': 'probe',
            },
        }
    }

    # Act
    result = await agent.ainvoke(
        {'messages': [{'role': 'user', 'content': _SECRET}]},
        config=cast('Any', config),
    )

    # Assert
    assert result['messages'][-1].content == 'high'
    assert result[GEARSHIFT_STATE_KEY]['gear'] == 'high'
    assert result[GEARSHIFT_EFFORT_STATE_KEY] == 'high'
    assert calls[-1][0] == 'high'
    assert calls[-1][1].get('reasoning_effort') == 'high'
