-- Метка времени чекпоинтов для retention.
--
-- LangGraph хранит чекпоинты без времени создания; без колонки нельзя удалять
-- «старше 90 дней». Метка ставится при вставке, поэтому отсчёт начинается с
-- момента применения миграции.

ALTER TABLE langgraph.checkpoints
    ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS checkpoints_created_at_idx
    ON langgraph.checkpoints (created_at);

COMMENT ON COLUMN langgraph.checkpoints.created_at IS
    'Время записи чекпоинта; используется maintenance.purge_old_checkpoints.';


-- Резервная копия в `public` (DSN без search_path) должна иметь ту же метку
-- времени, иначе retention не может её обработать.
DO $$
BEGIN
    IF to_regclass('public.checkpoints') IS NOT NULL THEN
        ALTER TABLE public.checkpoints
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        CREATE INDEX IF NOT EXISTS checkpoints_created_at_idx
            ON public.checkpoints (created_at);
    END IF;
END $$;
