"""BranchAdjudicator: reverse-порядок, порог, ошибки, приватность state и логи."""

from __future__ import annotations

import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from langchain_core.decisions import Choice

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallResult, DecisionModelCallStatus
from src.domain.speculative_fork import (
    FORK_ADJUDICATION_ANSWER_MAX_CHARS,
    FORK_TRUNCATION_MARKER,
    AdjudicationOutcome,
)
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.fork_adjudicator import (
    ANSWER_A_LABEL,
    ANSWER_B_LABEL,
    FORK_ADJUDICATION_QUESTION_ID,
    TIE_LABEL,
    BranchAdjudicator,
)
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest


def _config(*, enabled: bool = True, fork_enabled: bool = True, threshold: float = 0.7) -> DecisionModelsConfig:
    return DecisionModelsConfig(
        enabled=enabled,
        base_url='http://127.0.0.1:8080',
        fork_advisor_enabled=fork_enabled,
        speculative_fork_enabled=fork_enabled,
        speculative_fork_adjudication_min_confidence=threshold,
    )


class _Guard:
    def __init__(self, results: list[DecisionModelCallResult | Exception]) -> None:
        self._results = list(results)
        self.calls: list[tuple[ClassifierRequest, str | None]] = []

    def is_active(self) -> bool:
        return True

    async def classify(self, request: ClassifierRequest, *, run_id: str | None = None) -> DecisionModelCallResult:
        self.calls.append((request, run_id))
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _ok(choice: Any, confidence: Any = 0.9, *, backend: str = 'typesafe') -> DecisionModelCallResult:
    response = SimpleNamespace(
        choices={FORK_ADJUDICATION_QUESTION_ID: SimpleNamespace(choice=choice, confidence=confidence)}
    )
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=response,  # ty: ignore[invalid-argument-type] - тестовый SimpleNamespace
        backend=backend,
    )


async def test_reverse_calls_swap_answers_and_pick_consistent_winner() -> None:
    """Прямой `a` и обратный `b` согласны на ветке 0 несмотря на перевёрнутый порядок."""
    guard = _Guard([_ok(ANSWER_A_LABEL, 0.9), _ok(ANSWER_B_LABEL, 0.8)])
    adjudicator = BranchAdjudicator(guard=guard, config=_config(threshold=0.7))

    result = await adjudicator.adjudicate(group_id='g1', first_answer='Первый ответ', second_answer='Второй ответ')

    assert result.outcome is AdjudicationOutcome.WINNER
    assert result.winner_index == 0
    assert result.confidence == pytest.approx(0.8)
    assert result.reverse_consistent is True
    assert len(guard.calls) == 2
    assert [item[1] for item in guard.calls] == ['g1', 'g1']
    normal_state, reverse_state = (item[0]['state'] for item in guard.calls)
    assert normal_state == {'answer_a': 'Первый ответ', 'answer_b': 'Второй ответ'}
    assert reverse_state == {'answer_a': 'Второй ответ', 'answer_b': 'Первый ответ'}


async def test_explicit_tie_and_disagreement_give_tie() -> None:
    """Явный tie и расхождение порядка дают ничью без победителя."""
    tie = await BranchAdjudicator(
        guard=_Guard([_ok(TIE_LABEL, 0.95), _ok(TIE_LABEL, 0.95)]),
        config=_config(),
    ).adjudicate(group_id='g1', first_answer='A', second_answer='B')
    disagree = await BranchAdjudicator(
        guard=_Guard([_ok(ANSWER_A_LABEL, 0.9), _ok(ANSWER_A_LABEL, 0.9)]),
        config=_config(),
    ).adjudicate(group_id='g2', first_answer='A', second_answer='B')

    assert tie.outcome is AdjudicationOutcome.TIE
    assert tie.winner_index is None
    assert tie.reason == 'explicit_tie'
    assert disagree.outcome is AdjudicationOutcome.TIE
    assert disagree.reason == 'reverse_disagreement'


async def test_low_confidence_tie_uses_config_threshold() -> None:
    """Один вызов ниже порога — ничья, а не победа."""
    result = await BranchAdjudicator(
        guard=_Guard([_ok(ANSWER_A_LABEL, 0.69), _ok(ANSWER_B_LABEL, 0.9)]),
        config=_config(threshold=0.7),
    ).adjudicate(group_id='g1', first_answer='A', second_answer='B')

    assert result.outcome is AdjudicationOutcome.TIE
    assert result.reason == 'low_confidence'


@pytest.mark.parametrize(
    'failure',
    [
        DecisionModelCallResult(status=DecisionModelCallStatus.TIMEOUT, backend='typesafe', error_type='Timeout'),
        DecisionModelCallResult(status=DecisionModelCallStatus.KILLED, backend='typesafe'),
        DecisionModelCallResult(status=DecisionModelCallStatus.BUDGET_EXHAUSTED, backend='typesafe'),
        RuntimeError('boom'),
    ],
)
async def test_call_failure_gives_error_without_winner(failure: Any) -> None:
    """Не-OK статус/исключение любого вызова — техническая ошибка, не победитель."""
    first = failure
    second = _ok(ANSWER_B_LABEL, 0.9) if not isinstance(failure, Exception) else failure
    result = await BranchAdjudicator(
        guard=_Guard([first, second]),
        config=_config(),
    ).adjudicate(group_id='g1', first_answer='A', second_answer='B')

    assert result.outcome is AdjudicationOutcome.ERROR
    assert result.winner_index is None
    assert result.error_type


async def test_invalid_answer_and_nan_give_error() -> None:
    """Невалидный ответ/NaN — техническая ошибка без выбора победителя."""
    nan_result = await BranchAdjudicator(
        guard=_Guard([_ok(ANSWER_A_LABEL, math.nan), _ok(ANSWER_B_LABEL, 0.9)]),
        config=_config(),
    ).adjudicate(group_id='g1', first_answer='A', second_answer='B')
    unknown = await BranchAdjudicator(
        guard=_Guard([_ok('c', 0.9), _ok(ANSWER_B_LABEL, 0.9)]),
        config=_config(),
    ).adjudicate(group_id='g2', first_answer='A', second_answer='B')

    assert nan_result.outcome is AdjudicationOutcome.ERROR
    assert unknown.outcome is AdjudicationOutcome.ERROR


async def test_disabled_indicators_and_inactive_guard_do_not_call() -> None:
    """Выключенные флаги/нет guard'а — ошибка без вызовов классификатора."""
    guard = _Guard([_ok(ANSWER_A_LABEL)])
    disabled = await BranchAdjudicator(guard=guard, config=_config(enabled=False, fork_enabled=False)).adjudicate(
        group_id='g1', first_answer='A', second_answer='B'
    )
    no_fork = await BranchAdjudicator(
        guard=_Guard([_ok(ANSWER_A_LABEL)]), config=_config(fork_enabled=False)
    ).adjudicate(group_id='g2', first_answer='A', second_answer='B')
    missing = await BranchAdjudicator(guard=None, config=_config()).adjudicate(
        group_id='g3', first_answer='A', second_answer='B'
    )

    assert disabled.outcome is AdjudicationOutcome.ERROR
    assert no_fork.outcome is AdjudicationOutcome.ERROR
    assert missing.outcome is AdjudicationOutcome.ERROR
    assert missing.reason == 'decision_model_unavailable'
    assert guard.calls == []


async def test_state_is_truncated_and_question_has_three_labels() -> None:
    """State содержит только два обрезанных ответа; вопрос `Choice` с a/b/tie."""
    guard = _Guard([_ok(ANSWER_A_LABEL, 0.9), _ok(ANSWER_B_LABEL, 0.9)])
    adjudicator = BranchAdjudicator(guard=guard, config=_config())
    secret_tail = 'ПРИВАТНЫЙ-ХВОСТ'  # noqa: S105 - тестовый маркер
    first = 'а' * FORK_ADJUDICATION_ANSWER_MAX_CHARS + secret_tail
    second = 'б' * FORK_ADJUDICATION_ANSWER_MAX_CHARS + secret_tail

    await adjudicator.adjudicate(group_id='g1', first_answer=first, second_answer=second)

    classifier_request = guard.calls[0][0]
    state = classifier_request['state']
    assert isinstance(state, dict)
    assert set(state) == {'answer_a', 'answer_b'}
    assert str(state['answer_a']).endswith(FORK_TRUNCATION_MARKER)
    assert str(state['answer_b']).endswith(FORK_TRUNCATION_MARKER)
    assert secret_tail not in str(state)
    question = classifier_request['questions'][FORK_ADJUDICATION_QUESTION_ID]
    assert isinstance(question, Choice)
    assert set(question.criteria) == {ANSWER_A_LABEL, ANSWER_B_LABEL, TIE_LABEL}


async def test_logs_are_structural_and_have_no_answer_text() -> None:
    """Логи call/result не содержат текста ответов."""
    clear_log_context()
    buf, _logger = _capture_json_logs()
    guard = _Guard([_ok(ANSWER_A_LABEL, 0.9), _ok(ANSWER_B_LABEL, 0.85)])
    adjudicator = BranchAdjudicator(guard=guard, config=_config())

    await adjudicator.adjudicate(
        group_id='g1', first_answer='Секретный первый ответ', second_answer='Секретный второй ответ'
    )

    records = _parse_json_lines(buf)
    calls = [item for item in records if item.get('code') == 'fork_adjudication_call']
    results = [item for item in records if item.get('code') == 'fork_adjudication_result']
    assert len(calls) == 2
    assert [item['order'] for item in calls] == ['normal', 'reverse']
    assert len(results) == 1
    assert results[0]['run_id'] == 'g1'
    assert results[0]['outcome'] == 'winner'
    assert results[0]['winner_index'] == 0
    for record in [*calls, *results]:
        assert 'Секретный' not in str(record)
        assert 'ответ' not in str(record)
