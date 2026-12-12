-- Индекс полнотекстового поиска по памяти.
--
-- `PostgresMemoryRepository.search` ищет `to_tsvector('simple', content)` среди
-- всех видов памяти (semantic, episodic, procedural), а не только episodic.
-- Частичный индекс `WHERE kind = 'episodic'` для такого запроса неприменим —
-- заменяем его индексом по всем неудалённым записям.

DROP INDEX IF EXISTS app.memories_episodic_fts_idx;

CREATE INDEX IF NOT EXISTS memories_content_fts_idx
    ON app.memories USING GIN (to_tsvector('simple', content))
    WHERE deleted_at IS NULL;
