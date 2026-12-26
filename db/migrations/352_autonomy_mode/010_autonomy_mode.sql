-- AdaptiveAutonomy: пользовательский режим автономии и атрибуция
-- автономных решений HITL в журнале решений (actor_kind/режим/исход).

CREATE TABLE IF NOT EXISTS app.user_autonomy_settings (
    user_id TEXT PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
    mode TEXT NOT NULL DEFAULT 'manual',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT user_autonomy_settings_mode_check CHECK (mode IN ('manual', 'high', 'unattended'))
);

COMMENT ON TABLE app.user_autonomy_settings IS
    'Режим адаптивной автономии пользователя: manual, high или unattended.';
COMMENT ON COLUMN app.user_autonomy_settings.mode IS
    'manual — HITL всегда; high/unattended — авто-резолв не-P0 через decision model.';

ALTER TABLE app.decisions
    ADD COLUMN IF NOT EXISTS actor_kind TEXT NOT NULL DEFAULT 'user',
    ADD COLUMN IF NOT EXISTS autonomy_mode TEXT NULL,
    ADD COLUMN IF NOT EXISTS autonomy_outcome TEXT NULL;

ALTER TABLE app.decisions
    DROP CONSTRAINT IF EXISTS decisions_actor_kind_check;
ALTER TABLE app.decisions
    ADD CONSTRAINT decisions_actor_kind_check
    CHECK (actor_kind IN ('user', 'autonomy'));

ALTER TABLE app.decisions
    DROP CONSTRAINT IF EXISTS decisions_autonomy_consistency_check;
ALTER TABLE app.decisions
    ADD CONSTRAINT decisions_autonomy_consistency_check
    CHECK (
        (actor_kind = 'user' AND autonomy_mode IS NULL AND autonomy_outcome IS NULL)
        OR (
            actor_kind = 'autonomy'
            AND autonomy_mode IN ('high', 'unattended')
            AND autonomy_outcome = 'silent_execute'
        )
    );

COMMENT ON COLUMN app.decisions.actor_kind IS
    'Кто принял решение: user или autonomy (авто-резолв не-P0 decision model).';
COMMENT ON COLUMN app.decisions.autonomy_mode IS
    'Режим автономии (high/unattended) для actor_kind=autonomy; NULL для пользователя.';
COMMENT ON COLUMN app.decisions.autonomy_outcome IS
    'Исход автономного решения: silent_execute; NULL для пользователя.';
