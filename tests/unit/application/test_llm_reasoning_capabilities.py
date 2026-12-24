"""Общий allowlist уровней reasoning и проверка уровня по capability модели."""

from __future__ import annotations

import pytest

from src.application.llm.capabilities import (
    ALLOWED_REASONING_EFFORTS,
    capability_supports_level,
    normalize_reasoning_level,
    validate_reasoning_level,
)
from src.application.llm.dto import ModelCapability


@pytest.mark.parametrize('level', ['auto', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
def test_allowed_reasoning_efforts_accept_common_levels(level: str) -> None:
    """Нормализованный allowlist принимает общие уровни и сохраняет их."""
    assert validate_reasoning_level(level) == level
    assert level in ALLOWED_REASONING_EFFORTS


def test_validate_reasoning_level_normalizes_and_rejects_unknown() -> None:
    """Регистр и пробелы нормализуются, неизвестное значение отклоняется."""
    assert normalize_reasoning_level('  HIGH ') == 'high'
    assert normalize_reasoning_level('') == 'auto'
    assert normalize_reasoning_level(None) == 'auto'
    with pytest.raises(ValueError, match='Недопустимый уровень reasoning'):
        validate_reasoning_level('maximum')


def test_capability_supports_level_tri_state_and_levels() -> None:
    """Хелпер различает поддержанный, неподдержанный и неизвестный уровень."""
    capability = ModelCapability(
        reasoning_supported=True,
        reasoning_levels=('low', 'high'),
        reasoning_toggle=True,
    )
    unsupported = ModelCapability(reasoning_supported=False)
    unknown = ModelCapability()

    assert capability_supports_level(capability, 'auto') is True
    assert capability_supports_level(capability, 'high') is True
    assert capability_supports_level(capability, 'none') is True
    assert capability_supports_level(capability, 'medium') is False
    assert capability_supports_level(unsupported, 'high') is False
    assert capability_supports_level(unknown, 'high') is None
    assert capability_supports_level(None, 'high') is None
