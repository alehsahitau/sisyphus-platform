"""Строки истории сообщений для состояния ленты.

`MessageRecord.citations` переносится в строку только валидными проверенными
ссылками; остальная metadata в UI-состояние не попадает.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.application.conversations.dto import MessageRecord

__all__ = ['history_message_row']


def history_message_row(record: MessageRecord, *, rating: str = '0') -> dict[str, Any]:
    """Собрать строку сообщения `ChatView.messages` из сохранённой записи."""
    row: dict[str, Any] = {
        'role': record.role,
        'text': record.content,
        'caveat': record.caveat,
        'run_id': record.run_id,
        'rating': rating,
    }
    citations = getattr(record, 'citations', None)
    if citations:
        row['citations'] = [citation.to_metadata() for citation in citations]
    return row
