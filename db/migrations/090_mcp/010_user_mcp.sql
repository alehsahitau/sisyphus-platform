-- ============================================================================
-- Пользовательские MCP-коннекторы (HTTP).
--
-- Пользователь добавляет свой MCP-сервер и отдельно подтверждает каждый
-- инструмент. Ключи здесь не хранятся: токен живёт в памяти браузерной сессии
-- и передаётся только на время запуска (см. app.run_inputs.secrets).
--
-- `revision` инкрементируется при любом изменении каталога/настроек: по нему
-- инвалидируется кэш скомпилированного агента пользователя.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.mcp_servers (
    server_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    revision INTEGER NOT NULL DEFAULT 1,
    allow_data_egress BOOLEAN NOT NULL DEFAULT FALSE,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT mcp_servers_name_check CHECK (name ~ '^[a-z0-9][a-z0-9_-]{0,31}$'),
    CONSTRAINT mcp_servers_status_check CHECK (status IN ('active', 'disabled', 'error')),
    CONSTRAINT mcp_servers_revision_check CHECK (revision >= 1),
    UNIQUE (user_id, name)
);

COMMENT ON TABLE app.mcp_servers IS
    'Пользовательские MCP-серверы: только HTTPS, без секретов; revision — ключ инвалидации агента.';

COMMENT ON COLUMN app.mcp_servers.allow_data_egress IS
    'Разрешение на передачу пользовательских данных на внешний сервер.';

CREATE TABLE IF NOT EXISTS app.mcp_server_tools (
    server_id TEXT NOT NULL REFERENCES app.mcp_servers (server_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    input_schema JSONB NOT NULL DEFAULT '{}'::jsonb,
    schema_hash TEXT NOT NULL,
    risk TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (server_id, name),
    CONSTRAINT mcp_server_tools_risk_check CHECK (risk IN ('read', 'write', 'destructive'))
);

COMMENT ON TABLE app.mcp_server_tools IS
    'Инструменты сервера: schema_hash фиксирует схему, подтверждённую пользователем.';

CREATE INDEX IF NOT EXISTS mcp_servers_user_idx
    ON app.mcp_servers (user_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS mcp_server_tools_enabled_idx
    ON app.mcp_server_tools (server_id)
    WHERE enabled;
