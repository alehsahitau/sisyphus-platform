-- Текст очереди — PII: после терминала запуска он больше не нужен, история
-- хода уже лежит в `app.messages`. Строка остаётся для аудита доставки.

ALTER TABLE app.run_messages ADD COLUMN IF NOT EXISTS redacted_at TIMESTAMPTZ;

COMMENT ON COLUMN app.run_messages.redacted_at IS
    'Когда текст заменён на [redacted] при терминале запуска; NULL — текст ещё актуален.';

-- Retention удаляет только строки с прошедшей redaction: частичный индекс
-- меньше и не мешает вставкам активной очереди.
CREATE INDEX IF NOT EXISTS run_messages_redacted_idx
    ON app.run_messages (redacted_at)
    WHERE redacted_at IS NOT NULL;
