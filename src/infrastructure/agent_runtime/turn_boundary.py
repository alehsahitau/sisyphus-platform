"""Определение границы текущего хода запуска в снимке `messages` checkpoint."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.agent_core.prompts import isolate_user_request

__all__ = [
    'TURN_MARKER_PREFIX',
    'current_run_start_index',
    'turn_marker_id',
]

#: Префикс серверного id стартового сообщения хода (переживает resume/steer).
TURN_MARKER_PREFIX = 'sisyphus:turn:'


def _message_type(message: Any) -> str:
    """Тип сообщения LangChain/совместимого объекта."""
    return str(getattr(message, 'type', None) or '')


def _is_human_message(message: Any) -> bool:
    """Является ли сообщение пользовательским ходом."""
    return _message_type(message) in {'human', 'HumanMessage'}


def _is_final_ai_message(message: Any) -> bool:
    """Завершённый ответ ассистента: AI-сообщение без вызова инструментов."""
    return _message_type(message) in {'ai', 'AIMessage'} and not getattr(message, 'tool_calls', None)


def _message_text(message: Any) -> str:
    """Текст сообщения (строка или текстовые блоки) для сверки prompt."""
    content = getattr(message, 'content', '')
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get('type') in {None, 'text'}:
                parts.append(str(block.get('text', '')))
        return ''.join(parts)
    return ''


def turn_marker_id(run_id: str) -> str:
    """Вернуть серверный id стартового сообщения хода запуска (пусто без `run_id`)."""
    value = str(run_id or '').strip()
    return f'{TURN_MARKER_PREFIX}{value}' if value else ''


def _message_has_wrapped_turn_prompt(message: Any, wrapped_prompt: str) -> bool:
    """Содержит ли сообщение серверную обёртку исходного хода запуска."""
    text = _message_text(message)
    return text == wrapped_prompt or text.endswith(f'\n\n{wrapped_prompt}')


def _message_matches_turn_prompt(message: Any, turn_prompt: str) -> bool:
    """Совпадает ли текст сообщения с исходным ходом запуска (raw или обёрнутым)."""
    text = _message_text(message)
    if text == turn_prompt or text == turn_prompt.strip():
        return True
    return _message_has_wrapped_turn_prompt(message, isolate_user_request(turn_prompt))


def current_run_start_index(  # noqa: C901, PLR0912 - явный порядок приоритета границ хода
    messages: Sequence[Any],
    *,
    run_prompt: str = '',
    turn_prompt: str = '',
    turn_marker: str = '',
) -> int:
    """Индекс первого сообщения текущего запуска в снимке `messages`.

    Границы в порядке силы:
        1. серверный маркер `HumanMessage.id` (`sisyphus:turn:<run_id>`),
           который переживает checkpoint-resume, HITL и steer без опоры на
           текст или наличие финального AI;
        2. собранный executor prompt (`run_prompt`) нового хода;
        3. исходный prompt запуска из `app.run_inputs` (`turn_prompt`) для
           старых checkpoint без маркера;
        4. legacy-эвристика «финальный AI + следующий Human»: последний
           завершённый ответ ассистента отделяет прошлый ход.
    """
    if turn_marker:
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and getattr(message, 'id', None) == turn_marker:
                return index
    if run_prompt:
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and _message_text(message) == run_prompt:
                return index
    if turn_prompt:
        wrapped = isolate_user_request(turn_prompt)
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and _message_has_wrapped_turn_prompt(message, wrapped):
                return index
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and _message_matches_turn_prompt(message, turn_prompt):
                return index
    start = 0
    for index, message in enumerate(messages[:-1]):
        if _is_final_ai_message(message) and _is_human_message(messages[index + 1]):
            start = index + 1
    return start
