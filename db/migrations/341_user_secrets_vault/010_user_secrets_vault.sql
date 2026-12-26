-- Secret Vault: зашифрованный конверт пользовательских секретов (AES-256-GCM).
-- Открытых значений в таблице нет; ciphertext/nonce/wrapped_dek не расшифровать
-- без KEK из окружения. Домен идёт после `340_memory_v1_drop` и до `342`.

CREATE TABLE IF NOT EXISTS app.user_secrets (
    secret_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('llm_provider', 'user_mcp', 'webhook', 'integration')),
    binding_key TEXT NOT NULL,
    display_hint TEXT NOT NULL CHECK (length(display_hint) <= 12),
    ciphertext BYTEA NOT NULL,
    nonce BYTEA NOT NULL,
    wrapped_dek BYTEA NOT NULL,
    kek_version SMALLINT NOT NULL CHECK (kek_version >= 1),
    allowed_hosts TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ
);

-- Один активный секрет на привязку; отозванная строка не блокирует новую.
CREATE UNIQUE INDEX IF NOT EXISTS user_secrets_active_binding_uniq
    ON app.user_secrets (user_id, scope, binding_key)
    WHERE revoked_at IS NULL;

-- Список владельца: новые и недавно изменённые первыми.
CREATE INDEX IF NOT EXISTS user_secrets_user_updated_idx
    ON app.user_secrets (user_id, updated_at DESC);

COMMENT ON TABLE app.user_secrets IS
    'Secret Vault: AES-256-GCM конверт секрета и метаданные без открытого значения; KEK хранится вне БД.';
COMMENT ON COLUMN app.user_secrets.secret_id IS
    'Непрозрачный идентификатор строки; входит в AAD вместе с владельцем, областью и привязкой.';
COMMENT ON COLUMN app.user_secrets.wrapped_dek IS
    'DEK, обёрнутый KEK версии kek_version: wrap_nonce (12 байт) || AES-GCM шифротекст DEK.';
COMMENT ON COLUMN app.user_secrets.allowed_hosts IS
    'Нормализованные хосты, которым разрешено получать секрет при egress.';
COMMENT ON COLUMN app.user_secrets.revoked_at IS
    'Момент отзыва; NULL — секрет активен и доступен владельцу для egress.';
