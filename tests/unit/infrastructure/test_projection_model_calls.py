"""Счётчик вызовов модели: потоковый ответ с auto-id считается один раз."""

from __future__ import annotations

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from src.infrastructure.agent_runtime.projection import _ProjectionAccumulator


def test_streaming_chunks_with_generated_ids_count_one_model_call() -> None:
    """Несколько чанков и снимок одного ответа — один вызов модели."""
    # Arrange
    accumulator = _ProjectionAccumulator()

    # Act
    accumulator.events_for('messages', AIMessageChunk(content='Го', id='lc_chunk_1'))
    accumulator.events_for('messages', AIMessageChunk(content='тово', id='lc_chunk_2'))
    accumulator.events_for('values', {'messages': [AIMessage(content='Готово', id='lc_snapshot')]})

    # Assert
    assert accumulator.model_call_count == 1


def test_streaming_values_with_changing_text_and_generated_ids_counts_once() -> None:
    """Растущий текст снимка с разными `lc_<uuid>` не раздувает счётчик."""
    # Arrange
    accumulator = _ProjectionAccumulator()

    # Act
    accumulator.events_for('values', {'messages': [AIMessage(content='Го', id='lc_1')]})
    accumulator.events_for('values', {'messages': [AIMessage(content='Готово', id='lc_2')]})

    # Assert
    assert accumulator.model_call_count == 1


def test_two_model_calls_separated_by_tool_message_count_two() -> None:
    """Новый ответ после результата инструмента — отдельный вызов модели."""
    # Arrange
    accumulator = _ProjectionAccumulator()
    first = AIMessage(content='Первый', id='lc_first')
    tool = ToolMessage(content='ok', tool_call_id='call-1', name='web_search')
    second = AIMessage(content='Второй', id='lc_second')

    # Act
    accumulator.events_for('values', {'messages': [first]})
    accumulator.events_for('values', {'messages': [first, tool, second]})

    # Assert
    assert accumulator.model_call_count == 2
