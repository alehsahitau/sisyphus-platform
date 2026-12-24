-- ============================================================================
-- Сквозной trace запуска: W3C traceparent accept-спана для дочерних worker-спанов.
--
-- `trace_parent` — заголовок `00-<32hex trace_id>-<16hex span_id>-<2hex flags>`
-- активного accept-спана UI; NULL допустим, если трейсинг был выключен.
-- Worker передаёт его в remote parent context, поэтому `run.claim`/`run.execute`
-- попадают в тот же trace. Resume/finalize обновляют поле только через COALESCE
-- и не затирают сохранённый заголовок.
-- Домен идёт после `274_langgraph_indexes`: вклинивание перед применённой
-- миграцией отклоняет ledger.
-- ============================================================================

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS trace_parent TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conname = 'runs_trace_parent_check'
           AND conrelid = 'app.runs'::regclass
    ) THEN
        ALTER TABLE app.runs
            ADD CONSTRAINT runs_trace_parent_check
            CHECK (
                trace_parent IS NULL
                OR trace_parent ~ '^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$'
            );
    END IF;
END
$$;

COMMENT ON COLUMN app.runs.trace_parent IS
    'W3C traceparent accept-спана UI для сквозного trace worker-спанов; NULL, если трейса не было.';
