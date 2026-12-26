-- SmartSteerTriage: предложение отдельной ветки по сообщению активного запуска.
-- Текст хранится только до решения владельца; после решения строка обнуляется.

CREATE TABLE IF NOT EXISTS app.steer_branch_proposals (
    proposal_id UUID PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES app.conversations (conversation_id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES app.runs (run_id) ON DELETE CASCADE,
    content TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL,
    content_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'enqueued', 'dismissed', 'expired')),
    resolved_conversation_id TEXT NULL REFERENCES app.conversations (conversation_id) ON DELETE SET NULL,
    resolved_run_id TEXT NULL REFERENCES app.runs (run_id) ON DELETE SET NULL,
    resolved_message_id TEXT NULL REFERENCES app.run_messages (message_id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ NULL,
    CONSTRAINT steer_branch_proposals_idempotency_uniq UNIQUE (run_id, idempotency_key),
    CONSTRAINT steer_branch_proposals_status_content_check CHECK (
        (status = 'pending' AND length(content) > 0 AND decided_at IS NULL)
        OR (status <> 'pending' AND content = '' AND decided_at IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS steer_branch_proposals_user_conversation_idx
    ON app.steer_branch_proposals (user_id, conversation_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS steer_branch_proposals_run_status_idx
    ON app.steer_branch_proposals (run_id, status);

CREATE INDEX IF NOT EXISTS steer_branch_proposals_pending_idx
    ON app.steer_branch_proposals (run_id, created_at)
    WHERE status = 'pending';

COMMENT ON TABLE app.steer_branch_proposals IS
    'Durable-предложения отдельной ветки SmartSteerTriage: pending-текст очищается после решения.';

COMMENT ON COLUMN app.steer_branch_proposals.content IS
    'Исходный текст сообщения до решения владельца; после решения/отклонения пустая строка.';

COMMENT ON COLUMN app.steer_branch_proposals.content_fingerprint IS
    'SHA-256 нормализованного текста для сверки повтора idempotency_key.';
