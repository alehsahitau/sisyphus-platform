"""Извлечение финального текста из состояния графа агента."""

from __future__ import annotations

from typing import Any

__all__ = ['EMPTY_RESULT_MESSAGE', 'extract_text']

#: Ответ по умолчанию, если последнее сообщение не содержит текста.
EMPTY_RESULT_MESSAGE = 'Саб-агент не вернул текстового результата.'


def extract_text(state: Any, *, empty_message: str | None = None) -> str:
    """Извлечь текст последнего сообщения из состояния графа."""
    fallback = EMPTY_RESULT_MESSAGE if empty_message is None else empty_message
    messages = state.get('messages') if isinstance(state, dict) else None
    if not messages:
        return fallback

    content = getattr(messages[-1], 'content', '')
    if isinstance(content, str):
        return content or fallback

    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get('type') == 'text':
            text = block.get('text', '')
            if text:
                parts.append(str(text))
    return '\n'.join(parts) or fallback
