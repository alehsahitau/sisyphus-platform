"""Границы Secret Vault: минимальная длина значения и доля раскрытия подсказки."""

from __future__ import annotations

import pytest

from src.domain.secrets_vault import (
    DISPLAY_HINT_MASK,
    MIN_DISPLAY_HINT_SECRET_LEN,
    MIN_SECRET_VALUE_CHARS,
    SecretVaultValidationError,
    normalize_secret_value,
    secret_display_hint,
)

_LENGTHS = [1, 3, 4, 11, 12, 15, 20]
_ALPHABET = 'abcdefghijklmnopqrstuvwxyz'


def _value(length: int) -> str:
    """Собрать строку заданной длины из разных символов без повторов подряд."""
    return (_ALPHABET * ((length // len(_ALPHABET)) + 1))[:length]


def test_minimum_secret_length_is_explicit_contract() -> None:
    """Порог длины не ниже 12 символов и согласован с порогом подсказки."""
    assert MIN_SECRET_VALUE_CHARS == 12
    assert MIN_DISPLAY_HINT_SECRET_LEN >= MIN_SECRET_VALUE_CHARS


@pytest.mark.parametrize('length', _LENGTHS)
def test_secret_value_length_boundary(length: int) -> None:
    """Короткие значения до 11 символов отвергаются, от 12 — принимаются."""
    value = _value(length)

    if length < MIN_SECRET_VALUE_CHARS:
        with pytest.raises(SecretVaultValidationError):
            normalize_secret_value(value)
    else:
        assert normalize_secret_value(value) == value


@pytest.mark.parametrize('length', _LENGTHS)
def test_display_hint_reveals_bounded_fraction(length: int) -> None:
    """Подсказка коротких значений — `***`, длинных раскрывает не больше четверти."""
    value = _value(length)
    hint = secret_display_hint(value)

    assert len(hint) <= 12
    assert value not in hint
    if length < MIN_DISPLAY_HINT_SECRET_LEN:
        assert hint == DISPLAY_HINT_MASK
    else:
        revealed = len(hint) - len('...')
        assert revealed > 0
        assert revealed * 4 <= length
