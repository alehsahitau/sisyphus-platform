"""Форма и пределы write-эндпоинтов `/api/v1`.

Значения, которые уже объявлены прикладным слоем, здесь только импортируются
(под именем wire-контракта): вторая копия предела разошлась бы с серверной
проверкой сценария, и HTTP-слой отклонял бы не то, что примет use case.
"""

from __future__ import annotations

from src.application.runs.queue import MAX_QUEUED_MESSAGE_CHARS as MAX_QUEUE_MESSAGE_CHARS
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.ui_reflex.api.limits import MAX_IDEMPOTENCY_KEY_CHARS

__all__ = [
    'MAX_DECISION_COMMENT_CHARS',
    'MAX_IDEMPOTENCY_KEY_CHARS',
    'MAX_QUEUE_MESSAGE_CHARS',
    'MAX_TURN_PROMPT_CHARS',
    'MAX_WRITE_FIELD_CHARS',
]

#: Предел текста решения HITL (комментарий к approve/reject).
MAX_DECISION_COMMENT_CHARS = 2_000

#: Предел коротких строковых полей тела: `model`, `agent`, `command`.
MAX_WRITE_FIELD_CHARS = 256
