-- TTL ссылки на разговор: 24 часа доступа с возможностью продления.
--
-- `expires_at` отделяет «истекла» от «отозвана»: истёкшая ссылка показывает
-- пользователю «Ссылка недействительна», отозванная и неизвестная — единый
-- отказ. Существующие строки получают окно от времени создания.

ALTER TABLE app.conversation_shares
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;

UPDATE app.conversation_shares
SET expires_at = created_at + INTERVAL '24 hours'
WHERE expires_at IS NULL;

ALTER TABLE app.conversation_shares
    ALTER COLUMN expires_at SET DEFAULT (NOW() + INTERVAL '24 hours');

ALTER TABLE app.conversation_shares
    ALTER COLUMN expires_at SET NOT NULL;

-- Просроченные активные ссылки: extension и диагностика.
CREATE INDEX IF NOT EXISTS conversation_shares_expiry_idx
    ON app.conversation_shares (expires_at)
    WHERE revoked_at IS NULL;

COMMENT ON COLUMN app.conversation_shares.expires_at IS
    'Конец окна доступа (24 часа); продление сдвигает вперёд от NOW().';
