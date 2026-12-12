-- ============================================================================
-- Memory v1: семантическая и эпизодическая память пользователя.
--
-- Принципы:
--   * `app.memories` — единственный authoritative-backend (без Store-копии);
--   * семантика проходит SlotRegistry и подтверждение; inferred не становится
--     текущим значением без действия пользователя;
--   * pinned — признак доставки, а не отдельный kind;
--   * удаление логическое + физическая зачистка content по policy;
--   * аудит (`app.memory_events`) не хранит полный content.
--
-- `memory_epoch` растёт при Forget All; jobs со старой эпохой отбрасываются.
-- ============================================================================

CREATE TABLE IF NOT EXISTS app.memories (
    memory_id           UUID PRIMARY KEY,
    logical_id          UUID NOT NULL,
    revision            INT NOT NULL CHECK (revision > 0),
    user_id             TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    kind                TEXT NOT NULL CHECK (kind IN ('semantic', 'episodic')),
    slot_key            TEXT,
    value               JSONB,
    content             TEXT NOT NULL,
    scope_type          TEXT NOT NULL CHECK (scope_type IN ('global', 'project', 'task')),
    scope_id            TEXT,
    origin_type         TEXT NOT NULL CHECK (
        origin_type IN ('user_message', 'user_ui', 'domain_event')
    ),
    assertion_mode      TEXT NOT NULL CHECK (assertion_mode IN ('explicit', 'inferred', 'derived')),
    confirmation_state  TEXT NOT NULL CHECK (confirmation_state IN ('unreviewed', 'confirmed')),
    status              TEXT NOT NULL CHECK (
        status IN ('candidate', 'active', 'superseded', 'rejected', 'revoked', 'expired')
    ),
    source_refs         JSONB NOT NULL DEFAULT '[]'::JSONB,
    supersedes_id       UUID REFERENCES app.memories (memory_id) ON DELETE SET NULL,
    is_pinned           BOOLEAN NOT NULL DEFAULT FALSE,
    observed_at         TIMESTAMPTZ NOT NULL,
    valid_from          TIMESTAMPTZ,
    valid_to            TIMESTAMPTZ,
    review_after        TIMESTAMPTZ,
    expires_at          TIMESTAMPTZ,
    run_id              TEXT,
    source_segment_id   TEXT,
    extractor_version   TEXT,
    schema_version      INT NOT NULL DEFAULT 1,
    policy_version      TEXT NOT NULL,
    memory_epoch        INT NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at          TIMESTAMPTZ,
    CONSTRAINT memories_valid_period_check CHECK (
        valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from
    ),
    CONSTRAINT memories_pinned_semantic_check CHECK (
        NOT is_pinned OR (kind = 'semantic' AND status = 'active' AND confirmation_state = 'confirmed')
    ),
    CONSTRAINT memories_semantic_slot_check CHECK (
        kind <> 'semantic' OR slot_key IS NOT NULL
    ),
    CONSTRAINT memories_episodic_expiry_check CHECK (
        kind <> 'episodic' OR (status <> 'active' OR expires_at IS NOT NULL)
    ),
    CONSTRAINT memories_candidate_expiry_check CHECK (
        status <> 'candidate' OR expires_at IS NOT NULL
    )
);

-- Одно текущее значение на слот/scope для semantic (set-слоты хранят массив в value).
CREATE UNIQUE INDEX IF NOT EXISTS memories_active_slot_uniq
    ON app.memories (user_id, slot_key, scope_type, COALESCE(scope_id, ''))
    WHERE status = 'active' AND deleted_at IS NULL AND slot_key IS NOT NULL;

-- Идемпотентность извлечения: одно событие + версия экстрактора + слот.
CREATE UNIQUE INDEX IF NOT EXISTS memories_segment_uniq
    ON app.memories (user_id, source_segment_id, extractor_version, COALESCE(slot_key, ''))
    WHERE source_segment_id IS NOT NULL AND deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS memories_current_idx
    ON app.memories (user_id, slot_key, scope_type, COALESCE(scope_id, ''))
    WHERE status = 'active' AND deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS memories_pinned_idx
    ON app.memories (user_id)
    WHERE is_pinned AND status = 'active' AND deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS memories_candidates_idx
    ON app.memories (user_id, created_at DESC)
    WHERE status = 'candidate' AND deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS memories_expiry_idx
    ON app.memories (expires_at)
    WHERE deleted_at IS NULL AND expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS memories_episodic_fts_idx
    ON app.memories USING GIN (to_tsvector('simple', content))
    WHERE kind = 'episodic' AND deleted_at IS NULL;

COMMENT ON TABLE app.memories IS
    'Memory v1: ревизии утверждений; current view = status active + не удалено + не истекло.';

CREATE TABLE IF NOT EXISTS app.memory_user_state (
    user_id         TEXT PRIMARY KEY REFERENCES app.users (user_id) ON DELETE CASCADE,
    memory_revision BIGINT NOT NULL DEFAULT 0 CHECK (memory_revision >= 0),
    memory_epoch    INT NOT NULL DEFAULT 0 CHECK (memory_epoch >= 0),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE app.memory_user_state IS
    'Ревизия/эпоха пользователя: инвалидация pinned-проекции и отбрасывание старых jobs.';

CREATE TABLE IF NOT EXISTS app.memory_events (
    event_id    UUID PRIMARY KEY,
    user_id     TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE,
    memory_id   UUID,
    event_type  TEXT NOT NULL,
    revision    INT,
    memory_epoch INT NOT NULL,
    actor       TEXT NOT NULL,
    metadata    JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS memory_events_user_idx
    ON app.memory_events (user_id, created_at DESC);

COMMENT ON TABLE app.memory_events IS
    'Аудит памяти без полного content: тип события, ревизия, эпоха, безопасные метаданные.';
