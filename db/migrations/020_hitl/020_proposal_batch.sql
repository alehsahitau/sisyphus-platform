-- ============================================================================
-- Батчевый HITL: один interrupt LangGraph может содержать несколько tool-call'ов
-- (например, модель предложила правку двух секций профиля). Решения передаются в
-- `Command(resume=...)` позиционно, поэтому proposal'ы должны знать свой batch
-- и порядок внутри него.
-- ============================================================================

ALTER TABLE app.proposals ADD COLUMN IF NOT EXISTS batch_id TEXT NOT NULL DEFAULT '';
ALTER TABLE app.proposals ADD COLUMN IF NOT EXISTS action_index INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS proposals_batch_idx
    ON app.proposals (run_id, batch_id, action_index);

COMMENT ON COLUMN app.proposals.batch_id IS
    'Идентификатор одного interrupt (набора action_requests); решения одного batch уходят вместе.';
COMMENT ON COLUMN app.proposals.action_index IS
    'Позиция в action_requests: порядок решений для Command(resume=...).';
