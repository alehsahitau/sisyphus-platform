"""Детерминированная заметка pre-compaction memoryFlush."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.agents.middlewares.memory_flush import build_memory_flush_note


def test_build_memory_flush_note_collects_last_user_and_assistant_snippets_and_anchors() -> None:
    """Заметка берёт последние реальные сообщения, игнорирует сводки и добавляет якоря."""
    # Arrange
    messages = [
        HumanMessage(content='старый вопрос'),
        HumanMessage(content='предпочтение: remote', id='u1'),
        AIMessage(content='черновик с инструментами', tool_calls=[{'name': 'x', 'args': {}, 'id': 'c1'}]),
        HumanMessage(content='решение: SQL', id='u2'),
        AIMessage(content='готово', id='a2'),
        HumanMessage(
            content='сводка',
            additional_kwargs={'lc_source': 'summarization'},
        ),
        HumanMessage(content='вопрос грейдера', additional_kwargs={'lc_source': 'rubric_grader'}),
        ToolMessage(content='результат', tool_call_id='c1', name='x'),
    ]

    # Act
    note = build_memory_flush_note(messages, run_id='run-7', max_chars=1200)

    # Assert
    assert 'run=run-7' in note
    assert 'не факт памяти' in note
    assert 'предпочтение: remote' in note
    assert 'решение: SQL' in note
    assert 'готово' in note
    assert 'сводка' not in note
    assert 'вопрос грейдера' not in note
    assert 'черновик с инструментами' not in note
    assert 'результат' not in note


def test_build_memory_flush_note_is_deterministic_bounded_and_includes_anchors() -> None:
    """Повторный вызов стабилен, длина ограничена, структурные якоря входят в заметку."""
    # Arrange
    messages = [
        HumanMessage(
            content='proposal_id=550e8400-e29b-41d4-a716-446655440000 '
            '/memory/MEMORY.md https://example.com/a error_code: quota_exceeded ' + 'x' * 5000
        ),
    ]

    # Act
    first = build_memory_flush_note(messages, max_chars=600)
    second = build_memory_flush_note(messages, max_chars=600)

    # Assert
    assert first == second
    assert len(first) <= 600
    assert 'proposal_id=550e8400-e29b-41d4-a716-446655440000' in first
    assert '/memory/MEMORY.md' in first
    assert 'https://example.com/a' in first
    assert 'quota_exceeded' in first


def test_build_memory_flush_note_returns_empty_when_nothing_to_flush() -> None:
    """Без пользовательских/ассистентских выдержек и якорей flush не нужен."""
    assert build_memory_flush_note([]) == ''
    assert build_memory_flush_note([HumanMessage(content='   ')]) == ''
    assert build_memory_flush_note([ToolMessage(content='tool only', tool_call_id='c1')]) == ''
