-- ============================================================================
-- Write-operation journal и durable HITL (этап S4, пункты 1–2).
--
-- `app.operations` — идемпотентность write-инструментов: стабильный ключ операции,
--   хэш канонического payload, статус pending/committed/failed/unknown и сохранённый
--   результат. Повтор после сбоя не должен слепо дублировать side effect.
--
-- `app.proposals` — предложенная агентом правка данных пользователя: создаётся
--   до решения человека, связана с run и interrupt; хранит base_version и diff.
--
-- `app.decisions` — решение человека. Одно решение на proposal (UNIQUE), актор и
--   идемпотентность проверяются на сервере; payload клиента не является авторитетом.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.operations (
    operation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE,
    tool_name TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    request JSONB NOT NULL DEFAULT '{}'::JSONB,
    result JSONB,
    error_code TEXT,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    committed_at TIMESTAMPTZ,
    CONSTRAINT operations_status_check CHECK (status IN ('pending', 'committed', 'failed', 'unknown'))
);

-- Один и тот же вызов write-инструмента в рамках run не должен выполняться дважды.
CREATE UNIQUE INDEX IF NOT EXISTS operations_run_tool_payload_uniq
    ON app.operations (run_id, tool_name, payload_hash);

CREATE INDEX IF NOT EXISTS operations_status_idx
    ON app.operations (status, updated_at);

CREATE TABLE IF NOT EXISTS app.proposals (
    proposal_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    profile_id TEXT NOT NULL,
    section TEXT NOT NULL,
    before_text TEXT NOT NULL,
    after_text TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    base_version INTEGER NOT NULL,
    proposal_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    tool_call_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    CONSTRAINT proposals_status_check CHECK (status IN ('pending', 'approved', 'rejected', 'expired', 'superseded')),
    CONSTRAINT proposals_base_version_check CHECK (base_version >= 0)
);

-- Один активный proposal на конкретный diff в рамках run.
CREATE UNIQUE INDEX IF NOT EXISTS proposals_run_hash_uniq
    ON app.proposals (run_id, proposal_hash);

CREATE INDEX IF NOT EXISTS proposals_pending_idx
    ON app.proposals (user_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS app.decisions (
    decision_id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES app.proposals (proposal_id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT decisions_value_check CHECK (decision IN ('approve', 'reject')),
    CONSTRAINT decisions_proposal_uniq UNIQUE (proposal_id)
);

CREATE INDEX IF NOT EXISTS decisions_actor_idx
    ON app.decisions (actor_id, created_at DESC);
