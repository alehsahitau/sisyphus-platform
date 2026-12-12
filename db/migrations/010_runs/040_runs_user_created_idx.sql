-- Индекс для `list_for_user` (`WHERE user_id ORDER BY created_at DESC`).
--
-- Существующий `runs_user_conversation_idx` начинается с `user_id`, но затем
-- содержит `conversation_id`, поэтому порядок по `created_at` требует сортировки
-- всех строк пользователя. Отдельный индекс закрывает «Сегодня» и историю.

CREATE INDEX IF NOT EXISTS runs_user_created_idx
    ON app.runs (user_id, created_at DESC);
