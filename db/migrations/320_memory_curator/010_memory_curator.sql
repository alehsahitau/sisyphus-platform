-- ============================================================================
-- Куратор файловой памяти: отметка ревизии, окно run'ов, очередь и уведомления
-- `memory.updated`. Таблицы не добавляются: расширяются control plane и
-- ограничения уведомлений, Memory v1 не затрагивается.
-- ============================================================================

ALTER TABLE app.memory_workspace_state
    ADD COLUMN IF NOT EXISTS last_curated_revision BIGINT NULL;

ALTER TABLE app.memory_workspace_state
    DROP CONSTRAINT IF EXISTS memory_workspace_state_last_curated_revision_check;
ALTER TABLE app.memory_workspace_state
    ADD CONSTRAINT memory_workspace_state_last_curated_revision_check
    CHECK (last_curated_revision IS NULL OR last_curated_revision > 0);

ALTER TABLE app.memory_curation_jobs
    ADD COLUMN IF NOT EXISTS window_upper_bound TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS requeue_count INT NOT NULL DEFAULT 0;

ALTER TABLE app.memory_curation_jobs
    DROP CONSTRAINT IF EXISTS memory_curation_jobs_requeue_count_check;
ALTER TABLE app.memory_curation_jobs
    ADD CONSTRAINT memory_curation_jobs_requeue_count_check
    CHECK (requeue_count >= 0);

CREATE INDEX IF NOT EXISTS runs_curation_window_idx
    ON app.runs (user_id, created_at, run_id)
    WHERE status = 'completed' AND execution_class <> 'research';

CREATE INDEX IF NOT EXISTS memory_workspace_revisions_user_author_idx
    ON app.memory_workspace_revisions (user_id, revision_id)
    WHERE author = 'user';

CREATE INDEX IF NOT EXISTS memory_curation_jobs_user_created_idx
    ON app.memory_curation_jobs (user_id, created_at DESC);

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_kind_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_kind_check CHECK (
        kind IN (
            'goal.ready',
            'memory.updated'
        )
    );

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_artifact_type_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_artifact_type_check CHECK (
        artifact_type IN ('goal', 'memory_revision')
    );

CREATE UNIQUE INDEX IF NOT EXISTS notifications_memory_updated_uniq
    ON app.notifications (user_id, kind, artifact_type, artifact_id)
    WHERE kind = 'memory.updated';
