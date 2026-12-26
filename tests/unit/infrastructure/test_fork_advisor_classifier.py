"""ForkAdvisor: флаги, порог, fallback-статусы, приватность state и логи."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.decisions import Choice

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallResult, DecisionModelCallStatus
from src.domain.speculative_fork import (
    FORK_ADVISOR_ANSWER_MAX_CHARS,
    FORK_ADVISOR_REQUEST_MAX_CHARS,
    FORK_TRUNCATION_MARKER,
    ForkAdvice,
)
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.fork_advisor import (
    FORK_ADVISOR_QUESTION_ID,
    NO_FORK_LABEL,
    PROPOSE_FORK_LABEL,
    SPECULATIVE_AUTO_FORK_LABEL,
    ForkAdvisor,
)
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest

_LONG_ANSWER = 'Ответ ассистента достаточно подробный, чтобы его можно было оценить и предложить ветвление. ' * 2


def _config(
    *,
    enabled: bool = True,
    fork_enabled: bool = True,
    speculative: bool = True,
    min_confidence: float = 0.75,
) -> DecisionModelsConfig:
    """Конфигурация с локальным endpoint без сетевого вызова."""
    return DecisionModelsConfig(
        enabled=enabled,
        base_url='http://127.0.0.1:8080',
        fork_advisor_enabled=fork_enabled,
        speculative_fork_enabled=speculative and fork_enabled,
        fork_advisor_min_confidence=min_confidence,
    )


class _Guard:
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
        return self._active

    async def classify(self, request: ClassifierRequest, *, run_id: str | None = None) -> DecisionModelCallResult:
        self.calls.append((request, run_id))
        if self._error is not None:
            raise self._error
        if self._result is None:
            raise AssertionError('результат guard не задан')
        return self._result


def _response(choice: Any, confidence: Any) -> Any:
    return SimpleNamespace(choices={FORK_ADVISOR_QUESTION_ID: SimpleNamespace(choice=choice, confidence=confidence)})


def _ok(choice: Any = PROPOSE_FORK_LABEL, confidence: Any = 0.9) -> DecisionModelCallResult:
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK, response=_response(choice, confidence), backend='typesafe'
    )


@pytest.mark.parametrize('config', [_config(enabled=False, fork_enabled=False), _config(fork_enabled=False)])
async def test_disabled_flags_do_not_call_classifier(config: DecisionModelsConfig) -> None:
    """Выключенный мастер или подфлаг — ноль вызовов и no_fork."""
    guard = _Guard(result=_ok())
    advisor = ForkAdvisor(guard=guard, config=config)

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.reason == 'disabled'
    assert guard.calls == []


async def test_short_answer_or_missing_request_skips_classifier() -> None:
    """Короткий ответ/пустой запрос дают no_fork без вызова guard'а."""
    guard = _Guard(result=_ok())
    advisor = ForkAdvisor(guard=guard, config=_config())

    short = await advisor.advise(run_id='r1', user_request='Запрос', final_answer='мало')
    empty = await advisor.advise(run_id='r2', user_request=' ', final_answer=_LONG_ANSWER)

    assert short.advice is ForkAdvice.NO_FORK
    assert empty.advice is ForkAdvice.NO_FORK
    assert short.reason == 'insufficient_context'
    assert guard.calls == []


async def test_confident_propose_and_speculative_choices() -> None:
    """Порог включительный; уверенный speculative остаётся авто-запуском при флаге."""
    # Arrange
    guard = _Guard(result=_ok(choice=SPECULATIVE_AUTO_FORK_LABEL, confidence=0.75))
    advisor = ForkAdvisor(guard=guard, config=_config(min_confidence=0.75))

    # Act
    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    # Assert
    assert decision.advice is ForkAdvice.SPECULATIVE_AUTO_FORK
    assert decision.confidence == pytest.approx(0.75)
    assert decision.fallback is False
    assert decision.backend == 'typesafe'
    assert guard.calls[0][1] == 'r1'


async def test_speculative_downgrades_to_propose_when_auto_flag_off() -> None:
    """При выключенном auto-запуске совет понижается до propose_fork."""
    guard = _Guard(result=_ok(choice=SPECULATIVE_AUTO_FORK_LABEL, confidence=0.95))
    advisor = ForkAdvisor(guard=guard, config=_config(speculative=False))

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.PROPOSE_FORK
    assert decision.reason == 'speculative_disabled'
    assert decision.fallback is False


async def test_low_confidence_gives_no_fork() -> None:
    """Уверенность ниже порога не запускает ветвление."""
    guard = _Guard(result=_ok(choice=PROPOSE_FORK_LABEL, confidence=0.74))
    advisor = ForkAdvisor(guard=guard, config=_config(min_confidence=0.75))

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.fallback is True
    assert decision.reason == 'low_confidence'


async def test_explicit_no_fork_is_valid_decision() -> None:
    """Явный no_fork классификатора не считается fallback."""
    guard = _Guard(result=_ok(choice=NO_FORK_LABEL, confidence=0.9))
    advisor = ForkAdvisor(guard=guard, config=_config())

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.fallback is False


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
async def test_non_ok_status_falls_back_to_no_fork(status: DecisionModelCallStatus) -> None:
    """Любой не-OK статус guard'а — no_fork без побочных эффектов."""
    guard = _Guard(result=DecisionModelCallResult(status=status, backend='typesafe', error_type='ModelError'))
    advisor = ForkAdvisor(guard=guard, config=_config())

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.fallback is True
    assert decision.reason == 'decision_model_unavailable'
    assert decision.error_type == 'ModelError'


async def test_inactive_or_missing_guard_and_exception_fall_back() -> None:
    """Неактивный/отсутствующий guard и исключение дают no_fork."""
    inactive = await ForkAdvisor(guard=_Guard(active=False, result=_ok()), config=_config()).advise(
        run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER
    )
    missing = await ForkAdvisor(guard=None, config=_config()).advise(
        run_id='r2', user_request='Запрос', final_answer=_LONG_ANSWER
    )
    guard = _Guard(error=RuntimeError('boom'))
    errored = await ForkAdvisor(guard=guard, config=_config()).advise(
        run_id='r3', user_request='Запрос', final_answer=_LONG_ANSWER
    )

    assert inactive.advice is ForkAdvice.NO_FORK
    assert inactive.fallback is True
    assert missing.advice is ForkAdvice.NO_FORK
    assert missing.reason == 'decision_model_unavailable'
    assert errored.advice is ForkAdvice.NO_FORK
    assert errored.reason == 'classifier_exception'
    assert errored.error_type == 'RuntimeError'


@pytest.mark.parametrize(
    'response',
    [
        None,
        SimpleNamespace(choices=None),
        SimpleNamespace(choices={}),
        SimpleNamespace(choices={FORK_ADVISOR_QUESTION_ID: None}),
        SimpleNamespace(choices={FORK_ADVISOR_QUESTION_ID: SimpleNamespace(choice=123, confidence=0.9)}),
    ],
)
async def test_missing_or_malformed_answer_falls_back(response: Any) -> None:
    """Пустой или кривой ответ классификатора — no_fork."""
    guard = _Guard(
        result=DecisionModelCallResult(status=DecisionModelCallStatus.OK, response=response, backend='typesafe')
    )
    advisor = ForkAdvisor(guard=guard, config=_config())

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.fallback is True
    assert decision.reason == 'invalid_answer'


@pytest.mark.parametrize('confidence', [None, True, '0.9', math.nan, math.inf, -0.1, 1.1])
async def test_invalid_confidence_falls_back(confidence: Any) -> None:
    """NaN/bool/строка/вне [0,1] — невалидный ответ."""
    guard = _Guard(result=_ok(choice=PROPOSE_FORK_LABEL, confidence=confidence))
    advisor = ForkAdvisor(guard=guard, config=_config())

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.fallback is True


async def test_unknown_choice_falls_back() -> None:
    """Метка вне labels не становится советом."""
    guard = _Guard(result=_ok(choice='unknown', confidence=0.99))
    advisor = ForkAdvisor(guard=guard, config=_config())

    decision = await advisor.advise(run_id='r1', user_request='Запрос', final_answer=_LONG_ANSWER)

    assert decision.advice is ForkAdvice.NO_FORK
    assert decision.reason == 'unknown_choice'


async def test_state_contains_only_truncated_texts() -> None:
    """В state только два обрезанных текста с маркерами, без хвоста секрета."""
    guard = _Guard(result=_ok(choice=PROPOSE_FORK_LABEL, confidence=0.9))
    advisor = ForkAdvisor(guard=guard, config=_config())
    secret_tail = 'СЕКРЕТ-ПОСЛЕ-ОБРЕЗКИ'  # noqa: S105 - тестовый маркер
    request = 'а' * FORK_ADVISOR_REQUEST_MAX_CHARS + secret_tail
    answer = 'б' * FORK_ADVISOR_ANSWER_MAX_CHARS + secret_tail

    await advisor.advise(run_id='r1', user_request=request, final_answer=answer)

    classifier_request, _run_id = guard.calls[0]
    state = classifier_request['state']
    assert isinstance(state, dict)
    assert set(state) == {'user_request', 'final_answer'}
    assert str(state['user_request']).endswith(FORK_TRUNCATION_MARKER)
    assert str(state['final_answer']).endswith(FORK_TRUNCATION_MARKER)
    assert secret_tail not in str(state)
    question = classifier_request['questions'][FORK_ADVISOR_QUESTION_ID]
    assert isinstance(question, Choice)
    assert set(question.criteria) == {NO_FORK_LABEL, PROPOSE_FORK_LABEL, SPECULATIVE_AUTO_FORK_LABEL}


async def test_logs_structural_without_text() -> None:
    """Логи решения и fallback не содержат текста запроса/ответа."""
    clear_log_context()
    buf, _logger = _capture_json_logs()
    guard = _Guard(result=_ok(choice=SPECULATIVE_AUTO_FORK_LABEL, confidence=0.91))
    advisor = ForkAdvisor(guard=guard, config=_config())
    request = 'секретный пользовательский запрос'
    answer = _LONG_ANSWER + ' приватный хвост ответа'

    await advisor.advise(run_id='r1', user_request=request, final_answer=answer)
    records = [item for item in _parse_json_lines(buf) if item.get('code') == 'fork_advisor_decision']
    assert len(records) == 1
    record = records[0]
    assert request not in str(record)
    assert 'приватный хвост' not in str(record)
    assert record['run_id'] == 'r1'
    assert record['outcome'] == 'speculative_auto_fork'
    assert record['confidence'] == pytest.approx(0.91)
    assert record['backend'] == 'typesafe'
    assert 'duration_ms' in record

    clear_log_context()
    buf, _logger = _capture_json_logs()
    failing = ForkAdvisor(
        guard=_Guard(result=DecisionModelCallResult(status=DecisionModelCallStatus.TIMEOUT)), config=_config()
    )
    await failing.advise(run_id='r2', user_request=request, final_answer=answer)
    fallback = [item for item in _parse_json_lines(buf) if item.get('code') == 'fork_advisor_fallback']
    assert len(fallback) == 1
    assert fallback[0]['run_id'] == 'r2'
    assert fallback[0]['status'] == 'timeout'
    assert request not in str(fallback[0])
