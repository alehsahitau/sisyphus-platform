-- ============================================================================
-- Пользовательские триггеры: расписание, payload и история срабатываний.
--
-- Триггер принадлежит владельцу; расписание задаётся cron, интервалом (секунды,
-- минимум 15 минут) или событием. Запуск по триггеру — обычный durable run с
-- execution_class='scheduled'. История срабатываний хранит только ссылки и
-- статусы без содержимого payload.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.user_triggers (
    trigger_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    schedule_type TEXT NOT NULL,
    cron_expr TEXT,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    interval_seconds INTEGER,
    event_type TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::JSONB,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    max_runs_per_day SMALLINT NOT NULL DEFAULT 4,
    next_fire_at TIMESTAMPTZ,
    last_fired_at TIMESTAMPTZ,
    last_status TEXT,
    consecutive_failures SMALLINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT user_triggers_kind_check CHECK (
        kind IN ('agent_prompt', 'skill_curation', 'memory_curation', 'research_digest')
    ),
    CONSTRAINT user_triggers_schedule_type_check CHECK (
        schedule_type IN ('cron', 'interval', 'event')
    ),
    CONSTRAINT user_triggers_schedule_shape_check CHECK (
        (schedule_type = 'cron' AND cron_expr IS NOT NULL AND interval_seconds IS NULL AND event_type IS NULL)
        OR (
            schedule_type = 'interval'
            AND interval_seconds IS NOT NULL
            AND interval_seconds >= 900
            AND cron_expr IS NULL
            AND event_type IS NULL
        )
        OR (schedule_type = 'event' AND event_type IS NOT NULL AND cron_expr IS NULL AND interval_seconds IS NULL)
    ),
    CONSTRAINT user_triggers_event_type_check CHECK (
        event_type IS NULL OR event_type IN ('run.completed_batch')
    ),
    CONSTRAINT user_triggers_payload_object_check CHECK (jsonb_typeof(payload_json) = 'object'),
    CONSTRAINT user_triggers_max_runs_check CHECK (max_runs_per_day >= 1 AND max_runs_per_day <= 96),
    CONSTRAINT user_triggers_failures_check CHECK (consecutive_failures >= 0),
    CONSTRAINT user_triggers_name_check CHECK (length(btrim(name)) > 0),
    CONSTRAINT user_triggers_timezone_check CHECK (length(btrim(timezone)) > 0),
    CONSTRAINT user_triggers_user_name_uniq UNIQUE (user_id, name)
);

CREATE INDEX IF NOT EXISTS user_triggers_user_updated_idx
    ON app.user_triggers (user_id, updated_at DESC, trigger_id DESC);

CREATE INDEX IF NOT EXISTS user_triggers_due_idx
    ON app.user_triggers (next_fire_at)
    WHERE enabled AND next_fire_at IS NOT NULL;

COMMENT ON TABLE app.user_triggers IS
    'Пользовательские триггеры: вид, расписание, payload и состояние для планировщика.';
COMMENT ON COLUMN app.user_triggers.interval_seconds IS
    'Интервал в секундах для schedule_type=interval; минимум 900 (15 минут).';

CREATE TABLE IF NOT EXISTS app.trigger_runs (
    trigger_run_id TEXT PRIMARY KEY,
    trigger_id TEXT NOT NULL REFERENCES app.user_triggers (trigger_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    scheduled_for TIMESTAMPTZ NOT NULL,
    run_id TEXT REFERENCES app.runs (run_id) ON DELETE SET NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT trigger_runs_status_check CHECK (
        status IN (
            'started',
            'completed',
            'failed',
            'awaiting_decision',
            'skipped_budget',
            'skipped_paused',
            'deferred'
        )
    ),
    CONSTRAINT trigger_runs_schedule_uniq UNIQUE (trigger_id, scheduled_for)
);

CREATE INDEX IF NOT EXISTS trigger_runs_user_created_idx
    ON app.trigger_runs (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS trigger_runs_status_idx
    ON app.trigger_runs (status);

COMMENT ON TABLE app.trigger_runs IS
    'История срабатываний триггеров: ссылки, статусы и коды ошибок без payload.';

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_execution_class_check;
ALTER TABLE app.runs
    ADD CONSTRAINT runs_execution_class_check
    CHECK (execution_class IN ('interactive', 'goal', 'watch', 'research', 'scheduled'));

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_kind_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_kind_check CHECK (
        kind IN (
            'goal.ready',
            'memory.updated',
            'trigger.awaiting_decision',
            'trigger.paused_failures',
            'trigger.budget_exhausted'
        )
    );

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_artifact_type_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_artifact_type_check CHECK (
        artifact_type IN ('goal', 'memory_revision', 'user_trigger')
    );
