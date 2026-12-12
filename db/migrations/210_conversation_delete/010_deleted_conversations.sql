-- ============================================================================
-- Tombstone удалённого разговора: `app.deleted_conversations`.
--
-- Пользовательское удаление чата — жёсткое: содержимое (`messages`, `runs`,
-- состояние графа) исчезает, а строка здесь остаётся как точка отзыва.
-- Без неё удаление неотличимо от «разговора никогда не было», и запись
-- истории, пришедшая из устаревшей вкладки или из финализации запуска,
-- создаёт чат заново (`upsert` — это INSERT ... ON CONFLICT DO UPDATE, после
-- физического удаления конфликта нет).
--
-- Хранятся только идентификаторы: `user_id` нужен для ACL-классификации
-- отказа, `deleted_at` — для срока жизни. Текста сообщений и заголовка здесь
-- нет, поэтому строка не восстанавливает удалённое содержимое.
--
-- FK на `app.conversations` намеренно отсутствует: tombstone переживает
-- удаление родителя, иначе он исчезал бы ровно в тот момент, когда нужен.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.deleted_conversations (
    conversation_id TEXT PRIMARY KEY,
    user_id         TEXT NOT NULL,
    deleted_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Purge идёт по сроку, а чтение tombstone — по паре владельца и разговора.
CREATE INDEX IF NOT EXISTS deleted_conversations_deleted_at_idx
    ON app.deleted_conversations (deleted_at);

CREATE INDEX IF NOT EXISTS deleted_conversations_user_idx
    ON app.deleted_conversations (user_id, deleted_at DESC);

COMMENT ON TABLE app.deleted_conversations IS
    'Точка отзыва удалённого разговора: блокирует пересоздание чата и приём хода.';
COMMENT ON COLUMN app.deleted_conversations.deleted_at IS
    'Время удаления; строка живёт 30 дней и затем вычищается maintenance.';
