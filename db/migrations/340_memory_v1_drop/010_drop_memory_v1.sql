-- Удаление таблиц Memory v1.
--
-- Файловая память S3 + PostgreSQL control plane (`app.memory_workspace_*`,
-- `app.memory_inbox`, `app.memory_curation_jobs`) заменяет старый контур.
-- Данные Memory v1 не мигрируются; порядок удаления — от зависимых таблиц
-- к основной, без CASCADE, чтобы случайная внешняя зависимость остановила
-- миграцию, а не была удалена молча.

DROP TABLE IF EXISTS app.memory_suppressions;
DROP TABLE IF EXISTS app.memory_jobs;
DROP TABLE IF EXISTS app.memory_events;
DROP TABLE IF EXISTS app.memory_user_state;
DROP TABLE IF EXISTS app.memories;
