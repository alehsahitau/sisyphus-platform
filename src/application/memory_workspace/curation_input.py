"""Оценка бюджета и урезание окна входа куратора памяти."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.memory_workspace.dto import MemoryCurationMessage

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from src.application.memory_workspace.dto import (
        CuratorRequest,
        MemoryUserEdit,
    )

__all__ = [
    'CurationInput',
    'conversation_chars',
    'edits_chars',
    'truncate_messages',
]


@dataclass(frozen=True, slots=True)
class CurationInput:
    """Собранное окно входа и связанные с ним цели фиксации."""

    request: CuratorRequest
    base_files: dict[str, str]
    base_revision: int | None
    watermark_created_at: datetime | None
    watermark_run_id: str | None
    inbox_ids: tuple[UUID, ...]
    has_input: bool


def edits_chars(edits: Sequence[MemoryUserEdit]) -> int:
    """Оценить размер описания пользовательских правок для бюджета входа."""
    total = 0
    for edit in edits:
        total += 64 + sum(len(path) for path in (*edit.added, *edit.modified, *edit.deleted))
    return total


def _message_chars(message: MemoryCurationMessage) -> int:
    """Оценить размер сообщения с рамочной разметкой."""
    return len(message.content) + 32


def conversation_chars(messages: Sequence[MemoryCurationMessage]) -> int:
    """Оценить размер блока одного разговора."""
    return 64 + sum(_message_chars(message) for message in messages)


def truncate_messages(
    messages: Sequence[MemoryCurationMessage],
    budget: int,
) -> tuple[MemoryCurationMessage, ...]:
    """Урезать сообщения по символьному бюджету, сохраняя порядок."""
    remaining = max(0, budget)
    truncated: list[MemoryCurationMessage] = []
    for message in messages:
        cost = _message_chars(message)
        if cost <= remaining:
            truncated.append(message)
            remaining -= cost
            continue
        available = max(0, remaining - 32)
        if available > 0:
            truncated.append(
                MemoryCurationMessage(
                    run_id=message.run_id,
                    role=message.role,
                    content=message.content[:available],
                    metadata=dict(message.metadata),
                )
            )
        break
    return tuple(truncated)
