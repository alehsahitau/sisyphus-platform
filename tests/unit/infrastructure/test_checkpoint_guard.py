"""Guard primitive string channels перед записью checkpoint в JSONB."""

from __future__ import annotations

import pytest

from src.agent_core.persistence import CheckpointStateError, validate_checkpoint_channel_values


def test_normal_text_is_allowed() -> None:
    """Обычный текст, перевод строки и табуляция не блокируются."""
    validate_checkpoint_channel_values({'jump_to': 'model\nnext\tstep'})


def test_nul_in_primitive_string_is_rejected() -> None:
    """NUL не хранится в JSONB: ошибка должна быть до записи в БД."""
    with pytest.raises(CheckpointStateError, match='jump_to'):
        validate_checkpoint_channel_values({'jump_to': 'a\x00b'})


def test_control_character_in_primitive_string_is_rejected() -> None:
    """Управляющий символ в строковом канале — подозрительное состояние."""
    with pytest.raises(CheckpointStateError, match='jump_to'):
        validate_checkpoint_channel_values({'jump_to': 'a\x01b'})


def test_non_string_values_are_left_to_serializer() -> None:
    """Объекты и контейнеры проверяет JsonPlusSerializer, а не этот guard."""
    validate_checkpoint_channel_values({'messages': [{'role': 'user'}], 'branch': None})
