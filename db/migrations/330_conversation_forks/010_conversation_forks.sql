-- Ветка разговора: ссылка на исходный разговор и запуск плюс нормализованный
-- снимок сообщений до финального ответа. В app.messages не копируем, потому что
-- там глобально уникальны message_id и пара (run_id, role).

CREATE TABLE IF NOT EXISTS app.conversation_forks (
    conversation_id TEXT PRIMARY KEY REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    source_conversation_id TEXT NOT NULL,
    source_run_id TEXT NOT NULL,
    source_title TEXT NOT NULL DEFAULT '',
    source_excerpt TEXT NOT NULL DEFAULT '',
    context_messages JSONB NOT NULL DEFAULT '[]'::jsonb,
    idempotency_key TEXT,
    run_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT conversation_forks_context_messages_array_check
        CHECK (jsonb_typeof(context_messages) = 'array')
);

CREATE UNIQUE INDEX IF NOT EXISTS conversation_forks_source_idempotency_uniq
    ON app.conversation_forks (source_conversation_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
