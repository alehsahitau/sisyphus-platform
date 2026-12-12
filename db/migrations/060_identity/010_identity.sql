-- ============================================================================
-- Basic multi-user identity: users + opaque server-side sessions.
--
-- `app.users`     — учётная запись с scrypt-хешем пароля; внутренний `user_id`
--                   остаётся стабильным ключом владения (runs, proposals).
-- `app.sessions`  — хеш opaque-token из cookie, TTL и отзыв. Токен в БД не
--                   хранится: при утечке дампа нельзя переиспользовать cookie.
--
-- Это базовый локальный auth-контур, не production OIDC. Пароли и сессии
-- удаляются каскадом вместе с пользователем; PII в логи не пишется.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.users (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user',
    onboarding_status TEXT NOT NULL DEFAULT 'registered',
    password_hash TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT users_username_lower_check CHECK (username = LOWER(username)),
    CONSTRAINT users_role_check CHECK (role IN ('user', 'admin')),
    CONSTRAINT users_onboarding_check CHECK (
        onboarding_status IN ('registered', 'onboarded', 'skipped')
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS users_username_uniq
    ON app.users (username);

COMMENT ON TABLE app.users IS
    'Учётные записи (PII): scrypt-хеш пароля, стабильный user_id для владения данными.';

CREATE TABLE IF NOT EXISTS app.sessions (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    CONSTRAINT sessions_expiry_check CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS sessions_user_idx
    ON app.sessions (user_id, expires_at DESC);

CREATE INDEX IF NOT EXISTS sessions_expiry_idx
    ON app.sessions (expires_at)
    WHERE revoked_at IS NULL;

COMMENT ON TABLE app.sessions IS
    'Opaque-сессии: хранится только SHA-256 токена из cookie; TTL и revoke.';
