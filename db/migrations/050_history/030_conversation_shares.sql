-- Ссылки на read-only просмотр разговора.
--
-- Токен — capability: в БД лежит только SHA-256, поэтому дамп не даёт рабочих
-- ссылок. `snapshot_seq` фиксирует срез сообщений на момент создания ссылки:
-- продолжение разговора не меняет то, что видит получатель.
--
-- Отзыв выставляет `revoked_at` и не удаляет строку (аудит). Удаление разговора
-- или пользователя каскадно убирает ссылки.

CREATE TABLE IF NOT EXISTS app.conversation_shares (
    share_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    owner_user_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    snapshot_seq BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ,
    CONSTRAINT conversation_shares_snapshot_check CHECK (snapshot_seq >= 0)
);

-- Активные ссылки разговора: отзыв и список.
CREATE INDEX IF NOT EXISTS conversation_shares_conversation_idx
    ON app.conversation_shares (conversation_id, created_at DESC)
    WHERE revoked_at IS NULL;

COMMENT ON TABLE app.conversation_shares IS
    'Read-only ссылки на разговор: SHA-256 токена, замороженный snapshot_seq, отзыв.';
COMMENT ON COLUMN app.conversation_shares.snapshot_seq IS
    'Последний seq сообщения, доступного по ссылке; новые ходы не видны.';
