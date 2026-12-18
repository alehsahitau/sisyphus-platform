-- ============================================================================
-- CLI-токены: Bearer-credential вне браузера (этап 3).
--
-- Почему только хеш и префикс: сырой токен живёт в памяти запроса и
-- показывается пользователю один раз; dump БД не должен давать рабочий
-- credential. `token_prefix` нужен, чтобы пользователь отличал строки списка.
-- `expires_at NULL` — бессрочный токен: срок компенсируется отзывом владельцем,
-- удалением аккаунта и retention; отдельного TTL по умолчанию нет.
-- Домен идёт после `243`: вклинивание перед уже применённой миграцией
-- отклоняет ledger.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.api_tokens (
    token_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    CONSTRAINT api_tokens_name_check CHECK (char_length(name) BETWEEN 1 AND 60),
    CONSTRAINT api_tokens_hash_check CHECK (char_length(token_hash) = 64),
    CONSTRAINT api_tokens_prefix_check CHECK (char_length(token_prefix) = 8),
    CONSTRAINT api_tokens_expiry_check CHECK (expires_at IS NULL OR expires_at > created_at)
);

-- Единственная точка поиска при проверке Bearer: хеш уникален.
CREATE UNIQUE INDEX IF NOT EXISTS api_tokens_hash_uniq
    ON app.api_tokens (token_hash);

-- Список владельца: новые первыми, без сортировки всей таблицы.
CREATE INDEX IF NOT EXISTS api_tokens_user_idx
    ON app.api_tokens (user_id, created_at DESC);

-- Retention одним предикатом: `COALESCE` берёт более позднюю границу (отзыв
-- после истечения не укорачивает хранение), активный бессрочный токен даёт
-- NULL и под очистку не попадает.
CREATE INDEX IF NOT EXISTS api_tokens_purge_idx
    ON app.api_tokens ((COALESCE(revoked_at, expires_at)));

COMMENT ON TABLE app.api_tokens IS
    'CLI-токены: хранится только SHA-256 предъявляемого токена и его префикс; сырое значение не сохраняется.';
COMMENT ON COLUMN app.api_tokens.token_id IS
    'Непрозрачный идентификатор строки для отзыва и списка (`tok_<uuid4hex>`).';
COMMENT ON COLUMN app.api_tokens.token_hash IS
    'SHA-256 токена (64 hex): единственная форма хранения credential.';
COMMENT ON COLUMN app.api_tokens.token_prefix IS
    'Первые 8 символов токена: узнаваемость строки в списке без раскрытия секрета.';
COMMENT ON COLUMN app.api_tokens.last_used_at IS
    'Последнее подтверждённое использование; обновляется не чаще 5 секунд.';
COMMENT ON COLUMN app.api_tokens.expires_at IS
    'Срок действия; NULL — бессрочный до отзыва владельцем или удаления аккаунта.';
COMMENT ON COLUMN app.api_tokens.revoked_at IS
    'Момент отзыва; NULL — токен активен.';
