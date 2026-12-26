-- ============================================================================
-- Куратор пользовательских скиллов: control plane состояния, задач курации и
-- durable-предложений. Содержимое предложения (поля формы и rationale) хранится
-- в S3 JSON; PostgreSQL хранит только идентификаторы, статусы, отпечатки и CAS.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.skill_curator_state (
    user_id                          TEXT PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
    update_paused                    BOOLEAN NOT NULL DEFAULT FALSE,
    automode_enabled                 BOOLEAN NOT NULL DEFAULT FALSE,
    automode_scope                   TEXT NOT NULL DEFAULT 'patches_only',
    automode_min_confidence          DOUBLE PRECISION NOT NULL DEFAULT 0.85,
    last_curated_at                  TIMESTAMPTZ NULL,
    last_curated_run_created_at      TIMESTAMPTZ NULL,
    last_curated_run_id              TEXT NULL,
    updated_at                       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT skill_curator_state_scope_check
        CHECK (automode_scope IN ('patches_only', 'create_and_patch')),
    CONSTRAINT skill_curator_state_confidence_check
        CHECK (automode_min_confidence >= 0.5 AND automode_min_confidence <= 0.99)
);

COMMENT ON TABLE app.skill_curator_state IS
    'Состояние куратора скиллов: пауза, настройки auto-mode и watermark окна run''ов.';

CREATE INDEX IF NOT EXISTS skill_curator_state_due_idx
    ON app.skill_curator_state (last_curated_at);

CREATE TABLE IF NOT EXISTS app.skill_curation_jobs (
    job_id              UUID PRIMARY KEY,
    user_id             TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    "trigger"           TEXT NOT NULL CHECK ("trigger" IN ('schedule', 'manual', 'cron_trigger')),
    status              TEXT NOT NULL CHECK (
        status IN ('pending', 'running', 'completed', 'no_changes', 'discarded', 'failed')
    ),
    lease_until         TIMESTAMPTZ NULL,
    attempts            INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    requeue_count       INT NOT NULL DEFAULT 0 CHECK (requeue_count >= 0),
    error_code          TEXT NULL,
    window_upper_bound  TIMESTAMPTZ NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at         TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS skill_curation_jobs_active_uniq
    ON app.skill_curation_jobs (user_id)
    WHERE status IN ('pending', 'running');

CREATE INDEX IF NOT EXISTS skill_curation_jobs_claim_idx
    ON app.skill_curation_jobs (status, lease_until, created_at);

CREATE INDEX IF NOT EXISTS skill_curation_jobs_user_created_idx
    ON app.skill_curation_jobs (user_id, created_at DESC);

COMMENT ON TABLE app.skill_curation_jobs IS
    'Durable-очередь куратора скиллов: lease, попытки и одна активная задача на пользователя.';

CREATE TABLE IF NOT EXISTS app.skill_proposals (
    proposal_id             UUID PRIMARY KEY,
    user_id                 TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    source_job_id           UUID NULL,
    kind                    TEXT NOT NULL CHECK (kind IN ('create', 'update')),
    target_skill_id         TEXT NULL,
    status                  TEXT NOT NULL CHECK (
        status IN ('pending', 'applying', 'applied', 'rejected', 'rolling_back', 'rolled_back')
    ),
    base_revision           TEXT NULL,
    proposed_fingerprint    TEXT NOT NULL,
    dedupe_key              TEXT NOT NULL,
    object_key              TEXT NOT NULL,
    rationale_chars         INT NOT NULL DEFAULT 0 CHECK (rationale_chars >= 0),
    source_conversation_ids TEXT[] NOT NULL DEFAULT '{}',
    auto_mode               TEXT NOT NULL DEFAULT 'disabled' CHECK (
        auto_mode IN ('disabled', 'allowed', 'blocked', 'error', 'user_edited')
    ),
    auto_reason             TEXT NULL,
    risk_score              DOUBLE PRECISION NULL CHECK (
        risk_score IS NULL OR (risk_score >= 0 AND risk_score <= 1)
    ),
    applied_mode            TEXT NULL CHECK (applied_mode IS NULL OR applied_mode IN ('manual', 'auto')),
    previous_revision       TEXT NULL,
    applied_revision        TEXT NULL,
    applied_skill_id        TEXT NULL,
    last_error_code         TEXT NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at              TIMESTAMPTZ NULL,
    applied_at              TIMESTAMPTZ NULL,
    rolled_back_at          TIMESTAMPTZ NULL,
    CONSTRAINT skill_proposals_kind_target_check CHECK (
        (kind = 'create' AND target_skill_id IS NULL)
        OR (kind = 'update' AND target_skill_id IS NOT NULL AND length(btrim(target_skill_id)) > 0)
    ),
    CONSTRAINT skill_proposals_user_dedupe_uniq UNIQUE (user_id, dedupe_key)
);

CREATE INDEX IF NOT EXISTS skill_proposals_user_status_idx
    ON app.skill_proposals (user_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS skill_proposals_user_target_idx
    ON app.skill_proposals (user_id, target_skill_id, created_at DESC)
    WHERE target_skill_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS skill_proposals_active_idx
    ON app.skill_proposals (user_id, created_at DESC)
    WHERE status IN ('pending', 'applying', 'rolling_back');

CREATE INDEX IF NOT EXISTS skill_proposals_job_idx
    ON app.skill_proposals (user_id, source_job_id)
    WHERE source_job_id IS NOT NULL;

COMMENT ON TABLE app.skill_proposals IS
    'Durable-предложения куратора скиллов: статус, отпечатки и ссылка на JSON в S3 без контента.';

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_kind_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_kind_check CHECK (
        kind IN (
            'goal.ready',
            'memory.updated',
            'trigger.awaiting_decision',
            'trigger.paused_failures',
            'trigger.budget_exhausted',
            'skill.proposal_ready',
            'skill.auto_applied'
        )
    );

ALTER TABLE app.notifications
    DROP CONSTRAINT IF EXISTS notifications_artifact_type_check;
ALTER TABLE app.notifications
    ADD CONSTRAINT notifications_artifact_type_check CHECK (
        artifact_type IN ('goal', 'memory_revision', 'user_trigger', 'skill_proposal')
    );
