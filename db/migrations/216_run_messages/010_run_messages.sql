-- Очередь сообщений запуска: пользователь пишет, пока агент работает.
-- Строка живёт до доставки в граф; текст — PII, удаляется вместе с запуском.

ALTER TABLE app.runs ADD COLUMN IF NOT EXISTS steer_requested_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS app.run_messages (
    message_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    content TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    idempotency_key TEXT,
    seq BIGINT GENERATED ALWAYS AS IDENTITY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delivered_at TIMESTAMPTZ,
    CONSTRAINT run_messages_state_check CHECK (state IN ('queued', 'delivered', 'cancelled')),
    CONSTRAINT run_messages_content_check CHECK (length(content) > 0),
    CONSTRAINT run_messages_idempotency_uniq UNIQUE (run_id, idempotency_key)
);

-- Очередь читается по запуску в порядке поступления; частичный индекс держит
-- только то, что ещё не доставлено.
CREATE INDEX IF NOT EXISTS run_messages_pending_idx
    ON app.run_messages (run_id, seq)
    WHERE state = 'queued';
CREATE INDEX IF NOT EXISTS run_messages_user_idx ON app.run_messages (user_id);

-- Один run больше не ограничен одним ходом пользователя: очередь добавляет
-- сообщения в тот же запуск. Ответ ассистента по-прежнему один на запуск.
ALTER TABLE app.messages DROP CONSTRAINT IF EXISTS messages_run_role_uniq;
CREATE UNIQUE INDEX IF NOT EXISTS messages_run_assistant_uniq
    ON app.messages (run_id)
    WHERE role = 'assistant';
CREATE INDEX IF NOT EXISTS messages_run_role_idx ON app.messages (run_id, role);

COMMENT ON TABLE app.run_messages IS
    'Очередь сообщений пользователя внутри активного запуска (PII).';
