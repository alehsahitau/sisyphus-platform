"""Миграция `341_user_secrets_vault`: порядок, схема и путь удаления."""

from __future__ import annotations

from pathlib import Path

from src.infrastructure.persistence.identity.account_data_registry import DELETION_PATHS, DeletionPath

_MIGRATION = Path('db/migrations/341_user_secrets_vault/010_user_secrets_vault.sql')
_PREVIOUS = Path('db/migrations/340_memory_v1_drop/010_drop_memory_v1.sql')
_NEXT = Path('db/migrations/342_run_metrics_prompt_cache/010_run_metrics_prompt_cache.sql')


def test_user_secrets_migration_sorts_between_340_and_342() -> None:
    """Домен 341 идёт после 340 и до 342 в глобальном порядке runner'а."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert _NEXT.is_file()
    assert files.index(_PREVIOUS.as_posix()) < files.index(_MIGRATION.as_posix()) < files.index(_NEXT.as_posix())


def test_user_secrets_migration_declares_envelope_and_active_binding_index() -> None:
    """Таблица хранит конверт и метаданные, ids — TEXT с FK на пользователя."""
    # Arrange + Act
    sql = _MIGRATION.read_text(encoding='utf-8')

    # Assert
    assert 'CREATE TABLE IF NOT EXISTS app.user_secrets' in sql
    for fragment in (
        'secret_id TEXT PRIMARY KEY',
        'user_id TEXT NOT NULL REFERENCES app.users (user_id) ON DELETE CASCADE',
        "CHECK (scope IN ('llm_provider', 'user_mcp', 'webhook', 'integration'))",
        'binding_key TEXT NOT NULL',
        'display_hint TEXT NOT NULL CHECK (length(display_hint) <= 12)',
        'ciphertext BYTEA NOT NULL',
        'nonce BYTEA NOT NULL',
        'wrapped_dek BYTEA NOT NULL',
        'kek_version SMALLINT NOT NULL CHECK (kek_version >= 1)',
        "allowed_hosts TEXT[] NOT NULL DEFAULT '{}'",
        'last_used_at TIMESTAMPTZ',
        'revoked_at TIMESTAMPTZ',
        'ON app.user_secrets (user_id, scope, binding_key)',
        'WHERE revoked_at IS NULL',
        'ON app.user_secrets (user_id, updated_at DESC)',
    ):
        assert fragment in sql, fragment
    assert sql.count('$$') % 2 == 0


def test_user_secrets_has_explicit_account_deletion_before_users() -> None:
    """Секреты удаляются явным DELETE раньше строки пользователя."""
    delete_order = [entry.table for entry in DELETION_PATHS if entry.path is DeletionPath.DELETE]

    assert 'user_secrets' in delete_order
    assert delete_order.index('user_secrets') < delete_order.index('users')
