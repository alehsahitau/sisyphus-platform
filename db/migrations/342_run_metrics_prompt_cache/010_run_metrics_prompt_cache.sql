-- Метрики prompt caching в `app.run_metrics`.
--
-- `cache_read_tokens` — входные токены, прочитанные из кэша провайдера;
-- `cache_creation_tokens` — входные токены, записанные в кэш;
-- `cache_hit_ratio` — доля кэшированного входа (`cache_read_tokens / max(1, input_tokens)`).

ALTER TABLE app.run_metrics
    ADD COLUMN IF NOT EXISTS cache_read_tokens BIGINT NOT NULL DEFAULT 0
        CHECK (cache_read_tokens >= 0),
    ADD COLUMN IF NOT EXISTS cache_creation_tokens BIGINT NOT NULL DEFAULT 0
        CHECK (cache_creation_tokens >= 0),
    ADD COLUMN IF NOT EXISTS cache_hit_ratio DOUBLE PRECISION NOT NULL DEFAULT 0
        CHECK (cache_hit_ratio >= 0);

COMMENT ON COLUMN app.run_metrics.cache_read_tokens IS
    'Входные токены, прочитанные из prompt-кэша провайдера.';
COMMENT ON COLUMN app.run_metrics.cache_creation_tokens IS
    'Входные токены, записанные в prompt-кэш провайдера.';
COMMENT ON COLUMN app.run_metrics.cache_hit_ratio IS
    'Доля кэшированного входа: cache_read_tokens / max(1, input_tokens).';
