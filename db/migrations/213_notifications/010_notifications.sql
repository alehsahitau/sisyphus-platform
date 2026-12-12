-- Уведомления пользователя: транспорт значимых событий, а не источник истины.
-- Ссылка на артефакт хранится парой (artifact_type, artifact_id); FK появится
-- вместе с таблицами целей и подписок, до этого каскад обеспечивает вызывающий слой.

CREATE TABLE IF NOT EXISTS app.notifications (
    notification_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    artifact_type TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    read_at TIMESTAMPTZ,
    CONSTRAINT notifications_kind_check CHECK (
        kind IN ('goal.ready')
    ),
    CONSTRAINT notifications_artifact_type_check CHECK (
        artifact_type IN ('goal')
    )
);

-- Список владельца от новых к старым: пагинация по (created_at, notification_id).
CREATE INDEX IF NOT EXISTS notifications_user_cursor_idx
    ON app.notifications (user_id, created_at DESC, notification_id DESC);

-- Счётчик непрочитанного читает только непрочитанные строки владельца.
CREATE INDEX IF NOT EXISTS notifications_user_unread_idx
    ON app.notifications (user_id)
    WHERE read_at IS NULL;
