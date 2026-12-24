"""Тесты рантайма decision models: политика, kill switch, бюджет и таймаут."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from langchain_core.decisions import BaseDecisionModel, ClassifierRequest, ClassifierResponse, Noul
from langchain_core.exceptions import ModelRefusalError
from langchain_core.runnables.config import var_child_runnable_config

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallStatus
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.circuit import DecisionModelBudget, DecisionModelRuntimePolicy
from src.infrastructure.decision_models.runtime import DecisionModelRuntime, resolve_run_id

_RUNTIME_LOGGER = 'sisyphus.infrastructure.decision_models.runtime'
_CIRCUIT_LOGGER = 'sisyphus.infrastructure.decision_models.circuit'
_SENTINEL = 'SENTINEL-SECRET-42'


class _FakeClassifier(BaseDecisionModel):
    """Фейковая decision model: ok, ошибка, отказ, задержка или отмена."""

    model: str = 'fake-decision'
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
            raise RuntimeError(f'provider failed on {state}')
        if self.behavior == 'refusal':
            raise ModelRefusalError('refused')
        if self.behavior == 'cancel':
            raise asyncio.CancelledError
        return ClassifierResponse.model_validate(
            {
                'model': 'fake-decision',
                'answers': {
                    'is_risky': {'type': 'noul', 'noul': 0.1},
                },
            }
        )


def _request(state: str = 'user text') -> ClassifierRequest:
    return {
        'state': state,
        'questions': {'is_risky': Noul(instructions='Risky?')},
    }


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


def _runtime(
    classifier: _FakeClassifier | None = None,
    *,
    config: DecisionModelsConfig | None = None,
    budget: DecisionModelBudget | None = None,
) -> tuple[DecisionModelRuntime, _FakeClassifier, DecisionModelRuntimePolicy]:
    model = classifier or _FakeClassifier()
    policy = DecisionModelRuntimePolicy(config or _enabled_config())
    runtime = DecisionModelRuntime(classifier=model, policy=policy, budget=budget)
    return runtime, model, policy


async def test_success_returns_response_without_payload_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Успешный вызов возвращает ответ, а лог не содержит state/questions."""
    caplog.set_level(logging.DEBUG, logger=_RUNTIME_LOGGER)
    runtime, classifier, _ = _runtime()

    result = await runtime.classify(_request(_SENTINEL), run_id='run-ok')

    assert result.status is DecisionModelCallStatus.OK
    assert result.ok is True
    assert result.response is not None
    assert result.backend == 'typesafe'
    assert result.run_id == 'run-ok'
    assert classifier.calls == 1
    assert _SENTINEL not in caplog.text
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_call']
    assert len(records) == 1
    assert {'code', 'backend', 'run_id', 'duration_ms', 'error_type'} <= set(records[0].__dict__)


async def test_budget_limits_calls_per_run_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    """Бюджет считается по `run_id`; исчерпание предупреждает один раз."""
    caplog.set_level(logging.WARNING, logger=_RUNTIME_LOGGER)
    runtime, classifier, _ = _runtime(config=_enabled_config(max_calls_per_run=2))

    first = await runtime.classify(_request(), run_id='run-budget')
    second = await runtime.classify(_request(), run_id='run-budget')
    third = await runtime.classify(_request(), run_id='run-budget')
    fourth = await runtime.classify(_request(), run_id='run-budget')
    other = await runtime.classify(_request(), run_id='run-other')

    assert first.ok is True
    assert second.ok is True
    assert third.status is DecisionModelCallStatus.BUDGET_EXHAUSTED
    assert fourth.status is DecisionModelCallStatus.BUDGET_EXHAUSTED
    assert other.ok is True
    assert classifier.calls == 3
    assert runtime.budget.used('run-budget') == 2
    warnings = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_budget_exhausted']
    assert len(warnings) == 1
    assert warnings[0].__dict__['backend'] == 'typesafe'
    assert warnings[0].__dict__['run_id'] == 'run-budget'
    assert warnings[0].__dict__['error_type'] == 'BudgetExhausted'


async def test_disabled_policy_skips_and_runtime_toggle_enables() -> None:
    """Выключенная политика не вызывает классификатор; переключатель действует без рестарта."""
    runtime, classifier, policy = _runtime(config=DecisionModelsConfig())

    skipped = await runtime.classify(_request(), run_id='run-toggle')
    policy.set_enabled(True)
    allowed = await runtime.classify(_request(), run_id='run-toggle')

    assert skipped.status is DecisionModelCallStatus.DISABLED
    assert allowed.ok is True
    assert classifier.calls == 1


async def test_kill_switch_blocks_subsequent_calls(caplog: pytest.LogCaptureFixture) -> None:
    """Kill switch мгновенно переводит вызовы в KILLED и хранит первую причину."""
    caplog.set_level(logging.WARNING, logger=_CIRCUIT_LOGGER)
    runtime, classifier, policy = _runtime()

    before = await runtime.classify(_request(), run_id='run-kill')
    policy.kill('operator-stop')
    after = await runtime.classify(_request(), run_id='run-kill')
    policy.kill('second-reason')

    assert before.ok is True
    assert after.status is DecisionModelCallStatus.KILLED
    assert after.response is None
    assert classifier.calls == 1
    assert policy.is_killed() is True
    assert policy.killed is True
    assert policy.enabled is False
    assert policy.kill_reason == 'operator-stop'
    assert policy.is_active() is False
    kills = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_killed']
    assert len(kills) == 1
    assert set(kills[0].__dict__) >= {'code', 'backend', 'run_id', 'duration_ms', 'error_type'}
    assert 'operator-stop' not in caplog.text


async def test_kill_during_inflight_call_discards_response() -> None:
    """Поздний kill не применяет ответ, полученный после выключения."""
    classifier = _FakeClassifier(delay=0.05)
    runtime, _, policy = _runtime(classifier)

    task = asyncio.create_task(runtime.classify(_request(), run_id='run-inflight'))
    await asyncio.sleep(0.005)
    policy.kill('inflight')
    result = await task

    assert result.status is DecisionModelCallStatus.KILLED
    assert result.response is None
    assert classifier.calls == 1


async def test_timeout_returns_structured_status(caplog: pytest.LogCaptureFixture) -> None:
    """Таймаут через `asyncio.timeout` даёт TIMEOUT и WARNING без payload."""
    caplog.set_level(logging.WARNING, logger=_RUNTIME_LOGGER)
    classifier = _FakeClassifier(delay=0.2)
    runtime, _, _ = _runtime(classifier, config=_enabled_config(timeout_ms=10))

    result = await runtime.classify(_request(_SENTINEL), run_id='run-timeout')

    assert result.status is DecisionModelCallStatus.TIMEOUT
    assert result.error_type == 'TimeoutError'
    assert result.response is None
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_timeout']
    assert len(records) == 1
    assert records[0].__dict__['backend'] == 'typesafe'
    assert records[0].__dict__['run_id'] == 'run-timeout'
    assert records[0].__dict__['duration_ms'] is not None
    assert _SENTINEL not in caplog.text


async def test_refusal_returns_refused_status(caplog: pytest.LogCaptureFixture) -> None:
    """Отказ провайдера — REFUSED и WARNING."""
    caplog.set_level(logging.WARNING, logger=_RUNTIME_LOGGER)
    runtime, _, _ = _runtime(_FakeClassifier(behavior='refusal'))

    result = await runtime.classify(_request(), run_id='run-refused')

    assert result.status is DecisionModelCallStatus.REFUSED
    assert result.error_type == 'ModelRefusalError'
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_refused']
    assert len(records) == 1


async def test_provider_error_logs_only_structural_fields(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой провайдера — ERROR без текста ошибки, state и questions в логе."""
    caplog.set_level(logging.ERROR, logger=_RUNTIME_LOGGER)
    runtime, _, _ = _runtime(_FakeClassifier(behavior='error'))

    result = await runtime.classify(_request(_SENTINEL), run_id='run-error')

    assert result.status is DecisionModelCallStatus.ERROR
    assert result.error_type == 'RuntimeError'
    records = [record for record in caplog.records if record.__dict__.get('code') == 'decision_model_unavailable']
    assert len(records) == 1
    extra = records[0].__dict__
    assert extra['backend'] == 'typesafe'
    assert extra['run_id'] == 'run-error'
    assert extra['duration_ms'] is not None
    assert extra['error_type'] == 'RuntimeError'
    assert _SENTINEL not in caplog.text
    assert 'questions' not in extra
    assert 'state' not in extra
    assert 'response' not in extra


async def test_cancellation_propagates() -> None:
    """Отмена задачи не превращается в структурный отказ."""
    runtime, _, _ = _runtime(_FakeClassifier(behavior='cancel'))

    with pytest.raises(asyncio.CancelledError):
        await runtime.classify(_request(), run_id='run-cancel')


async def test_run_id_resolved_from_context_configurable() -> None:
    """`run_id` берётся из `configurable` графа, если не передан явно."""
    runtime, _, _ = _runtime()
    token = var_child_runnable_config.set({'configurable': {'run_id': 'run-context'}})
    try:
        result = await runtime.classify(_request())
        assert resolve_run_id() == 'run-context'
    finally:
        var_child_runnable_config.reset(token)

    assert result.run_id == 'run-context'
    assert runtime.budget.used('run-context') == 1


def test_budget_cache_is_bounded_lru() -> None:
    """Bounded LRU вытесняет старые запуски и не растёт бесконечно."""
    budget = DecisionModelBudget(capacity=2)

    assert budget.reserve('run-1', 5) is True
    assert budget.reserve('run-2', 5) is True
    assert budget.reserve('run-3', 5) is True

    assert budget.used('run-1') == 0
    assert budget.used('run-2') == 1
    assert budget.used('run-3') == 1


def test_policy_snapshot_reflects_kill() -> None:
    """Снимок политики несёт пределы и активность."""
    policy = DecisionModelRuntimePolicy(_enabled_config(timeout_ms=1500, max_calls_per_run=7))

    active = policy.snapshot()
    policy.kill('stop')
    killed = policy.snapshot()

    assert active.enabled is True
    assert active.killed is False
    assert active.active is True
    assert active.backend == 'typesafe'
    assert active.max_calls_per_run == 7
    assert active.timeout_s == pytest.approx(1.5)
    assert killed.killed is True
    assert killed.active is False
