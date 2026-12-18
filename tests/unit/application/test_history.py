"""Чистая функция заголовка разговора; persistence-сценарии — в integration."""

from __future__ import annotations

from src.application.conversations.history import conversation_title


def test_title_is_first_non_empty_line_and_truncated() -> None:
    """Заголовок берётся из первой непустой строки и обрезается."""
    assert conversation_title('\n\n  Разбери задачу  \nвторая строка') == 'Разбери задачу'
    assert len(conversation_title('я' * 200)) == 80
