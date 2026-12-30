"""Строки истории сообщений для состояния ленты.

`MessageRecord.metadata.origin` и `citations` переносятся в строку только
проверенными значениями; тела текстовых вложений скрываются в безопасные
метаданные, остальная metadata в UI-состояние не попадает.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.chat_attachments import split_prompt_and_attachments
from src.application.conversations.visibility import SYSTEM_ORIGIN_METADATA_KEY, is_system_origin_metadata

if TYPE_CHECKING:
    from src.application.conversations.dto import MessageRecord

__all__ = ['history_message_row']


def history_message_row(record: MessageRecord, *, rating: str = '0') -> dict[str, Any]:
    """Собрать строку сообщения `ChatView.messages` из сохранённой записи."""
    text = record.content
    attached_files: list[dict[str, str]] = []
    if record.role == 'user':
        text, attached_files = split_prompt_and_attachments(record.content)
    row: dict[str, Any] = {
        'role': record.role,
        'text': text,
        'caveat': record.caveat,
        'run_id': record.run_id,
        'rating': rating,
    }
    if attached_files:
        row['attached_files'] = attached_files
    metadata = getattr(record, 'metadata', None)
    if record.role == 'assistant' and is_system_origin_metadata(metadata):
        origin = metadata.get(SYSTEM_ORIGIN_METADATA_KEY) if isinstance(metadata, dict) else None
        if isinstance(origin, str) and origin:
            row['origin'] = origin
    citations = getattr(record, 'citations', None)
    if citations:
        row['citations'] = [citation.to_metadata() for citation in citations]
    return row
