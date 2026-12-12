-- ============================================================================
-- Аудит вызовов пользовательских MCP-инструментов.
--
-- Хранятся только метаданные: кто, какой сервер/инструмент, статус, reason code
-- и digest аргументов. Аргументы, результаты и токены не пишутся.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.mcp_call_events (
    event_id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    server_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    args_digest TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT mcp_call_events_status_check CHECK (status IN ('ok', 'denied', 'error'))
);

COMMENT ON TABLE app.mcp_call_events IS
    'Аудит внешних MCP-вызовов без аргументов/результатов; reason_code — машинный код отказа.';

CREATE INDEX IF NOT EXISTS mcp_call_events_user_idx
    ON app.mcp_call_events (user_id, created_at DESC);
