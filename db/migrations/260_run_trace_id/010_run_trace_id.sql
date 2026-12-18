-- ============================================================================
-- Корреляция запуска с трейсом Phoenix для внешних аннотаций обратной связи.
--
-- `trace_id` — 32-hex идентификатор активного OTel-спана запуска; NULL допустим,
-- если трейсинг выключен или спана не было. Финализатор пишет значение через
-- COALESCE, чтобы resume без нового трейса не затирал сохранённый id.
-- Домен идёт после `250`: вклинивание перед применённой миграцией отклоняет ledger.
-- ============================================================================

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS trace_id TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conname = 'runs_trace_id_check'
           AND conrelid = 'app.runs'::regclass
    ) THEN
        ALTER TABLE app.runs
            ADD CONSTRAINT runs_trace_id_check
            CHECK (trace_id IS NULL OR trace_id ~ '^[0-9a-f]{32}$');
    END IF;
END
$$;

COMMENT ON COLUMN app.runs.trace_id IS
    '32-hex trace id активного OTel-спана запуска для корреляции с Phoenix; NULL, если трейса нет.';
