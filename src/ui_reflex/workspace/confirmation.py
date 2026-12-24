"""Единое подтверждающее слово разрушающих действий UI.

Слово проверяет обработчик состояния до вызова прикладного use case; оно не
передаётся в БД и не является серверным секретом. Регистр и пробелы по краям
не различаются, чтобы «удалить» и «УДАЛИТЬ» вели себя одинаково во всех формах.
"""

from __future__ import annotations

__all__ = ['CONFIRM_WORD', 'is_confirm_word', 'is_confirmed_form', 'normalize_confirm_word']

CONFIRM_WORD = 'УДАЛИТЬ'


def normalize_confirm_word(raw: object) -> str:
    """Привести ввод пользователя к каноническому виду."""
    return str(raw or '').strip().upper()


def is_confirm_word(raw: object) -> bool:
    """Совпадает ли введённое слово с подтверждающим без учёта регистра."""
    return normalize_confirm_word(raw) == CONFIRM_WORD


def is_confirmed_form(form_data: dict[str, str] | None) -> bool:
    """Проверить поле `confirm` формы разрушающего действия."""
    return is_confirm_word((form_data or {}).get('confirm'))
