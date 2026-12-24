-- ============================================================================
-- Файловая память: тонкий control plane в PostgreSQL без контента файлов.
--
-- Контент (Markdown, skills, inbox, input) живёт в S3; здесь только состояние
-- пользователя, неизменяемые ревизии с manifest (пути/размеры/sha256), inbox-
-- метаданные, аудит и очередь задач куратора. Старые таблицы Memory v1 не
-- затрагиваются — их удаляет отдельный блок.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.memory_workspace_state (
    user_id                     TEXT PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
    active_revision             BIGINT NULL CHECK (active_revision IS NULL OR active_revision > 0),
    memory_epoch                BIGINT NOT NULL DEFAULT 0 CHECK (memory_epoch >= 0),
    read_paused                 BOOLEAN NOT NULL DEFAULT FALSE,
    update_paused               BOOLEAN NOT NULL DEFAULT FALSE,
    last_curated_at             TIMESTAMPTZ NULL,
    last_curated_run_created_at TIMESTAMPTZ NULL,
    last_curated_run_id         TEXT NULL,
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE app.memory_workspace_state IS
    'Состояние файловой памяти: активная ревизия, epoch, паузы и отметка куратора.';

CREATE TABLE IF NOT EXISTS app.memory_workspace_revisions (
    revision_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    parent_revision BIGINT NULL CHECK (parent_revision IS NULL OR parent_revision > 0),
    author         TEXT NOT NULL CHECK (author IN ('user', 'curator', 'system')),
    source_job_id  UUID NULL,
    manifest       JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, revision_id)
);

-- parent_revision без FK: cleanup удаляет старые ревизии, а linkage остаётся
-- исторической ссылкой; родитель берётся из state под FOR UPDATE в той же
-- транзакции активации, поэтому чужой parent невозможен.

CREATE INDEX IF NOT EXISTS memory_workspace_revisions_user_idx
    ON app.memory_workspace_revisions (user_id, revision_id DESC);

COMMENT ON TABLE app.memory_workspace_revisions IS
    'Неизменяемые ревизии памяти: manifest метаданных без содержимого файлов.';

CREATE TABLE IF NOT EXISTS app.memory_inbox (
    inbox_id         UUID PRIMARY KEY,
    user_id          TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    object_key       TEXT NOT NULL,
    source_run_id    TEXT NULL,
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processed', 'discarded')),
    processed_at     TIMESTAMPTZ NULL,
    processed_job_id UUID NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS memory_inbox_user_status_idx
    ON app.memory_inbox (user_id, status, created_at);

COMMENT ON TABLE app.memory_inbox IS
    'Метаданные inbox-предложений чат-агента; текст заметки хранится в S3.';

CREATE TABLE IF NOT EXISTS app.memory_workspace_events (
    event_id    UUID PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    revision_id BIGINT NULL,
    event_type  TEXT NOT NULL,
    actor       TEXT NOT NULL,
    metadata    JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS memory_workspace_events_user_idx
    ON app.memory_workspace_events (user_id, created_at DESC);

COMMENT ON TABLE app.memory_workspace_events IS
    'Аудит файловой памяти без содержимого: ревизии, забывание, inbox и контролы.';

CREATE TABLE IF NOT EXISTS app.memory_curation_jobs (
    job_id          UUID PRIMARY KEY,
    user_id         TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    "trigger"       TEXT NOT NULL CHECK ("trigger" IN ('schedule', 'manual')),
    status          TEXT NOT NULL CHECK (
        status IN ('pending', 'running', 'completed', 'no_changes', 'discarded', 'failed')
    ),
    expected_epoch  BIGINT NOT NULL DEFAULT 0 CHECK (expected_epoch >= 0),
    base_revision   BIGINT NULL CHECK (base_revision IS NULL OR base_revision > 0),
    lease_until     TIMESTAMPTZ NULL,
    attempts        INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    error_code      TEXT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS memory_curation_jobs_active_uniq
    ON app.memory_curation_jobs (user_id)
    WHERE status IN ('pending', 'running');

CREATE INDEX IF NOT EXISTS memory_curation_jobs_claim_idx
    ON app.memory_curation_jobs (status, lease_until, created_at);

COMMENT ON TABLE app.memory_curation_jobs IS
    'Очередь задач куратора памяти: lease, epoch и одна активная задача на пользователя.';
