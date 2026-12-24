-- Индексы LangGraph 3.3.0 по thread_id для таблиц чекпоинтов.
--
-- Bootstrap создан по 3.2.x и помечает версии 0..9, но не содержит индексов
-- v6–v8; `AsyncPostgresSaver.setup()` на такой БД считает миграции
-- применёнными и пропускает их. Идемпотентно добавляем индексы отдельной
-- миграцией; legacy `public.*` копии не индексируем — их удаляют 183/040.

CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx
    ON langgraph.checkpoints (thread_id);

CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx
    ON langgraph.checkpoint_blobs (thread_id);

CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx
    ON langgraph.checkpoint_writes (thread_id);
