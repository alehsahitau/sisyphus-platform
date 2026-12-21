"""Единый SQL redaction текста очереди запуска (`app.run_messages`).

Терминальный запуск сохраняет метаданные доставки, но не текст: `content`
становится `[redacted]`, `redacted_at` фиксируется один раз. Один источник
условия и присваиваний не даёт финалу, transition и reconcile разойтись.
"""

from __future__ import annotations

#: Чем заменяется текст сообщения очереди после терминала запуска.
REDACTED_CONTENT = '[redacted]'

#: Redaction очереди терминального запуска; параметры: `(REDACTED_CONTENT, now, run_id)`.
REDACT_TERMINAL_MESSAGES_SQL = """
UPDATE app.run_messages
   SET state = CASE WHEN state = 'queued' THEN 'cancelled' ELSE state END,
       content = %s,
       redacted_at = COALESCE(redacted_at, %s)
 WHERE run_id = %s
   AND (state = 'queued' OR redacted_at IS NULL)
"""

#: Redaction очереди набора терминальных запусков; параметры: `(REDACTED_CONTENT, now, run_ids)`.
REDACT_TERMINAL_MESSAGES_MANY_SQL = """
UPDATE app.run_messages
   SET state = CASE WHEN state = 'queued' THEN 'cancelled' ELSE state END,
       content = %s,
       redacted_at = COALESCE(redacted_at, %s)
 WHERE run_id = ANY(%s)
   AND (state = 'queued' OR redacted_at IS NULL)
"""

#: Redaction текста без смены статуса; параметры: `(REDACTED_CONTENT, now, run_id)`.
REDACT_MESSAGES_SQL = """
UPDATE app.run_messages
   SET content = %s,
       redacted_at = COALESCE(redacted_at, %s)
 WHERE run_id = %s
   AND (state = 'queued' OR redacted_at IS NULL)
"""

#: Перевод остатка очереди в `cancelled`; параметр: `run_id`.
CANCEL_QUEUED_MESSAGES_SQL = """
UPDATE app.run_messages
   SET state = 'cancelled'
 WHERE run_id = %s AND state = 'queued'
"""

__all__ = [
    'CANCEL_QUEUED_MESSAGES_SQL',
    'REDACTED_CONTENT',
    'REDACT_MESSAGES_SQL',
    'REDACT_TERMINAL_MESSAGES_MANY_SQL',
    'REDACT_TERMINAL_MESSAGES_SQL',
]
