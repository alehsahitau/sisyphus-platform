"""Контракт типов состояния для checkpoint LangGraph.

Проверяет то, что реально уходит в `langgraph.checkpoint_blobs` через
`JsonPlusSerializer`: поддерживаемые типы должны переживать round-trip, а
произвольный класс — падать до записи в БД.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel


class Color(Enum):
    """Enum, который middleware может положить в состояние."""

    RED = 'red'


class PydanticItem(BaseModel):
    """Pydantic-модель, поддерживаемая сериализатором."""

    name: str


@dataclass
class DataItem:
    """Dataclass, поддерживаемый сериализатором."""

    name: str


class Unsupported:
    """Произвольный класс без протокола сериализации."""


def test_supported_state_types_round_trip() -> None:
    """Типы из контракта AgentState/checkpointer переживают запись и чтение."""
    serializer = JsonPlusSerializer()
    values = [
        'text',
        1,
        1.5,
        True,
        None,
        [1, 'a', {'k': 'v'}],
        {'nested': {'when': datetime.now(tz=UTC)}},
        datetime.now(tz=UTC),
        uuid4(),
        Decimal('1.23'),
        {1, 2},
        b'\x00\x01',
        Color.RED,
        PydanticItem(name='x'),
        DataItem(name='x'),
        HumanMessage(content='hello'),
        AIMessage(content=[{'type': 'text', 'text': 'hi'}]),
    ]

    for value in values:
        encoding, blob = serializer.dumps_typed(value)
        loaded = serializer.loads_typed((encoding, blob))
        assert loaded == value


def test_custom_class_is_rejected_before_database_write() -> None:
    """Произвольный класс не должен доходить до JSONB/msgpack-записи."""
    serializer = JsonPlusSerializer()

    with pytest.raises(TypeError, match='not msgpack serializable'):
        serializer.dumps_typed(Unsupported())


def test_serializer_keeps_nul_without_database_round_trip() -> None:
    """Сериализатор хранит NUL; ограничение JSONB проверяется отдельно на БД."""
    serializer = JsonPlusSerializer()
    encoding, blob = serializer.dumps_typed('a\x00b')

    assert serializer.loads_typed((encoding, blob)) == 'a\x00b'
