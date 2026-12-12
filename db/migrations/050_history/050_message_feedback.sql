-- Оценки ответов ассистента: лайк/дизлайк на каждый запуск.
--
-- Одна оценка на пару `(conversation_id, run_id)`: у запуска ровно один
-- финальный ответ. Снятие оценки удаляет строку, поэтому CHECK допускает
-- только `1` и `-1`. Оценка не меняет ответ и профиль данных; это сигнал
-- предпочтений пользователя для последующего анализа.

CREATE TABLE IF NOT EXISTS app.message_feedback (
    conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    rating SMALLINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (conversation_id, run_id),
    CONSTRAINT message_feedback_rating_check CHECK (rating IN (-1, 1))
);

-- Предпочтения пользователя: выборки по владельцу от новых к старым.
CREATE INDEX IF NOT EXISTS message_feedback_user_idx
    ON app.message_feedback (user_id, updated_at DESC);

COMMENT ON TABLE app.message_feedback IS
    'Лайк/дизлайк ответа ассистента; одна оценка на run, снятие удаляет строку.';
