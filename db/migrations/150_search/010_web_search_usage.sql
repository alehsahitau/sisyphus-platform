-- ============================================================================
-- Durable-счётчик поисковых вызовов в разговоре.
--
-- Зачем отдельная таблица, а не колонка в `app.conversations`:
--   * счётчик обновляется атомарно на каждый tool-вызов и не должен
--     конкурировать с обновлением метаданных разговора;
--   * квота Exa (три вызова на разговор) обязана переживать рестарт worker'а,
--     поэтому память процесса не подходит;
--   * `search_calls` — номер вызова, по которому сервис выбирает провайдера
--     (1, 3, 5 — Exa; остальные — ddgs).
--
-- Удаление: каскадом с разговором и с аккаунтом пользователя.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.web_search_usage (
    conversation_id TEXT PRIMARY KEY REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    search_calls INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT web_search_usage_calls_check CHECK (search_calls >= 0)
);

COMMENT ON TABLE app.web_search_usage IS
    'Счётчик поисковых вызовов разговора: очередь провайдеров и квота Exa.';

COMMENT ON COLUMN app.web_search_usage.search_calls IS
    'Число поисковых вызовов; нечётные 1,3,5 резервируют Exa, остальные идут в ddgs.';

-- Удаление данных аккаунта и диагностика по пользователю.
CREATE INDEX IF NOT EXISTS web_search_usage_user_idx
    ON app.web_search_usage (user_id);
