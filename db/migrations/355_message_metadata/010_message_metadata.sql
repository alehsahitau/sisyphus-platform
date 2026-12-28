-- Единая JSONB-колонка метаданных сообщения: `citations` и машинные ссылки
-- переживают reload, не смешиваясь с текстом.
-- Объект без пользовательского текста и PII; новых таблиц и retention нет.

ALTER TABLE app.messages
    ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE app.messages
    DROP CONSTRAINT IF EXISTS messages_metadata_object_check;
ALTER TABLE app.messages
    ADD CONSTRAINT messages_metadata_object_check
    CHECK (jsonb_typeof(metadata) = 'object');

COMMENT ON COLUMN app.messages.metadata IS
    'Машинные метаданные сообщения (citations и ссылки): JSON-объект без PII и текста ответа.';
