"""Read-модель разговора: согласованное открытие для CLI/TUI.

Снимок собирается одной транзакцией read-модели, поэтому метаданные, страница
истории, активный запуск и журнал описывают один и тот же момент времени.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.approvals.dto import Proposal
    from src.application.conversations.dto import ConversationForkView, ConversationRecord, MessageRecord
    from src.application.runs.dto import RunEventRecord, RunRecord

__all__ = ['ConversationSnapshot']


@dataclass(frozen=True, slots=True)
class ConversationSnapshot:
    """Согласованное открытие разговора.

    Attributes:
        conversation: Метаданные разговора (без `thread_id` наружу).
        messages: Последняя страница истории в порядке `seq`.
        has_more_messages: Есть ли сообщения старше отданной страницы.
        next_before_seq: Курсор более старой страницы либо `None`.
        message_seq: Последний `seq` разговора.
        active_run: Активный запуск (`accepted|running|awaiting_decision`).
        latest_run: Последний запуск в любом статусе.
        events: События активного запуска после `after_seq`.
        next_seq: Курсор продолжения журнала.
        pending_proposals: `pending`-предложения активного запуска.
        queue_count: Сколько сообщений ждёт доставки в активном запуске.
        fork: Сводка ветки, если разговор создан ветвлением.
    """

    conversation: ConversationRecord
    messages: tuple[MessageRecord, ...]
    has_more_messages: bool
    next_before_seq: int | None
    message_seq: int
    active_run: RunRecord | None
    latest_run: RunRecord | None
    events: tuple[RunEventRecord, ...]
    next_seq: int
    pending_proposals: tuple[Proposal, ...]
    queue_count: int
    fork: ConversationForkView | None = None
