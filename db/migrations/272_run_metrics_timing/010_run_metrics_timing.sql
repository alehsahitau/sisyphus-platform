-- Длительности claim/finalize и объём checkpoint в `app.run_metrics`.
--
-- `claim_latency_ms` — длительность операции claim текущей попытки;
-- `finalize_ms` — длительность подготовки терминальной транзакции;
-- `checkpoint_ms` — длительность записи checkpoint (NULL, пока не измеряется);
-- `checkpoint_bytes` — хранимый размер checkpoint-треда на момент финала.

ALTER TABLE app.run_metrics
    ADD COLUMN IF NOT EXISTS claim_latency_ms BIGINT NOT NULL DEFAULT 0
        CHECK (claim_latency_ms >= 0),
    ADD COLUMN IF NOT EXISTS finalize_ms BIGINT NOT NULL DEFAULT 0
        CHECK (finalize_ms >= 0),
    ADD COLUMN IF NOT EXISTS checkpoint_ms BIGINT
        CHECK (checkpoint_ms IS NULL OR checkpoint_ms >= 0),
    ADD COLUMN IF NOT EXISTS checkpoint_bytes BIGINT
        CHECK (checkpoint_bytes IS NULL OR checkpoint_bytes >= 0);

COMMENT ON COLUMN app.run_metrics.claim_latency_ms IS
    'Длительность операции claim запуска (lease/UPDATE), миллисекунды.';
COMMENT ON COLUMN app.run_metrics.finalize_ms IS
    'Длительность подготовки финальной транзакции до записи метрики, миллисекунды.';
COMMENT ON COLUMN app.run_metrics.checkpoint_ms IS
    'Длительность записи checkpoint; NULL — замер ещё не выполняется.';
COMMENT ON COLUMN app.run_metrics.checkpoint_bytes IS
    'Хранимый размер checkpoint-треда (checkpoints + blobs + writes) на момент финала; NULL — не измерялось.';
