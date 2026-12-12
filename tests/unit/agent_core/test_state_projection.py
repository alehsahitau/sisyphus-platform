"""Тесты нейтральных проекций состояния LangGraph."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.state_projection import (
    TodoItem,
    extract_latest_ai_text,
    extract_todos_from_state,
    normalize_todos,
)


def test_normalize_todos_accepts_dicts_objects_and_drops_empty() -> None:
    """Поддерживаются dict/TodoItem/атрибуты; пустой content отбрасывается."""
    raw = [
        {'content': '  Шаг 1 ', 'status': 'IN_PROGRESS', 'forId': 'm-1'},
        TodoItem(content='Шаг 2', status='completed'),
        SimpleNamespace(content='Шаг 3', status='pending', forId='m-3'),
        {'content': '   ', 'status': 'pending'},
    ]

    todos = normalize_todos(raw)

    assert [(item.content, item.status, item.for_id) for item in todos] == [
        ('Шаг 1', 'in_progress', 'm-1'),
        ('Шаг 2', 'completed', None),
        ('Шаг 3', 'pending', 'm-3'),
    ]


def test_extract_todos_from_values_and_updates() -> None:
    """`todos` извлекаются из values-снимка и из updates-словаря узлов."""
    values = {'todos': [{'content': 'a', 'status': 'pending'}]}
    updates = {'tools': {'todos': [{'content': 'b', 'status': 'completed'}]}}

    assert extract_todos_from_state(values) == [{'content': 'a', 'status': 'pending'}]
    assert extract_todos_from_state(updates) == [{'content': 'b', 'status': 'completed'}]
    assert extract_todos_from_state({'messages': []}) is None
    assert extract_todos_from_state('not-a-mapping') is None


def test_extract_latest_ai_text_skips_tool_only_and_non_ai() -> None:
    """Финальный текст берётся только из последнего AIMessage с content."""
    tool_only = AIMessage(content='', tool_calls=[{'name': 'think', 'args': {}, 'id': 'c1'}])
    assert extract_latest_ai_text({'messages': [HumanMessage(content='q'), tool_only]}) is None

    assert extract_latest_ai_text({'messages': [AIMessage(content='готово')]}) == 'готово'
    assert extract_latest_ai_text({'messages': [ToolMessage(content='x', tool_call_id='c1')]}) is None
    assert extract_latest_ai_text({'messages': []}) is None
    assert extract_latest_ai_text(object()) is None


def test_todos_are_immutable_value_objects() -> None:
    """`TodoItem` — frozen dataclass: случайная мутация невозможна."""
    item = TodoItem(content='x')
    try:
        item.content = 'y'  # type: ignore[misc]
    except dataclasses.FrozenInstanceError:
        return
    raise AssertionError('TodoItem должен быть frozen')
