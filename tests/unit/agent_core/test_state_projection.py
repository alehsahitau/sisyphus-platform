"""Тесты нейтральных проекций состояния LangGraph."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.state_projection import (
    extract_latest_ai_text,
    extract_todos_from_state,
)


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
