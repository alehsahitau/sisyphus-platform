-- Связка запуска с целью и класс исполнения.
-- execution_class отделяет интерактивный ход, цель и фоновый цикл: лимиты,
-- приоритет выдачи и запрет HITL в цикле зависят от класса, а не от агента.

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS goal_id TEXT,
    ADD COLUMN IF NOT EXISTS execution_class TEXT NOT NULL DEFAULT 'interactive';

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_execution_class_check;
ALTER TABLE app.runs
    ADD CONSTRAINT runs_execution_class_check
    CHECK (execution_class IN ('interactive', 'goal', 'watch'));

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'runs_goal_fk'
    ) THEN
        ALTER TABLE app.runs
            ADD CONSTRAINT runs_goal_fk
            FOREIGN KEY (goal_id) REFERENCES app.goals (goal_id) ON DELETE SET NULL;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS runs_goal_idx
    ON app.runs (goal_id)
    WHERE goal_id IS NOT NULL;
