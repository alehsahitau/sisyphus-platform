"""SmartSteerTriage: классификатор, порог, fallback и приватность состояния."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.decisions import Choice

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallResult, DecisionModelCallStatus
from src.domain.steer_triage import (
    STEER_ACTIVE_PROMPT_MAX_CHARS,
    STEER_MESSAGE_MAX_CHARS,
    STEER_TRUNCATION_MARKER,
    SteerTriageOutcome,
)
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.steer_triage import (
    ADDITIVE_HINT_LABEL,
    SIDE_BRANCH_LABEL,
    STEER_TRIAGE_QUESTION_ID,
    SmartSteerTriageClassifier,
)
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest


def _config(
    *,
    enabled: bool = True,
    steer_enabled: bool = True,
    min_confidence: float = 0.8,
    max_pending: int = 3,
) -> DecisionModelsConfig:
    """Конфигурация с локальным loopback-endpoint без реального сетевого клиента."""
    return DecisionModelsConfig(
        enabled=enabled,
        steer_triage_enabled=steer_enabled,
        steer_triage_side_branch_min_confidence=min_confidence,
        steer_triage_max_side_branch_per_run=max_pending,
        base_url='http://127.0.0.1:8080',
    )


class _Guard:
    """Двойник `DecisionModelGuard` с записью запросов и управляемым исходом."""

    def __init__(
        self,
        *,
        active: bool = True,
        result: DecisionModelCallResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self._active = active
        self._result = result
        self._error = error
        self.calls: list[tuple[ClassifierRequest, str | None]] = []

    def is_active(self) -> bool:
        """Вернуть настроенную активность политики."""
        return self._active

    async def classify(
        self,
        request: ClassifierRequest,
        *,
        run_id: str | None = None,
    ) -> DecisionModelCallResult:
        """Записать запрос и вернуть заранее заданный исход или сбой."""
        self.calls.append((request, run_id))
        if self._error is not None:
            raise self._error
        if self._result is None:
            raise AssertionError('результат guard не задан')
        return self._result


def _response(choice: Any, confidence: Any) -> Any:
    """Собрать ответ с одной меткой `Choice` для классификатора."""
    return SimpleNamespace(choices={STEER_TRIAGE_QUESTION_ID: SimpleNamespace(choice=choice, confidence=confidence)})


def _ok(choice: Any = SIDE_BRANCH_LABEL, confidence: Any = 0.9) -> DecisionModelCallResult:
    """Успешный результат вызова с ответом `Choice`."""
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=_response(choice, confidence),
        backend='typesafe',
    )


async def test_disabled_layer_returns_additive_without_guard_call() -> None:
    """При выключенном мастере классификатор не вызывается."""
    # Arrange
    guard = _Guard(result=_ok())
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config(enabled=False, steer_enabled=False))

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Уточнение')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'disabled'
    assert guard.calls == []


async def test_disabled_steer_flag_returns_additive_without_guard_call() -> None:
    """Подфлаг steer_triage выключен — ноль вызовов классификатора."""
    # Arrange
    guard = _Guard(result=_ok())
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config(steer_enabled=False))

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Утечка')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.reason == 'disabled'
    assert guard.calls == []


async def test_inactive_guard_or_missing_guard_falls_back_without_call() -> None:
    """Kill switch/неактивная политика и отсутствие guard дают additive без вызова."""
    # Arrange
    guard = _Guard(active=False, result=_ok())
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Новая тема')
    no_guard = await SmartSteerTriageClassifier(guard=None, config=_config()).classify(
        run_id='r2', active_prompt='Задача', message='Новая тема'
    )

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'decision_model_unavailable'
    assert no_guard.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert no_guard.reason == 'decision_model_unavailable'
    assert guard.calls == []


async def test_confident_side_branch_is_proposed() -> None:
    """Уверенная метка side_branch выше порога даёт SIDE_BRANCH."""
    # Arrange
    guard = _Guard(result=_ok(choice=SIDE_BRANCH_LABEL, confidence=0.81))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config(min_confidence=0.8))

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Отдельная тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.SIDE_BRANCH
    assert decision.fallback is False
    assert decision.reason == 'side_branch'
    assert decision.confidence == pytest.approx(0.81)
    assert len(guard.calls) == 1
    assert guard.calls[0][1] == 'r1'


async def test_side_branch_below_threshold_falls_back_to_additive() -> None:
    """Неуверенная side_branch ниже порога превращается в additive fallback."""
    # Arrange
    guard = _Guard(result=_ok(choice=SIDE_BRANCH_LABEL, confidence=0.79))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config(min_confidence=0.8))

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Может, новая тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'low_confidence'


async def test_threshold_is_inclusive() -> None:
    """Уверенность ровно на пороге достаточна для предложения ветки."""
    # Arrange
    guard = _Guard(result=_ok(choice=SIDE_BRANCH_LABEL, confidence=0.8))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config(min_confidence=0.8))

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.SIDE_BRANCH


async def test_explicit_additive_choice_is_not_fallback() -> None:
    """Явный ответ additive_hint не считается деградацией."""
    # Arrange
    guard = _Guard(result=_ok(choice=ADDITIVE_HINT_LABEL, confidence=0.95))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Уточнение')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is False
    assert decision.reason == 'additive_hint'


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
async def test_non_ok_statuses_fall_back_to_additive(status: DecisionModelCallStatus) -> None:
    """Любой не-OK статус guard'а — additive fallback с причиной."""
    # Arrange
    result = DecisionModelCallResult(status=status, backend='typesafe', error_type='ModelTimeoutError')
    guard = _Guard(result=result)
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == f'decision_model_{status.value}'
    assert decision.error_type == 'ModelTimeoutError'


async def test_ok_without_response_falls_back() -> None:
    """OK без ответа классификатора трактуется как additive fallback."""
    # Arrange
    guard = _Guard(result=DecisionModelCallResult(status=DecisionModelCallStatus.OK, backend='typesafe'))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'invalid_answer'
    assert decision.error_type == 'EmptyResponse'


async def test_guard_exception_falls_back() -> None:
    """Исключение guard'а не выходит наружу и даёт additive fallback."""
    # Arrange
    guard = _Guard(error=RuntimeError('boom'))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'classifier_exception'
    assert decision.error_type == 'RuntimeError'


@pytest.mark.parametrize(
    'confidence',
    [None, True, '0.9', math.nan, math.inf, -0.1, 1.1],
)
async def test_invalid_confidence_falls_back(confidence: Any) -> None:
    """NaN, bool, строка и значение вне [0, 1] — невалидный ответ."""
    # Arrange
    guard = _Guard(result=_ok(choice=SIDE_BRANCH_LABEL, confidence=confidence))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'invalid_answer'


@pytest.mark.parametrize(
    'response',
    [
        None,
        SimpleNamespace(choices=None),
        SimpleNamespace(choices={}),
        SimpleNamespace(choices={STEER_TRIAGE_QUESTION_ID: None}),
        SimpleNamespace(choices={STEER_TRIAGE_QUESTION_ID: SimpleNamespace(choice=123, confidence=0.9)}),
    ],
)
async def test_missing_or_malformed_answer_falls_back(response: Any) -> None:
    """Отсутствующий или кривой ответ — additive fallback без исключения."""
    # Arrange
    guard = _Guard(
        result=DecisionModelCallResult(status=DecisionModelCallStatus.OK, response=response, backend='typesafe')
    )
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'invalid_answer'


async def test_unknown_choice_falls_back() -> None:
    """Метка вне заданных labels не может стать веткой."""
    # Arrange
    guard = _Guard(result=_ok(choice='side_branch_unknown', confidence=0.99))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())

    # Act
    decision = await classifier.classify(run_id='r1', active_prompt='Задача', message='Тема')

    # Assert
    assert decision.outcome is SteerTriageOutcome.ADDITIVE_HINT
    assert decision.fallback is True
    assert decision.reason == 'unknown_choice'


async def test_state_contains_only_truncated_texts_and_choice_question() -> None:
    """В state уходят только два обрезанных текста, без секретов; вопрос — Choice."""
    # Arrange
    guard = _Guard(result=_ok(choice=ADDITIVE_HINT_LABEL, confidence=0.9))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())
    secret_tail = 'СЕКРЕТ-ПОСЛЕ-ОБРЕЗКИ'  # noqa: S105 - тестовый маркер, не пароль
    active_prompt = 'а' * STEER_ACTIVE_PROMPT_MAX_CHARS + secret_tail
    message = 'б' * STEER_MESSAGE_MAX_CHARS + secret_tail

    # Act
    await classifier.classify(run_id='r1', active_prompt=active_prompt, message=message)

    # Assert
    request, _run_id = guard.calls[0]
    assert set(request['state']) == {'active_prompt', 'message'}
    state = request['state']
    assert isinstance(state, dict)
    assert str(state['active_prompt']).endswith(STEER_TRUNCATION_MARKER)
    assert str(state['message']).endswith(STEER_TRUNCATION_MARKER)
    assert len(str(state['active_prompt'])) == STEER_ACTIVE_PROMPT_MAX_CHARS + len(STEER_TRUNCATION_MARKER)
    assert len(str(state['message'])) == STEER_MESSAGE_MAX_CHARS + len(STEER_TRUNCATION_MARKER)
    assert secret_tail not in str(state)
    question = request['questions'][STEER_TRIAGE_QUESTION_ID]
    assert isinstance(question, Choice)
    assert set(question.criteria) == {ADDITIVE_HINT_LABEL, SIDE_BRANCH_LABEL}
    assert question.instructions


async def test_logs_contain_only_structural_fields_without_text() -> None:
    """Событие классификатора не содержит текста сообщений и лишних полей."""
    # Arrange
    clear_log_context()
    buf, _logger = _capture_json_logs()
    guard = _Guard(result=_ok(choice=SIDE_BRANCH_LABEL, confidence=0.9))
    classifier = SmartSteerTriageClassifier(guard=guard, config=_config())
    message = 'приватный текст пользователя'
    active_prompt = 'секретный запрос запуска'

    # Act
    await classifier.classify(run_id='r1', active_prompt=active_prompt, message=message)

    # Assert
    records = [item for item in _parse_json_lines(buf) if item.get('code') == 'steer_triage_side_branch']
    assert len(records) == 1
    record = records[0]
    assert message not in str(record)
    assert active_prompt not in str(record)
    for field in (
        'code',
        'run_id',
        'outcome',
        'confidence',
        'fallback',
        'reason',
        'backend',
        'duration_ms',
        'error_type',
    ):
        assert field in record
    assert record['run_id'] == 'r1'
    assert record['outcome'] == 'side_branch'
    assert record['fallback'] is False
