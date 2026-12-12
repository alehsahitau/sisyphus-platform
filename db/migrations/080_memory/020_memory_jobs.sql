-- ============================================================================
-- Memory v1: durable extraction jobs и suppression-маркеры.
--
-- Jobs:
--   * enqueue после completed run; `memory_epoch` фиксируется в момент постановки;
--   * processor отбрасывает job, если эпоха пользователя уже выросла (Forget All);
--   * `UNIQUE (user_id, source_segment_id)` — повторная доставка не создаёт дубль;
--   * payload не хранит полный текст: processor читает сегмент из `app.messages`.
--
-- Suppression:
--   * после delete/forget запоминаем `(user_id, source_segment_id, slot_key)`;
--   * старый job не может восстановить удалённое;
--   * у маркеров собственный короткий TTL.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.memory_jobs (
    job_id              UUID PRIMARY KEY,
    user_id             TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    source_segment_id   TEXT NOT NULL,
    memory_epoch        INT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (
        status IN ('pending', 'running', 'completed', 'failed', 'discarded')
    ),
    attempts            INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at        TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS memory_jobs_segment_uniq
    ON app.memory_jobs (user_id, source_segment_id);

CREATE INDEX IF NOT EXISTS memory_jobs_pending_idx
    ON app.memory_jobs (status, created_at)
    WHERE status IN ('pending', 'running');

COMMENT ON TABLE app.memory_jobs IS
    'Durable extraction jobs: ссылка на run-сегмент, эпоха, статус; без полного текста.';

CREATE TABLE IF NOT EXISTS app.memory_suppressions (
    user_id             TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    source_segment_id   TEXT NOT NULL,
    slot_key            TEXT NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at          TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (user_id, source_segment_id, slot_key)
);

CREATE INDEX IF NOT EXISTS memory_suppressions_expiry_idx
    ON app.memory_suppressions (expires_at);

COMMENT ON TABLE app.memory_suppressions IS
    'Маркеры «этот сегмент больше не источник для слота» после delete/forget.';
