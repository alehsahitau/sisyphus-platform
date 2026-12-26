"""Миграция `352_autonomy_mode`: порядок, схема, CHECK, каталог и удаление аккаунта."""

from __future__ import annotations

from pathlib import Path

from src.infrastructure.persistence.identity.account_data_registry import DELETION_PATHS, DeletionPath

_MIGRATION = Path('db/migrations/352_autonomy_mode/010_autonomy_mode.sql')
_PREVIOUS = Path('db/migrations/351_gearshift/010_gearshift.sql')
_CATALOG = Path('db/catalog.toml')
_REGISTRY = Path('src/infrastructure/persistence/identity/account_data_registry.py')
_RESTORE_DRILL = Path('scripts/db/restore_drill.py')


def _sql() -> str:
    return _MIGRATION.read_text(encoding='utf-8')


def test_autonomy_migration_sorts_after_351_gearshift() -> None:
    """Новый домен сортируется после последней применённой миграции `351_gearshift`."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_migration_creates_settings_table_and_decisions_columns() -> None:
    """Таблица режима, колонки решений, CHECK согласованности и комментарии на месте."""
    sql = _sql()

    assert 'CREATE TABLE IF NOT EXISTS app.user_autonomy_settings' in sql
    assert 'REFERENCES app.users (user_id) ON DELETE CASCADE' in sql
    assert "mode TEXT NOT NULL DEFAULT 'manual'" in sql
    assert "CHECK (mode IN ('manual', 'high', 'unattended'))" in sql
    assert 'ALTER TABLE app.decisions' in sql
    assert "ADD COLUMN IF NOT EXISTS actor_kind TEXT NOT NULL DEFAULT 'user'" in sql
    assert 'ADD COLUMN IF NOT EXISTS autonomy_mode TEXT NULL' in sql
    assert 'ADD COLUMN IF NOT EXISTS autonomy_outcome TEXT NULL' in sql
    assert 'DROP CONSTRAINT IF EXISTS decisions_actor_kind_check' in sql
    assert 'ADD CONSTRAINT decisions_actor_kind_check' in sql
    assert "CHECK (actor_kind IN ('user', 'autonomy'))" in sql
    assert 'DROP CONSTRAINT IF EXISTS decisions_autonomy_consistency_check' in sql
    assert 'ADD CONSTRAINT decisions_autonomy_consistency_check' in sql
    assert "(actor_kind = 'user' AND autonomy_mode IS NULL AND autonomy_outcome IS NULL)" in sql
    assert "actor_kind = 'autonomy'" in sql
    assert "autonomy_mode IN ('high', 'unattended')" in sql
    assert "autonomy_outcome = 'silent_execute'" in sql
    assert 'COMMENT ON TABLE app.user_autonomy_settings' in sql
    assert 'COMMENT ON COLUMN app.user_autonomy_settings.mode' in sql
    assert 'COMMENT ON COLUMN app.decisions.actor_kind' in sql
    assert 'COMMENT ON COLUMN app.decisions.autonomy_mode' in sql
    assert 'COMMENT ON COLUMN app.decisions.autonomy_outcome' in sql
    assert 'DROP TABLE' not in sql
    assert 'CREATE TABLE app.decision_events' not in sql
    assert 'app.decision_events' not in sql


def test_catalog_lists_autonomy_settings_table() -> None:
    """Каталог содержит таблицу режима как T1 system_of_record с каскадом от аккаунта."""
    catalog = _CATALOG.read_text(encoding='utf-8')

    assert catalog.count("name = 'app.user_autonomy_settings'") == 1
    entry_start = catalog.index("name = 'app.user_autonomy_settings'")
    entry = catalog[entry_start : entry_start + 400]
    assert "owner = 'autonomy'" in entry
    assert "tier = 'T1'" in entry
    assert "pii = 'personal'" in entry
    assert "retention = 'account'" in entry
    assert "deletion = 'cascade'" in entry
    assert "source = 'system_of_record'" in entry


def test_account_deletion_registry_cascades_autonomy_settings_from_users() -> None:
    """Таблица удаляется каскадом от `app.users` и входит в реестр удаления."""
    entries = {entry.table: entry for entry in DELETION_PATHS}
    entry = entries['user_autonomy_settings']

    assert entry.path is DeletionPath.CASCADE
    assert entry.parent == 'users'
    assert entry.parent_key == 'user_id'
    assert entry.column == 'user_id'
    assert 'user_autonomy_settings' in _REGISTRY.read_text(encoding='utf-8')


def test_restore_drill_checks_autonomy_settings_table() -> None:
    """Restore drill включает таблицу настроек в критический список."""
    text = _RESTORE_DRILL.read_text(encoding='utf-8')

    assert "'app.user_autonomy_settings'" in text
