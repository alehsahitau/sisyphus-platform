-- ============================================================================
-- Мягкое удаление разговора: `app.conversations.deleted_at`.
--
-- Пользователь убирает чат из истории сразу, но содержимое остаётся на своей
-- стороне неделю: это окно для восстановления по запросу в поддержку и для
-- разбора инцидентов. Запись скрыта из всех пользовательских чтений
-- (`deleted_at IS NULL`), а через 7 дней maintenance физически удаляет
-- сообщения, запуски, журнал и состояние графа.
--
-- Отдельный tombstone `app.deleted_conversations` остаётся как точка отзыва:
-- без него запоздалая запись из старой вкладки создала бы разговор заново.
-- ============================================================================

ALTER TABLE app.conversations ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS conversations_user_active_idx
    ON app.conversations (user_id, updated_at DESC)
    WHERE deleted_at IS NULL;

COMMENT ON COLUMN app.conversations.deleted_at IS
    'Мягкое удаление владельцем: запись скрыта из чтений, содержимое живёт до purge (7 дней).';
