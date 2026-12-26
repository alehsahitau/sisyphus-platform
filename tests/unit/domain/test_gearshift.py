"""Домен CognitiveGearshift: пороги Score, автомат передач и детектор циклов."""

from __future__ import annotations

import math
from typing import Any, cast

import pytest

from src.agent_core.agents.middlewares.gearshift import _decide_shift, _gear_for_score
from src.domain.gearshift import (
    GEAR_ORDER,
    GEARSHIFT_PROMPT_MAX_CHARS,
    GEARSHIFT_TRUNCATION_MARKER,
    Gear,
    SemanticLoopDetector,
    append_signature,
    decide_gear_shift,
    gear_for_score,
    is_repeated_signature,
    next_gear,
    signature_digest,
    truncate_for_gearshift,
)


@pytest.mark.parametrize(
    ('score', 'expected'),
    [
        (0.0, Gear.LOW),
        (0.5, Gear.LOW),
        (0.51, Gear.STANDARD),
        (1.0, Gear.STANDARD),
        (1.49, Gear.STANDARD),
        (1.5, Gear.HIGH),
        (2.0, Gear.HIGH),
    ],
)
def test_gear_for_score_thresholds_are_inclusive(score: float, expected: Gear) -> None:
    """Порог `<= low` даёт low, `>= high` — high, середина — standard."""
    assert gear_for_score(score, low_threshold=0.5, high_threshold=1.5) is expected


@pytest.mark.parametrize('score', [math.nan, math.inf, -math.inf, -0.01, 2.01, True, '1', None])
def test_gear_for_score_rejects_invalid_score(score: Any) -> None:
    """NaN, бесконечность, bool, строка и выход за 0..2 отклоняются."""
    with pytest.raises(ValueError, match='score'):
        gear_for_score(score, low_threshold=0.5, high_threshold=1.5)


@pytest.mark.parametrize(
    ('low', 'high'),
    [(0.5, 0.5), (0.6, 0.5), (-0.1, 1.0), (0.5, 2.1), (math.nan, 1.0), (0.5, math.inf)],
)
def test_gear_for_score_rejects_invalid_thresholds(low: float, high: float) -> None:
    """Пороги обязаны быть конечными, в 0..2 и low < high."""
    with pytest.raises(ValueError, match=r'threshold|пороги|числом'):
        gear_for_score(1.0, low_threshold=low, high_threshold=high)


def test_gear_order_and_parse() -> None:
    """Ступени упорядочены low < standard < high и парсятся из строки."""
    assert GEAR_ORDER == (Gear.LOW, Gear.STANDARD, Gear.HIGH)
    assert [gear.order for gear in GEAR_ORDER] == [0, 1, 2]
    assert Gear.parse(' HIGH ') is Gear.HIGH
    with pytest.raises(ValueError, match='ступень'):
        Gear.parse('turbo')


def test_next_gear_moves_one_step_toward_target() -> None:
    """Передача меняется максимум на одну ступень."""
    assert next_gear(Gear.LOW, Gear.HIGH) is Gear.STANDARD
    assert next_gear(Gear.HIGH, Gear.LOW) is Gear.STANDARD
    assert next_gear(Gear.STANDARD, Gear.HIGH) is Gear.HIGH
    assert next_gear(Gear.STANDARD, Gear.LOW) is Gear.LOW
    assert next_gear(Gear.LOW, Gear.LOW) is Gear.LOW


def test_decide_gear_shift_rules_and_reasons() -> None:
    """Already, max_shifts, dwell и шаговый сдвиг возвращают явную причину."""
    already = decide_gear_shift(
        Gear.STANDARD,
        Gear.STANDARD,
        calls_since_shift=10,
        shifts_used=0,
        max_shifts=3,
        min_dwell_calls=2,
    )
    assert (already.gear, already.shifted, already.reason) == (Gear.STANDARD, False, 'already')

    limit = decide_gear_shift(
        Gear.LOW,
        Gear.HIGH,
        calls_since_shift=10,
        shifts_used=3,
        max_shifts=3,
        min_dwell_calls=2,
    )
    assert (limit.gear, limit.shifted, limit.reason) == (Gear.LOW, False, 'max_shifts')

    dwell = decide_gear_shift(
        Gear.LOW,
        Gear.HIGH,
        calls_since_shift=1,
        shifts_used=0,
        max_shifts=3,
        min_dwell_calls=2,
    )
    assert (dwell.gear, dwell.shifted, dwell.reason) == (Gear.LOW, False, 'dwell')

    upshift = decide_gear_shift(
        Gear.LOW,
        Gear.HIGH,
        calls_since_shift=2,
        shifts_used=0,
        max_shifts=3,
        min_dwell_calls=2,
    )
    assert (upshift.gear, upshift.shifted, upshift.reason) == (Gear.STANDARD, True, 'shift')

    downshift = decide_gear_shift(
        Gear.HIGH,
        Gear.LOW,
        calls_since_shift=2,
        shifts_used=1,
        max_shifts=3,
        min_dwell_calls=2,
    )
    assert (downshift.gear, downshift.shifted, downshift.reason) == (Gear.STANDARD, True, 'shift')


@pytest.mark.parametrize(
    'kwargs',
    [
        {'calls_since_shift': -1},
        {'shifts_used': -1},
        {'max_shifts': -1},
        {'min_dwell_calls': -2},
        {'calls_since_shift': True},
    ],
)
def test_decide_gear_shift_rejects_negative_or_bool_counters(kwargs: dict[str, object]) -> None:
    """Отрицательные/булевы счётчики — ошибка контракта, а не молчаливый сдвиг."""
    params: dict[str, object] = {
        'calls_since_shift': 2,
        'shifts_used': 0,
        'max_shifts': 3,
        'min_dwell_calls': 2,
        **kwargs,
    }
    with pytest.raises(ValueError, match='неотрицательным'):
        decide_gear_shift(Gear.LOW, Gear.HIGH, **cast('Any', params))


def test_signature_helpers_detect_repeats_and_bound_window() -> None:
    """Сигнатуры — хэши без текста; окно ограничено, повтор ловится по хвосту."""
    first = signature_digest('  Одинаковый   ОТВЕТ ')
    second = signature_digest('одинаковый ответ')
    other = signature_digest('другой ответ')
    assert first == second
    assert first != other
    assert len(first) == 64
    assert 'Одинаковый' not in first

    window = append_signature(append_signature((), first, window=3), second, window=3)
    window = append_signature(window, other, window=3)
    window = append_signature(window, other, window=3)
    assert len(window) <= 3
    assert is_repeated_signature(window, repeats=2) is True
    assert is_repeated_signature((first, other), repeats=2) is False
    assert is_repeated_signature((), repeats=2) is False
    with pytest.raises(ValueError, match='repeats'):
        is_repeated_signature((first,), repeats=0)


def test_semantic_loop_detector_window_and_validation() -> None:
    """Детектор хранит ограниченное окно и отклоняет некорректные границы."""
    detector = SemanticLoopDetector(repeats=2, window=4)
    sig = signature_digest('повтор')
    state = detector.record((), sig)
    assert detector.is_loop(state) is False
    state = detector.record(state, sig)
    assert detector.is_loop(state) is True
    with pytest.raises(ValueError, match='repeats'):
        SemanticLoopDetector(repeats=0, window=4)
    with pytest.raises(ValueError, match='window'):
        SemanticLoopDetector(repeats=3, window=2)


def test_truncate_for_gearshift_adds_marker_and_respects_limit() -> None:
    """Текст для классификатора обрезается до лимита с явным маркером."""
    short = '  короткий запрос  '
    assert truncate_for_gearshift(short, limit=100) == 'короткий запрос'
    limit = GEARSHIFT_PROMPT_MAX_CHARS
    long_text = 'а' * (limit + 50) + 'СЕКРЕТ'
    truncated = truncate_for_gearshift(long_text)
    assert truncated.endswith(GEARSHIFT_TRUNCATION_MARKER)
    assert len(truncated) == limit + len(GEARSHIFT_TRUNCATION_MARKER)
    assert 'СЕКРЕТ' not in truncated
    assert truncate_for_gearshift('text', limit=0) == ''


@pytest.mark.parametrize('score', [0.0, 0.4, 0.5, 0.9, 1.5, 1.9, 2.0])
def test_middleware_local_policy_matches_domain_mechanics(score: float) -> None:
    """Локальные помощники middleware совпадают с доменным автоматом передач."""
    target = gear_for_score(score, 0.5, 1.5)
    assert _gear_for_score(score, 0.5, 1.5) == target.value
    for current in Gear:
        for calls, used in ((0, 0), (2, 0), (5, 3)):
            domain = decide_gear_shift(
                current,
                target,
                calls_since_shift=calls,
                shifts_used=used,
                max_shifts=3,
                min_dwell_calls=2,
            )
            gear_value, shifted, reason = _decide_shift(
                current.value,
                target.value,
                calls_since_shift=calls,
                shifts_used=used,
                max_shifts=3,
                min_dwell_calls=2,
            )
            assert (gear_value, shifted, reason) == (
                domain.gear.value,
                domain.shifted,
                domain.reason,
            )
