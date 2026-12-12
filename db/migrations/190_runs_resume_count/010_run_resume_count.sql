-- ============================================================================
-- Счётчик checkpoint-resume попыток, отдельный от `attempt`.
--
-- `attempt` инкрементируется при каждом claim, поэтому по нему нельзя отличить
-- первый запуск от HITL-resume: после паузы `attempt` уже больше единицы, и
-- прежнее условие `attempt <= 1` сразу закрывало HITL-run после падения worker'а.
-- `resume_count` растёт только в reconcile при возврате просроченного `running`
-- в очередь и сбрасывается в `requeue` вместе с новыми решениями HITL.
--
-- Владение запуском остаётся парой `(worker_id, attempt)`: новый счётчик не
-- участвует в fencing, а только ограничивает число восстановлений.
-- ============================================================================

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS resume_count INTEGER NOT NULL DEFAULT 0;

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_resume_count_check;

ALTER TABLE app.runs
    ADD CONSTRAINT runs_resume_count_check CHECK (resume_count >= 0);

COMMENT ON COLUMN app.runs.resume_count IS
    'Сколько checkpoint-resume попыток израсходовано с последнего HITL-решения.';
