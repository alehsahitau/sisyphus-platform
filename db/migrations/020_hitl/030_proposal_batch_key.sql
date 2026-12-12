-- ============================================================================
-- Идемпотентность proposals с учётом batch'а.
--
-- Старый ключ `(run_id, proposal_hash)` склеивал одинаковую правку из разных
-- interrupt'ов: решение одного batch'а позиционно применялось к другому.
-- Детерминированный `batch_id` (хэш run_id + tool_call_id) позволяет повтору
-- того же interrupt'а вернуть тот же proposal, а новому interrupt'у — создать свой.
-- ============================================================================

DROP INDEX IF EXISTS app.proposals_run_hash_uniq;

CREATE UNIQUE INDEX IF NOT EXISTS proposals_run_batch_hash_uniq
    ON app.proposals (run_id, batch_id, proposal_hash);
