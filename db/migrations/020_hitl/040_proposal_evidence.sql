-- ============================================================================
-- Evidence для правок данных пользователя (default-FAIL, v1.2).
--
-- Зачем колонка:
--   * карточка HITL должна показывать, какие проверки прошли (цитаты, claims);
--   * approve повторно проверяет те же цитаты по актуальному состоянию данных;
--   * аудит: видно, почему предложение было отклонено/принято.
--
-- `evidence` — JSON-объект с флагами и цитатами; схема валидируется на уровне
-- application, а не в БД.
-- ============================================================================

ALTER TABLE app.proposals
    ADD COLUMN IF NOT EXISTS evidence JSONB NOT NULL DEFAULT '{}'::JSONB;

COMMENT ON COLUMN app.proposals.evidence IS
    'Default-FAIL проверки: structural-флаги, quotes, unsupported_claims, passed.';
