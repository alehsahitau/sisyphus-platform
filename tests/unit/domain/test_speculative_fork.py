"""Чистые правила спекулятивных веток: советы, reverse-арбитраж и стратегии."""

from __future__ import annotations

import math

import pytest

from src.domain.speculative_fork import (
    FORK_ADVISOR_ANSWER_MAX_CHARS,
    MAX_SPECULATIVE_BRANCH_PROMPT_CHARS,
    AdjudicationChoice,
    AdjudicationOutcome,
    BranchAdjudication,
    BranchStrategy,
    ForkAdvice,
    ForkGroupKind,
    ForkGroupStatus,
    arbitrate_reverse,
    branch_strategy_prompt,
    downgrade_fork_advice,
    fork_truncate,
)


@pytest.mark.parametrize(
    ('raw', 'advisor', 'speculative', 'expected'),
    [
        (ForkAdvice.SPECULATIVE_AUTO_FORK, False, True, ForkAdvice.NO_FORK),
        (ForkAdvice.SPECULATIVE_AUTO_FORK, True, False, ForkAdvice.PROPOSE_FORK),
        (ForkAdvice.PROPOSE_FORK, True, False, ForkAdvice.PROPOSE_FORK),
        (ForkAdvice.NO_FORK, True, True, ForkAdvice.NO_FORK),
        (ForkAdvice.SPECULATIVE_AUTO_FORK, True, True, ForkAdvice.SPECULATIVE_AUTO_FORK),
    ],
)
def test_downgrade_fork_advice_respects_flags(raw, advisor, speculative, expected) -> None:
    """Выключенный слой даёт no_fork, выключенный авто-запуск понижает до propose."""
    assert downgrade_fork_advice(raw, fork_advisor_enabled=advisor, speculative_fork_enabled=speculative) is expected


def test_enums_match_storage_contract() -> None:
    """Значения StrEnum совпадают с CHECK-контрактами миграции."""
    assert [item.value for item in ForkGroupKind] == ['proposal', 'speculative']
    assert [item.value for item in BranchStrategy] == ['direct', 'alternative']
    assert ForkGroupStatus.TIED.value == 'tied'
    assert ForkAdvice.SPECULATIVE_AUTO_FORK.value == 'speculative_auto_fork'


def test_reverse_arbitration_requires_agreement_on_same_branch() -> None:
    """Прямой `a` и обратный `b` указывают на ветку 0; прямой `b`/обратный `a` — на 1."""
    first = arbitrate_reverse(
        AdjudicationChoice('a', 0.9),
        AdjudicationChoice('b', 0.85),
        min_confidence=0.7,
    )
    second = arbitrate_reverse(
        AdjudicationChoice('b', 0.8),
        AdjudicationChoice('a', 0.9),
        min_confidence=0.7,
    )

    assert first.outcome is AdjudicationOutcome.WINNER
    assert first.winner_index == 0
    assert first.confidence == pytest.approx(0.85)
    assert first.reverse_consistent is True
    assert second.outcome is AdjudicationOutcome.WINNER
    assert second.winner_index == 1
    assert second.reverse_consistent is True


def test_reverse_arbitration_threshold_is_inclusive() -> None:
    """Уверенность ровно на пороге достаточна для победы."""
    result = arbitrate_reverse(
        AdjudicationChoice('a', 0.7),
        AdjudicationChoice('b', 0.7),
        min_confidence=0.7,
    )

    assert result.outcome is AdjudicationOutcome.WINNER
    assert result.winner_index == 0


@pytest.mark.parametrize(
    ('normal', 'reverse', 'threshold', 'reason'),
    [
        (AdjudicationChoice('a', 0.9), AdjudicationChoice('a', 0.9), 0.7, 'reverse_disagreement'),
        (AdjudicationChoice('tie', 0.9), AdjudicationChoice('tie', 0.9), 0.7, 'explicit_tie'),
        (AdjudicationChoice('a', 0.9), AdjudicationChoice('tie', 0.9), 0.7, 'explicit_tie'),
        (AdjudicationChoice('a', 0.69), AdjudicationChoice('b', 0.9), 0.7, 'low_confidence'),
        (AdjudicationChoice('a', 0.9), AdjudicationChoice('b', 0.69), 0.7, 'low_confidence'),
        (AdjudicationChoice('c', 0.9), AdjudicationChoice('b', 0.9), 0.7, 'invalid_answer'),
        (AdjudicationChoice('a', math.nan), AdjudicationChoice('b', 0.9), 0.7, 'invalid_answer'),
        (AdjudicationChoice('a', math.inf), AdjudicationChoice('b', 0.9), 0.7, 'invalid_answer'),
        (AdjudicationChoice('a', 0.9), AdjudicationChoice('b', 1.1), 0.7, 'invalid_answer'),
        (AdjudicationChoice('a', 0.9), AdjudicationChoice('b', 0.9), 0.4, 'invalid_threshold'),
        (AdjudicationChoice('a', 0.9), AdjudicationChoice('b', 0.9), math.nan, 'invalid_threshold'),
    ],
)
def test_reverse_arbitration_doubts_give_tie(normal, reverse, threshold, reason) -> None:
    """Расхождение, явный tie, низкая уверенность и невалидные данные дают ничью."""
    result = arbitrate_reverse(normal, reverse, min_confidence=threshold)

    assert result.outcome is AdjudicationOutcome.TIE
    assert result.winner_index is None
    assert result.reason == reason
    assert result.reverse_consistent is False


def test_branch_adjudication_payload_has_no_text_fields() -> None:
    """Payload арбитража содержит только структурные поля."""
    winner = BranchAdjudication(
        outcome=AdjudicationOutcome.WINNER,
        winner_index=1,
        confidence=0.8,
        reason='reverse_consistent',
        reverse_consistent=True,
    )
    tie = BranchAdjudication(outcome=AdjudicationOutcome.TIE, reason='low_confidence')
    error = BranchAdjudication(
        outcome=AdjudicationOutcome.ERROR,
        reason='decision_model_unavailable',
        error_type='GuardInactive',
    )

    assert winner.to_payload() == {
        'outcome': 'winner',
        'winner_index': 1,
        'confidence': 0.8,
        'reason': 'reverse_consistent',
        'reverse_consistent': True,
    }
    assert tie.to_payload()['outcome'] == 'tie'
    assert 'winner_index' not in tie.to_payload()
    assert error.to_payload() == {
        'outcome': 'error',
        'reason': 'decision_model_unavailable',
        'error_type': 'GuardInactive',
    }


def test_branch_strategy_prompts_direct_and_alternative() -> None:
    """Direct сохраняет запрос, alternative добавляет нейтральную инструкцию."""
    direct = branch_strategy_prompt('  Сравни варианты  ', BranchStrategy.DIRECT)
    alternative = branch_strategy_prompt('Сравни варианты', 'alternative')

    assert direct == 'Сравни варианты'
    assert alternative.startswith('Сравни варианты')
    assert 'alternative interpretation' in alternative
    assert branch_strategy_prompt('   ', BranchStrategy.DIRECT) == ''


def test_branch_strategy_prompt_truncates_without_losing_instruction() -> None:
    """Длинный запрос обрезается до лимита, инструкция alternative сохраняется."""
    long_prompt = 'а' * (MAX_SPECULATIVE_BRANCH_PROMPT_CHARS + 500)
    alternative = branch_strategy_prompt(long_prompt, BranchStrategy.ALTERNATIVE)
    direct = branch_strategy_prompt(long_prompt, BranchStrategy.DIRECT)

    assert len(alternative) == MAX_SPECULATIVE_BRANCH_PROMPT_CHARS
    assert len(direct) == MAX_SPECULATIVE_BRANCH_PROMPT_CHARS
    assert 'alternative interpretation' in alternative


def test_invalid_strategy_rejected() -> None:
    """Неизвестная стратегия — ошибка, а не тихий direct."""
    with pytest.raises(ValueError, match='weird'):
        branch_strategy_prompt('запрос', 'weird')


def test_fork_truncate_marks_truncated_text() -> None:
    """Обрезка классификатора явно маркируется и не режет короткий текст."""
    short = fork_truncate('  короткий  ', 20)
    long = fork_truncate('я' * 30, 10)

    assert short == 'короткий'
    assert long.startswith('я' * 10)
    assert long.endswith('… [truncated]')
    assert len(short) <= 20
    assert FORK_ADVISOR_ANSWER_MAX_CHARS == 2000
