-- ============================================================================
-- Durable tombstone удаления аккаунта и карта тредов для позднего sweep.
--
-- Зачем отдельные таблицы:
--   * `app.deleted_users` фиксирует точку отзыва в той же транзакции, что и
--     удаление прикладных данных. Приём нового запуска проверяет tombstone
--     под тем же advisory lock по `user_id`, поэтому accept, прочитавший
--     отсутствие tombstone до commit удаления, не может вставить run после
--     `DELETE app.runs`.
--   * `app.deleted_user_threads` хранит thread_id разговоров и запусков на
--     момент удаления. Worker не может писать графовые строки после отзыва,
--     но запоздалые строки убирает идемпотентный sweep: LangGraph живёт вне
--     `app.*` и не имеет FK на `app.users`.
--
-- Обе таблицы намеренно переживают удаление: повторная очистка и защита от
-- повторной регистрации должны работать без восстановления аккаунта.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.deleted_users (
    user_id TEXT PRIMARY KEY,
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE app.deleted_users IS
    'Durable tombstone: точка отзыва аккаунта, после которой новые run/строки запрещены.';

CREATE TABLE IF NOT EXISTS app.deleted_user_threads (
    user_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    PRIMARY KEY (user_id, thread_id)
);

COMMENT ON TABLE app.deleted_user_threads IS
    'Thread-ids удалённых пользователей для идемпотентного sweep графовых строк.';
