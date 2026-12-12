-- ============================================================================
-- Несекретные имена ключей, которые понадобятся запуску на resume.
--
-- Почему в `app.runs`, а не в `app.run_inputs`: вход — PII и удаляется после
-- терминала, а имена нужны ответу `GET /runs/{id}` и snapshot и после финала.
-- Значения ключей сюда не попадают: только `llm:<provider>` и `mcp:<server>`.
-- ============================================================================

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS required_credentials TEXT[] NOT NULL DEFAULT '{}';

COMMENT ON COLUMN app.runs.required_credentials IS
    'Несекретные имена требуемых ключей запуска (`llm:<provider>`, `mcp:<server>`); значения не хранятся.';
