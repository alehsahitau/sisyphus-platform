-- HITL: «Принять с правками».
-- Итоговый текст пользователя хранится в решении отдельно от `app.proposals.after_text`:
-- исходное предложение остаётся неизменным для проверки по хэшу после возобновления.

ALTER TABLE app.decisions
    ADD COLUMN IF NOT EXISTS edited_after_text TEXT NOT NULL DEFAULT '';

ALTER TABLE app.decisions
    DROP CONSTRAINT IF EXISTS decisions_edited_after_text_check;
ALTER TABLE app.decisions
    ADD CONSTRAINT decisions_edited_after_text_check
    CHECK (decision = 'approve' OR edited_after_text = '');

COMMENT ON COLUMN app.decisions.edited_after_text IS
    'Итоговый текст при approve с правкой; пусто — approve без правки.';
