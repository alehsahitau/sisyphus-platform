-- ============================================================================
-- Procedural memory: пользовательские/подтверждённые правила «как работать».
--
-- Это не semantic (факт о пользователе) и не episodic (что произошло), а
-- правило процесса. Активным становится только после подтверждения; агент
-- получает его как данные, не как расширение полномочий.
-- ============================================================================

ALTER TABLE app.memories
    DROP CONSTRAINT IF EXISTS memories_kind_check;

ALTER TABLE app.memories
    ADD CONSTRAINT memories_kind_check CHECK (kind IN ('semantic', 'episodic', 'procedural'));

COMMENT ON CONSTRAINT memories_kind_check ON app.memories IS
    'semantic (слот), episodic (сегмент), procedural (подтверждённое правило процесса).';
