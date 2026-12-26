"""Доменные режимы AdaptiveAutonomy: значения, парсинг и приоритеты."""

from __future__ import annotations

import pytest

from src.domain.autonomy import (
    AUTONOMY_MODES,
    AutonomyMode,
    AutonomyOutcome,
    AutonomyPriority,
    parse_autonomy_mode,
)


def test_modes_outcomes_and_priorities_have_stable_values() -> None:
    """Строковые значения — контракт конфига/БД и не переименовываются."""
    assert [mode.value for mode in AUTONOMY_MODES] == ['manual', 'high', 'unattended']
    assert [item.value for item in AutonomyOutcome] == ['ask_user', 'silent_execute']
    assert [item.value for item in AutonomyPriority] == ['p0', 'non_p0']


def test_parse_mode_accepts_enum_and_trimmed_case_insensitive_text() -> None:
    """Режим из UI/env нормализуется без учёта регистра и пробелов."""
    assert parse_autonomy_mode(AutonomyMode.HIGH) is AutonomyMode.HIGH
    assert parse_autonomy_mode('  UNATTENDED ') is AutonomyMode.UNATTENDED
    assert parse_autonomy_mode('manual') is AutonomyMode.MANUAL


@pytest.mark.parametrize('raw', ['', 'auto', 'p0', 'unattended-plus', 'medium'])
def test_parse_mode_rejects_unknown_value(raw: str) -> None:
    """Неизвестный режим — ошибка, а не молчаливый fallback."""
    with pytest.raises(ValueError, match='Неизвестный режим автономии'):
        parse_autonomy_mode(raw)
