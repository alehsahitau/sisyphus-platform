-- ============================================================================
-- Auth lifecycle: optional email, disable flag и одноразовые reset-токены.
--
-- `app.users.email`      — необязательный адрес для восстановления доступа.
--                          Уникальность регистронезависимая: `A@x` и `a@x` —
--                          один ящик, поэтому уникален `LOWER(email)`.
-- `app.users.disabled_at` — аккаунт выключен оператором. Сессии отзываются в
--                          той же транзакции, что и запись флага, а вход и
--                          `resolve` отклоняют disabled-пользователя.
-- `app.password_reset_tokens` — одноразовый токен восстановления. В БД лежит
--                          только SHA-256: дамп не даёт переиспользовать
--                          ссылку из письма. TTL и `used_at` проверяются при
--                          consume, прежние неиспользованные токены гасятся
--                          при выдаче нового.
--
-- Миграция идёт отдельным доменом после `190_runs_resume_count`: порядок
-- файлов глобальный, вклинивание в применённый домен отклоняется.
-- ============================================================================

ALTER TABLE app.users ADD COLUMN IF NOT EXISTS email TEXT;

ALTER TABLE app.users ADD COLUMN IF NOT EXISTS disabled_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS users_email_uniq
    ON app.users (LOWER(email))
    WHERE email IS NOT NULL;

CREATE TABLE IF NOT EXISTS app.password_reset_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    CONSTRAINT prt_expiry_check CHECK (expires_at > created_at)
);

CREATE INDEX IF NOT EXISTS prt_user_idx
    ON app.password_reset_tokens (user_id, expires_at DESC);

CREATE INDEX IF NOT EXISTS prt_expiry_idx
    ON app.password_reset_tokens (expires_at)
    WHERE used_at IS NULL;

COMMENT ON TABLE app.password_reset_tokens IS
    'Одноразовые токены восстановления: SHA-256 токена из письма, TTL и used_at; каскад от users.';
