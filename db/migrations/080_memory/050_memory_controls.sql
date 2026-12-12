-- ============================================================================
-- Пользовательские переключатели памяти.
--
-- read_paused  — не использовать память в pinned-контексте и search;
-- write_paused — не записывать новую память (propose/confirm/revise/episodic).
-- Удаление, отказ, unpin и Forget All остаются доступны: это управление, а не
-- запись новых знаний.
-- ============================================================================

ALTER TABLE app.memory_user_state
    ADD COLUMN IF NOT EXISTS read_paused BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS write_paused BOOLEAN NOT NULL DEFAULT FALSE;

-- Переключение read/write не является Forget All: epoch не двигаем, поэтому
-- колонка должна допускать NULL для пользователя без истории эпох.
ALTER TABLE app.memory_user_state
    ALTER COLUMN epoch_updated_at DROP NOT NULL;

COMMENT ON COLUMN app.memory_user_state.read_paused IS
    'Пользователь запретил использовать память в контексте/поиске.';
COMMENT ON COLUMN app.memory_user_state.write_paused IS
    'Пользователь запретил записывать новую память.';
