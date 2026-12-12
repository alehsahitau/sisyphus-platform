-- Единый индекс для retention сессий.
--
-- `maintenance.purge_expired_sessions` фильтрует только по `expires_at` и не
-- различает активные/отозванные сессии. Два частичных индекса
-- (`WHERE revoked_at IS NULL` и `WHERE revoked_at IS NOT NULL`) для такого
-- предиката неприменимы: PostgreSQL не может вывести условие индекса из запроса.
-- Оставляем один обычный индекс и удаляем частичные дубли.

DROP INDEX IF EXISTS app.sessions_expiry_idx;
DROP INDEX IF EXISTS app.sessions_revoked_expiry_idx;

CREATE INDEX IF NOT EXISTS sessions_expiry_idx
    ON app.sessions (expires_at);
