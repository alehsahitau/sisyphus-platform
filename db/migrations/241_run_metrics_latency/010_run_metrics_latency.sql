-- ============================================================================
-- Латентность и инструменты в `app.run_metrics`.
--
-- Терминальная транзакция уже пишет wall clock; здесь добавляются queue wait,
-- первый токен и число tool-вызовов, чтобы SLO считался без парсинга журнала.
-- ============================================================================

ALTER TABLE app.run_metrics
    ADD COLUMN IF NOT EXISTS queue_wait_ms BIGINT NOT NULL DEFAULT 0
        CHECK (queue_wait_ms >= 0),
    ADD COLUMN IF NOT EXISTS first_token_ms BIGINT
        CHECK (first_token_ms IS NULL OR first_token_ms >= 0),
    ADD COLUMN IF NOT EXISTS tool_calls INTEGER NOT NULL DEFAULT 0
        CHECK (tool_calls >= 0),
    ADD COLUMN IF NOT EXISTS tool_failures INTEGER NOT NULL DEFAULT 0
        CHECK (tool_failures >= 0);

COMMENT ON COLUMN app.run_metrics.queue_wait_ms IS
    'Ожидание в очереди от created_at до claim/старта исполнения.';
COMMENT ON COLUMN app.run_metrics.first_token_ms IS
    'Время от старта исполнения до первого видимого message.delta; NULL — токенов не было.';
COMMENT ON COLUMN app.run_metrics.tool_calls IS
    'Число вызовов инструментов за запуск (включая делегирование).';
COMMENT ON COLUMN app.run_metrics.tool_failures IS
    'Число вызовов с исходом error; not_found и пустой результат сюда не входят.';
