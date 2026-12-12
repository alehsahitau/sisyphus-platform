"""Нейтральные проекции состояния LangGraph (`todos`, финальный текст ассистента).

Модуль не знает ни про один UI-фреймворк: он превращает сырой снимок состояния
графа в простые структуры, пригодные для любого UI. Функции вынесены из UI-слоя,
чтобы адаптер событий мог их переиспользовать.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    'TodoItem',
    'extract_latest_ai_text',
    'extract_todos_from_state',
    'normalize_todos',
]


@dataclass(frozen=True, slots=True)
class TodoItem:
    """Нормализованный элемент списка задач из `state['todos']`.

    Attributes:
        content: Формулировка шага плана (`Todo['content']`).
        status: Статус шага (`'pending'`, `'in_progress'`, `'completed'`, `'failed'`).
        for_id: Опциональный идентификатор сообщения/шага UI для навигации по клику.
    """

    content: str
    status: str = 'pending'
    for_id: str | None = None


def normalize_todos(
    raw_todos: Sequence[Any] | None,
) -> tuple[TodoItem, ...]:
    """Нормализовать сырой список `state['todos']` в неизменяемый кортеж `TodoItem`.

    Поддерживает словари `Todo` (`{'content': ..., 'status': ...}`), объекты `TodoItem`
    и Pydantic-модели с атрибутами `content`/`status`. Элементы с пустым `content`
    отфильтровываются.

    Args:
        raw_todos: Последовательность элементов из `state.get('todos')`.

    Returns:
        Кортеж нормализованных `TodoItem`.
    """
    if not raw_todos:
        return ()

    items: list[TodoItem] = []
    for raw in raw_todos:
        if isinstance(raw, TodoItem):
            content = raw.content.strip()
            status = raw.status.strip().lower() or 'pending'
            for_id = raw.for_id
        elif isinstance(raw, Mapping):
            content = str(raw.get('content', '')).strip()
            status = str(raw.get('status', 'pending')).strip().lower() or 'pending'
            raw_for_id = raw.get('forId') or raw.get('for_id')
            for_id = str(raw_for_id).strip() if raw_for_id else None
        else:
            content = str(getattr(raw, 'content', '')).strip()
            status = str(getattr(raw, 'status', 'pending')).strip().lower() or 'pending'
            raw_for_id = getattr(raw, 'for_id', None) or getattr(raw, 'forId', None)
            for_id = str(raw_for_id).strip() if raw_for_id else None

        if content:
            items.append(TodoItem(content=content, status=status, for_id=for_id))

    return tuple(items)


def extract_todos_from_state(state: Mapping[str, Any] | Any) -> list[dict[str, Any]] | None:
    """Извлечь список `todos` из снимка состояния графа.

    Args:
        state: Снимок состояния LangGraph (`stream_mode='values'`) либо словарь
            обновлений узлов (`stream_mode='updates'`).

    Returns:
        Список словарей `todos`, если он присутствует в состоянии, иначе `None`.
    """
    if not isinstance(state, Mapping):
        return None

    direct_todos = state.get('todos')
    if isinstance(direct_todos, Sequence) and not isinstance(direct_todos, (str, bytes)):
        return [
            {'content': item.content, 'status': item.status, 'forId': item.for_id}
            if isinstance(item, TodoItem)
            else dict(item)
            for item in direct_todos
            if isinstance(item, (Mapping, TodoItem))
        ]

    # Поддержка альтернативного режима stream_mode='updates', где ключами верхнего уровня
    # выступают имена узлов графа (например, 'tools'), внутри которых лежит {'todos': [...]}.
    for node_payload in state.values():
        if isinstance(node_payload, Mapping) and 'todos' in node_payload:
            nested = node_payload.get('todos')
            if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
                return [dict(item) for item in nested if isinstance(item, Mapping)]
    return None


def extract_latest_ai_text(state: Mapping[str, Any] | Any) -> str | None:
    """Извлечь текст последнего финального ответа ассистента из `state['messages']`.

    Пропускает промежуточные AI-сообщения, содержащие только вызовы инструментов
    (`tool_calls` без текста), и возвращает текст последнего `AIMessage`.

    Args:
        state: Снимок состояния графа с ключом `'messages'`.

    Returns:
        Текст ответа модели либо `None`, если финальное сообщение ещё не получено.
    """
    if not isinstance(state, Mapping):
        return None
    messages = state.get('messages')
    if not isinstance(messages, Sequence) or not messages:
        return None

    last = messages[-1]
    msg_type = getattr(last, 'type', None)
    if msg_type is None and isinstance(last, Mapping):
        msg_type = last.get('type') or last.get('role')

    if msg_type not in {'ai', 'assistant'}:
        return None

    content = getattr(last, 'content', None) if not isinstance(last, Mapping) else last.get('content')
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = [
            str(block.get('text', '')) if isinstance(block, Mapping) else str(block)
            for block in content
            if not isinstance(block, Mapping) or block.get('type') in {None, 'text'}
        ]
        joined = ''.join(parts).strip()
        return joined or None
    return None
