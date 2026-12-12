-- ============================================================================
-- Memory v1: строгая epoch-защита jobs.
--
-- `app.memory_jobs.run_created_at` фиксирует момент создания run. Processor
-- отбрасывает job, если run создан раньше последнего Forget All
-- (`app.memory_user_state.epoch_updated_at`), даже если job поставлен уже после
-- смены эпохи.
-- ============================================================================

ALTER TABLE app.memory_jobs
    ADD COLUMN IF NOT EXISTS run_created_at TIMESTAMPTZ;

ALTER TABLE app.memory_user_state
    ADD COLUMN IF NOT EXISTS epoch_updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
