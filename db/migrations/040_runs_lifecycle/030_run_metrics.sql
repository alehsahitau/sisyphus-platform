-- ============================================================================
-- Метрики завершённых запусков (`app.run_metrics`).
--
-- Зачем отдельная таблица, а не колонки в `app.runs`:
--   * `app.runs` — горячая таблица статусов/lease, её не стоит расширять
--     редкими аналитическими полями;
--   * usage/cost/degraded_reason нужны для агрегата «стоимость на принятый
--     результат» по агенту/провайдеру/модели;
--   * запись идёт в той же транзакции, что и `finalize`, поэтому метрика не
--     расходится со статусом.
--
-- `wall_clock_ms` считается в `finalize` от `started_at` (fallback `created_at`).
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.run_metrics (
    run_id TEXT PRIMARY KEY REFERENCES app.runs (run_id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    status TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    total_tokens INTEGER NOT NULL DEFAULT 0 CHECK (total_tokens >= 0),
    cost_usd NUMERIC(12, 6) CHECK (cost_usd IS NULL OR cost_usd >= 0),
    degraded_reason TEXT,
    wall_clock_ms BIGINT NOT NULL DEFAULT 0 CHECK (wall_clock_ms >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE app.run_metrics IS
    'Экономика и честный статус завершённых запусков: usage, cost_usd, degraded_reason, wall clock.';

COMMENT ON COLUMN app.run_metrics.cost_usd IS
    'Стоимость по тарифу config/llm.toml; NULL, если тариф для модели не задан.';

-- Агрегат «cost per accepted outcome» по агенту/провайдеру/модели.
CREATE INDEX IF NOT EXISTS run_metrics_agent_status_idx
    ON app.run_metrics (agent_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS run_metrics_provider_model_idx
    ON app.run_metrics (provider, model, status);
