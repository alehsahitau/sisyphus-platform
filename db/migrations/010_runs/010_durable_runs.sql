-- ============================================================================
-- Durable run core: журнал запусков для Reflex UI и worker'а.
--
-- Назначение:
--   * `app.runs`        — состояние запуска независимо от вкладки и UI-процесса:
--                         claim/lease для worker'а, идемпотентность команды, статусы
--                         `accepted/running/awaiting_decision/completed/failed/cancelled/interrupted`;
--   * `app.run_events`  — журнал application-событий с монотонным `seq` для replay
--                         и восстановления проекции после reconnect/рестарта.
--
-- Отличия от `langgraph.*`:
--   * `langgraph.checkpoints` — исполняемое состояние графа (внутренний формат LangGraph);
--   * `app.run_events`        — нормализованный контракт для UI (EventEnvelope v1).
--   Дублирование осознанное: контракт UI не должен зависеть от версии LangGraph.
--
-- Retention: журнал завершённых запусков чистится `maintenance.purge_terminal_run_events`
-- (30 дней); текст ответа к этому моменту уже в `app.messages`. Партиционирование не нужно:
-- объём ограничен числом событий на run.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.runs (
    run_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    leased_by TEXT,
    lease_expires_at TIMESTAMPTZ,
    last_seq INTEGER NOT NULL DEFAULT -1,
    error_code TEXT,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    CONSTRAINT runs_status_check CHECK (
        status IN ('accepted', 'running', 'awaiting_decision', 'completed', 'failed', 'cancelled', 'interrupted')
    ),
    CONSTRAINT runs_last_seq_check CHECK (last_seq >= -1)
);

-- Идемпотентность пользовательской команды: повторный submit не создаёт второй run.
CREATE UNIQUE INDEX IF NOT EXISTS runs_idempotency_uniq
    ON app.runs (conversation_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- Выборка для worker'а: принятые запуски и просроченные lease.
CREATE INDEX IF NOT EXISTS runs_status_lease_idx
    ON app.runs (status, lease_expires_at);

-- История разговора пользователя (пагинация в UI).
CREATE INDEX IF NOT EXISTS runs_user_conversation_idx
    ON app.runs (user_id, conversation_id, created_at DESC);

CREATE TABLE IF NOT EXISTS app.run_events (
    run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    schema_version SMALLINT NOT NULL DEFAULT 1,
    payload JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, seq),
    CONSTRAINT run_events_seq_check CHECK (seq >= 0),
    CONSTRAINT run_events_schema_version_check CHECK (schema_version >= 1)
);

-- Дедупликация доставки: один и тот же event_id не может встретиться дважды.
CREATE UNIQUE INDEX IF NOT EXISTS run_events_event_id_uniq
    ON app.run_events (event_id);

-- Восстановление проекции «после seq» и фильтрация по типу (activity/approvals).
CREATE INDEX IF NOT EXISTS run_events_kind_idx
    ON app.run_events (run_id, kind, seq);
