-- ============================================================================
-- Durable worker (этап S3, после журнала операций и durable HITL).
--
-- `app.run_inputs` — входной ход запуска. Отдельная таблица (а не колонка в
--   `app.runs`), потому что текст содержит PII: у неё собственный жизненный цикл.
--   Строка удаляется worker'ом после терминального статуса, а также каскадом
--   вместе с запуском; в `app.run_events` по-прежнему никакого текста хода.
--
-- `app.runs.resume_payload` — решения HITL, которые worker должен передать в
--   `Command(resume=...)`. Заполняется при возврате `awaiting_decision → accepted`;
--   очищается после терминального статуса. Без него решение, принятое после
--   рестарта процесса, потерялось бы.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.run_inputs (
    run_id TEXT PRIMARY KEY REFERENCES app.runs (run_id) ON DELETE CASCADE,
    prompt TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT run_inputs_prompt_check CHECK (length(prompt) > 0)
);

-- Retention: вместе с запуском (каскад) и с неактивным тредом.
COMMENT ON TABLE app.run_inputs IS
    'Входной ход запуска (PII). Удаляется worker-ом после терминального статуса и каскадом с app.runs.';

ALTER TABLE app.runs ADD COLUMN IF NOT EXISTS resume_payload JSONB;

COMMENT ON COLUMN app.runs.resume_payload IS
    'Решения HITL для Command(resume=...); заполняется при requeue из awaiting_decision.';
