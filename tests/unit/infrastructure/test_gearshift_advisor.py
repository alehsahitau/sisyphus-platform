"""GearshiftAdvisor: начальный выбор передачи, маршруты, effort и fail-open."""

from __future__ import annotations

import logging
import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from langchain_core.decisions import Score

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallResult, DecisionModelCallStatus
from src.application.runs.dto import GearshiftRequest
from src.infrastructure.config.decision_models import DecisionModelsConfig, DecisionRouteSection
from src.infrastructure.decision_models.gearshift import (
    GEARSHIFT_COMPLEXITY_QUESTION_ID,
    GearshiftAdvisor,
)
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest


class _Guard:
    """Двойник guard decision models с записью запросов и управляемым исходом."""

    def __init__(
        self,
        *,
        active: bool = True,
        result: DecisionModelCallResult | None = None,
        error: Exception | None = None,
        active_error: Exception | None = None,
    ) -> None:
        self._active = active
        self._result = result
        self._error = error
        self._active_error = active_error
        self.calls: list[tuple[ClassifierRequest, str | None]] = []
        self.active_calls = 0

    def is_active(self) -> bool:
        self.active_calls += 1
        if self._active_error is not None:
            raise self._active_error
        return self._active

    async def classify(
        self,
        request: ClassifierRequest,
        *,
        run_id: str | None = None,
    ) -> DecisionModelCallResult:
        self.calls.append((request, run_id))
        if self._error is not None:
            raise self._error
        if self._result is None:
            raise AssertionError('результат guard не задан')
        return self._result


def _config(**overrides: Any) -> DecisionModelsConfig:
    base: dict[str, Any] = {
        'enabled': True,
        'gearshift_enabled': True,
        'backend': 'typesafe',
        'base_url': 'http://127.0.0.1:8080',
        'gearshift_route_low': 'low-route',
        'gearshift_route_standard': 'std-route',
        'gearshift_route_high': 'high-route',
        'gearshift_effort_low': 'low',
        'gearshift_effort_standard': '',
        'gearshift_effort_high': 'high',
        'routes': {
            'low-route': DecisionRouteSection(provider='ollama', model='tiny'),
            'std-route': DecisionRouteSection(provider='openai', model='mid'),
            'high-route': DecisionRouteSection(model='big'),
        },
    }
    base.update(overrides)
    return DecisionModelsConfig(**base)


def _request(**overrides: Any) -> GearshiftRequest:
    base: dict[str, Any] = {
        'run_id': 'run-1',
        'prompt': 'Сложный многошаговый анализ проекта',
        'baseline_provider': 'ollama',
        'baseline_model': 'base-model',
        'baseline_reasoning': 'auto',
        'requested_model': 'auto',
        'requested_reasoning': 'auto',
    }
    base.update(overrides)
    return GearshiftRequest(**base)


def _ok(score: Any = 1.9, backend: str = 'typesafe') -> DecisionModelCallResult:
    response = cast('Any', SimpleNamespace(scores={GEARSHIFT_COMPLEXITY_QUESTION_ID: SimpleNamespace(score=score)}))
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=response,
        backend=backend,
        duration_ms=12.5,
    )


@pytest.mark.parametrize(
    ('config_overrides', 'request_overrides', 'reason'),
    [
        ({'enabled': False, 'gearshift_enabled': False}, {}, 'disabled'),
        ({'gearshift_enabled': False}, {}, 'disabled'),
        ({}, {'requested_model': 'explicit', 'requested_reasoning': 'high'}, 'not_auto'),
    ],
)
async def test_disabled_or_non_auto_returns_baseline_without_classifier(
    config_overrides: dict[str, Any],
    request_overrides: dict[str, Any],
    reason: str,
) -> None:
    """Выключенный слой или явный выбор не вызывают классификатор."""
    # Arrange
    guard = _Guard(result=_ok())
    advisor = GearshiftAdvisor(guard=guard, config=_config(**config_overrides))
    request = _request(**request_overrides)

    # Act
    resolution = await advisor.resolve(request)

    # Assert
    assert guard.calls == []
    assert resolution.gear == ''
    assert resolution.fallback is False
    assert resolution.reason == reason
    assert resolution.provider == request.baseline_provider
    assert resolution.model == request.baseline_model
    assert resolution.reasoning == request.baseline_reasoning


async def test_inactive_or_missing_guard_falls_back_without_call() -> None:
    """Kill switch/неактивная политика и отсутствие guard дают fail-open baseline."""
    # Arrange
    guard = _Guard(active=False, result=_ok())
    advisor = GearshiftAdvisor(guard=guard, config=_config())
    no_guard = GearshiftAdvisor(guard=None, config=_config())

    # Act
    cut = await advisor.resolve(_request())
    missing = await no_guard.resolve(_request())

    # Assert
    assert guard.calls == []
    assert cut.fallback is True
    assert cut.gear == ''
    assert cut.reason == 'inactive'
    assert cut.model == 'base-model'
    assert missing.fallback is True
    assert missing.reason == 'inactive'
    assert missing.error_type == 'GuardMissing'


async def test_success_maps_thresholds_routes_and_effort() -> None:
    """Score переводится в ступень, маршрут модели и effort передачи."""
    # Arrange
    cases = [
        (0.2, 'low', 'ollama', 'tiny', 'low'),
        (1.0, 'standard', 'openai', 'mid', 'auto'),
        (1.9, 'high', 'ollama', 'big', 'high'),
    ]

    # Act / Assert
    for score, gear, provider, model, reasoning in cases:
        guard = _Guard(result=_ok(score))
        advisor = GearshiftAdvisor(guard=guard, config=_config())
        resolution = await advisor.resolve(_request())

        assert resolution.fallback is False
        assert resolution.reason == 'resolved'
        assert resolution.gear == gear
        assert resolution.provider == provider
        assert resolution.model == model
        assert resolution.reasoning == reasoning
        assert resolution.score == score
        assert guard.calls[0][1] == 'run-1'


async def test_route_provider_falls_back_to_baseline_when_only_model_set() -> None:
    """Маршрут с одним provider сохраняет baseline-модель, и наоборот."""
    # Arrange
    config = _config(
        routes={
            'low-route': DecisionRouteSection(provider='deepseek'),
            'std-route': DecisionRouteSection(model='only-model'),
            'high-route': DecisionRouteSection(model='big'),
        }
    )
    advisor = GearshiftAdvisor(guard=_Guard(result=_ok(0.1)), config=config)

    # Act
    low = await advisor.resolve(_request())

    # Assert
    assert (low.provider, low.model) == ('deepseek', 'base-model')
    standard_guard = _Guard(result=_ok(1.0))
    standard = await GearshiftAdvisor(guard=standard_guard, config=config).resolve(_request())
    assert (standard.provider, standard.model) == ('ollama', 'only-model')


async def test_explicit_model_and_reasoning_are_not_overridden() -> None:
    """Явный выбор пользователя не меняется авто-машиной."""
    # Arrange
    guard = _Guard(result=_ok(1.9))
    advisor = GearshiftAdvisor(guard=guard, config=_config())

    # Act
    explicit_model = await advisor.resolve(
        _request(requested_model='glm-5', requested_reasoning='auto', baseline_model='glm-5')
    )
    explicit_reasoning = await advisor.resolve(
        _request(requested_model='auto', requested_reasoning='medium', baseline_reasoning='medium')
    )

    # Assert
    assert (explicit_model.model, explicit_model.provider) == ('glm-5', 'ollama')
    assert explicit_model.reasoning == 'high'
    assert explicit_model.gear == 'high'
    assert explicit_reasoning.reasoning == 'medium'
    assert explicit_reasoning.model == 'big'
    assert explicit_reasoning.gear == 'high'


async def test_classifier_request_state_contains_only_truncated_prompt() -> None:
    """В state уходят только обрезанный prompt и вопрос Score из трёх критериев."""
    # Arrange
    secret_tail = 'СЕКРЕТ-ПОСЛЕ-ОБРЕЗКИ'  # noqa: S105 - тестовый маркер
    prompt = 'а' * 2000 + secret_tail
    guard = _Guard(result=_ok(1.0))
    advisor = GearshiftAdvisor(guard=guard, config=_config())

    # Act
    await advisor.resolve(_request(prompt=prompt))

    # Assert
    request, _run_id = guard.calls[0]
    state = cast('dict[str, Any]', request['state'])
    assert set(state) == {'prompt'}
    prompt_state = str(state['prompt'])
    assert prompt_state.endswith('… [truncated]')
    assert secret_tail not in prompt_state
    question = request['questions'][GEARSHIFT_COMPLEXITY_QUESTION_ID]
    assert isinstance(question, Score)
    assert len(question.criteria) == 3
    assert 'сложност' in str(question.instructions).lower()


@pytest.mark.parametrize(
    'status',
    [
        DecisionModelCallStatus.DISABLED,
        DecisionModelCallStatus.KILLED,
        DecisionModelCallStatus.BUDGET_EXHAUSTED,
        DecisionModelCallStatus.TIMEOUT,
        DecisionModelCallStatus.REFUSED,
        DecisionModelCallStatus.ERROR,
    ],
)
async def test_non_ok_status_falls_back_to_baseline(status: DecisionModelCallStatus) -> None:
    """Любой не-OK статус guard даёт fallback на baseline с причиной."""
    # Arrange
    result = DecisionModelCallResult(status=status, backend='typesafe', error_type='ProviderFailure')
    guard = _Guard(result=result)
    advisor = GearshiftAdvisor(guard=guard, config=_config())

    # Act
    resolution = await advisor.resolve(_request())

    # Assert
    assert resolution.fallback is True
    assert resolution.gear == ''
    assert resolution.provider == 'ollama'
    assert resolution.model == 'base-model'
    assert resolution.reasoning == 'auto'
    assert resolution.reason == f'decision_model_{status.value}'
    assert resolution.error_type == 'ProviderFailure'
    assert resolution.backend == 'typesafe'


async def test_guard_exception_and_active_error_fall_back() -> None:
    """Исключение классификатора или проверки политики не выходит наружу."""
    # Arrange
    failing = _Guard(error=RuntimeError('boom'))
    active_failing = _Guard(active_error=ValueError('policy'))

    # Act
    failed = await GearshiftAdvisor(guard=failing, config=_config()).resolve(_request())
    policy_failed = await GearshiftAdvisor(guard=active_failing, config=_config()).resolve(_request())

    # Assert
    assert failed.fallback is True
    assert failed.reason == 'classifier_exception'
    assert failed.error_type == 'RuntimeError'
    assert failed.model == 'base-model'
    assert policy_failed.fallback is True
    assert policy_failed.reason == 'inactive'
    assert policy_failed.error_type == 'ValueError'


@pytest.mark.parametrize(
    ('response', 'expected_error'),
    [
        (None, 'EmptyResponse'),
        (SimpleNamespace(scores={'complexity': SimpleNamespace(score=math.nan)}), 'InvalidScore'),
        (SimpleNamespace(scores={'complexity': SimpleNamespace(score=math.inf)}), 'InvalidScore'),
        (SimpleNamespace(scores={'complexity': SimpleNamespace(score=-0.1)}), 'InvalidScore'),
        (SimpleNamespace(scores={'complexity': SimpleNamespace(score=2.1)}), 'InvalidScore'),
        (SimpleNamespace(scores={'complexity': SimpleNamespace(score=True)}), 'InvalidScore'),
        (SimpleNamespace(scores={'complexity': SimpleNamespace(score='1')}), 'InvalidScore'),
        (SimpleNamespace(scores={}), 'MissingScoreAnswer'),
    ],
)
async def test_invalid_response_falls_back_to_baseline(response: Any, expected_error: str) -> None:
    """Пустой/NaN/вне диапазона ответ классификатора даёт fail-open baseline."""
    # Arrange
    result = DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=response,
        backend='typesafe',
    )
    guard = _Guard(result=result)
    advisor = GearshiftAdvisor(guard=guard, config=_config())

    # Act
    resolution = await advisor.resolve(_request())

    # Assert
    assert resolution.fallback is True
    assert resolution.gear == ''
    assert resolution.reason == 'invalid_answer'
    assert resolution.error_type == expected_error
    assert resolution.model == 'base-model'


async def test_logs_are_structural_without_prompt_text() -> None:
    """Успешное и fallback события содержат структурные поля и не содержат prompt."""
    # Arrange
    clear_log_context()
    buf, _logger = _capture_json_logs()
    secret = 'приватный текст пользователя'  # noqa: S105 - тестовый маркер
    guard = _Guard(result=_ok(1.8))
    advisor = GearshiftAdvisor(guard=guard, config=_config())

    # Act
    await advisor.resolve(_request(prompt=secret, run_id='run-log'))
    failed_guard = _Guard(error=RuntimeError('down'))
    await GearshiftAdvisor(guard=failed_guard, config=_config()).resolve(_request(prompt=secret, run_id='run-log-2'))

    # Assert
    records = _parse_json_lines(buf)
    resolved = [item for item in records if item.get('code') == 'gearshift_initial_resolved']
    assert len(resolved) == 1
    assert resolved[0]['run_id'] == 'run-log'
    assert resolved[0]['gear'] == 'high'
    assert resolved[0]['score'] == 1.8
    assert resolved[0]['model_changed'] is True
    assert resolved[0]['effort_changed'] is True
    assert resolved[0]['backend'] == 'typesafe'
    assert 'duration_ms' in resolved[0]
    fallback = [item for item in records if item.get('code') == 'gearshift_initial_fallback']
    assert len(fallback) == 1
    assert fallback[0]['reason'] == 'classifier_exception'
    assert fallback[0]['error_type'] == 'RuntimeError'
    assert secret not in buf.getvalue()
    assert not [record for record in fallback if secret in str(record)]


async def test_inactive_warning_logs_without_prompt(caplog: pytest.LogCaptureFixture) -> None:
    """Неактивный guard пишет WARNING без текста пользователя."""
    # Arrange
    caplog.set_level(logging.WARNING, logger='src.infrastructure.decision_models.gearshift')
    secret = 'секретный текст запроса'  # noqa: S105 - тестовый маркер

    # Act
    resolution = await GearshiftAdvisor(guard=_Guard(active=False), config=_config()).resolve(_request(prompt=secret))

    # Assert
    assert resolution.fallback is True
    assert secret not in caplog.text
    assert any(record.__dict__.get('code') == 'gearshift_initial_fallback' for record in caplog.records)
