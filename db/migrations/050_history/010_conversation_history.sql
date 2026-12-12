-- История разговоров и сообщений (этап S6 / Q8).
--
-- Зачем отдельные таблицы:
--   * `app.run_events` — транспорт доставки (дельты, статусы, карточки HITL).
--     Его можно чистить по retention, потому что текст ответа хранится здесь;
--   * `app.conversations`/`app.messages` — то, что пользователь видит в списке
--     чатов после перезагрузки. Владение (`user_id`) проверяется на сервере.
--
-- Идемпотентность: повторная доставка хода не создаёт второе сообщение —
-- уникальность `(run_id, role)`.
--
-- Retention: политика — 6 месяцев с последнего сообщения (как у чатов),
-- реализована в `maintenance.purge_inactive_conversations` (main_cron.sql).

CREATE TABLE IF NOT EXISTS app.conversations (
    conversation_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Список чатов пользователя: сортировка по свежести.
CREATE INDEX IF NOT EXISTS conversations_user_updated_idx
    ON app.conversations (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS app.messages (
    conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    seq BIGINT GENERATED ALWAYS AS IDENTITY,
    message_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (conversation_id, seq),
    CONSTRAINT messages_role_check CHECK (role IN ('user', 'assistant')),
    CONSTRAINT messages_run_role_uniq UNIQUE (run_id, role),
    CONSTRAINT messages_message_id_uniq UNIQUE (message_id)
);

-- PK `(conversation_id, seq)` уже покрывает чтение страницы в порядке появления;
-- отдельный индекс не нужен. DROP — для баз, где индекс успел появиться.
DROP INDEX IF EXISTS app.messages_conversation_seq_idx;
