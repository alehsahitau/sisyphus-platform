-- Индексы под чтение истории разговора и purge мягко удалённых чатов.
--
-- `runs_user_conversation_idx` начинается с `user_id`, поэтому запрос по
-- одному `conversation_id` с сортировкой по `created_at` не может им
-- воспользоваться и уходит в Seq Scan + Sort.
CREATE INDEX IF NOT EXISTS runs_conversation_created_idx
    ON app.runs (conversation_id, created_at DESC);

-- `conversations_user_active_idx` частичный (`deleted_at IS NULL`) и не
-- обслуживает retention-выборку по `deleted_at IS NOT NULL ... ORDER BY
-- deleted_at`; частичный индекс по deleted_at закрывает именно её.
CREATE INDEX IF NOT EXISTS conversations_deleted_at_idx
    ON app.conversations (deleted_at)
    WHERE deleted_at IS NOT NULL;
