"""Публичный API трейсинга: удалённые legacy-входы не возвращаются."""

from __future__ import annotations

import src.agent_core.agent_tracing as tracing
from src.agent_core.agent_tracing import masking


def test_removed_public_tracing_entries_are_absent() -> None:
    """`suppressed_tracing` и legacy masking-API удалены из `__all__` и модулей."""
    removed = {
        'suppressed_tracing',
        'MaskingSpanProcessor',
        'attach_masking_processor',
        'mask_span_in_place',
    }

    assert removed.isdisjoint(tracing.__all__)
    for name in removed:
        assert not hasattr(tracing, name), name
    for name in ('MaskingSpanProcessor', 'attach_masking_processor', 'mask_span_in_place'):
        assert not hasattr(masking, name), name


def test_public_tracing_all_names_are_importable() -> None:
    """Каждое имя `__all__` разрешается в атрибут пакета."""
    missing = [name for name in tracing.__all__ if not hasattr(tracing, name)]

    assert missing == []
