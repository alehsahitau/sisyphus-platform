-- ============================================================================
-- Пользовательские LLM-провайдеры (endpoint + протокол + модели).
--
-- Ключ здесь не хранится: он живёт в памяти сессии и передаётся worker'у
-- через `app.run_inputs.secrets` на время запуска. В таблице — только
-- несекретная конфигурация, чтобы селектор моделей переживал рестарт UI.
--
-- `compatibility` — закрытый набор протоколов: приложение знает, как собрать
-- клиент, а не угадывает по имени провайдера.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.user_llm_providers (
    provider_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    label TEXT NOT NULL,
    base_url TEXT NOT NULL,
    compatibility TEXT NOT NULL,
    default_model TEXT NOT NULL DEFAULT '',
    models JSONB NOT NULL DEFAULT '[]'::JSONB,
    allow_private BOOLEAN NOT NULL DEFAULT FALSE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT user_llm_providers_compatibility_check CHECK (
        compatibility IN ('openai_chat', 'openai_responses', 'anthropic', 'ollama')
    ),
    CONSTRAINT user_llm_providers_label_check CHECK (length(label) BETWEEN 1 AND 60),
    CONSTRAINT user_llm_providers_url_check CHECK (length(base_url) BETWEEN 8 AND 2048)
);

COMMENT ON TABLE app.user_llm_providers IS
    'Пользовательские LLM-провайдеры: endpoint, протокол и модели; без секретов.';

COMMENT ON COLUMN app.user_llm_providers.models IS
    'Известные модели для селектора; ключ модели попадает в modes.model.';

CREATE INDEX IF NOT EXISTS user_llm_providers_user_idx
    ON app.user_llm_providers (user_id, updated_at DESC);
