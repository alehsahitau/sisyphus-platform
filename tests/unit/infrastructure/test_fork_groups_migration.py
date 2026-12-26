"""Миграция `353_fork_groups`: порядок, схема, CHECK, каталог и удаление аккаунта."""

from __future__ import annotations

from pathlib import Path

import scripts.db.db_catalog as catalog_tool

from src.infrastructure.persistence.identity.account_data_registry import DELETION_PATHS, DeletionPath

_MIGRATION = Path('db/migrations/353_fork_groups/010_fork_groups.sql')
_PREVIOUS = Path('db/migrations/352_autonomy_mode/010_autonomy_mode.sql')
_CATALOG = Path('db/catalog.toml')
_REGISTRY = Path('src/infrastructure/persistence/identity/account_data_registry.py')
_RESTORE_DRILL = Path('scripts/db/restore_drill.py')
_SECURITY = Path('docs/arch/security.md')
_PERSISTENCE = Path('docs/arch/src_infrastructure_persistence.md')


def _sql() -> str:
    return _MIGRATION.read_text(encoding='utf-8')


def test_fork_groups_migration_sorts_after_352_autonomy_mode() -> None:
    """Новый домен обязан сортироваться после последней применённой миграции."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_migration_creates_groups_and_branches_with_constraints() -> None:
    """Таблицы, уникальности, CHECK статусов/видов и расширение execution_class на месте."""
    sql = _sql()

    assert 'CREATE TABLE IF NOT EXISTS app.fork_groups' in sql
    assert 'CREATE TABLE IF NOT EXISTS app.fork_group_branches' in sql
    assert 'REFERENCES app.users (user_id) ON DELETE CASCADE' in sql
    assert 'REFERENCES app.conversations (conversation_id) ON DELETE CASCADE' in sql
    assert "CHECK (kind IN ('proposal', 'speculative'))" in sql
    assert (
        "CHECK (status IN ('proposed', 'dismissed', 'accepted', 'running', 'adjudicating', 'decided', 'tied', 'failed'))"
        in sql
    )
    assert "CHECK (suggestion IN ('propose_fork', 'speculative_auto_fork'))" in sql
    assert "adjudication IS NULL OR jsonb_typeof(adjudication) = 'object'" in sql
    assert 'CONSTRAINT fork_groups_source_run_uniq UNIQUE (source_run_id)' in sql
    assert 'CONSTRAINT fork_group_branches_group_index_uniq UNIQUE (group_id, branch_index)' in sql
    assert 'CONSTRAINT fork_group_branches_conversation_uniq UNIQUE (conversation_id)' in sql
    assert 'CONSTRAINT fork_group_branches_run_uniq UNIQUE (run_id)' in sql
    assert 'CHECK (branch_index BETWEEN 0 AND 1)' in sql
    assert "CHECK (strategy IN ('direct', 'alternative'))" in sql
    assert 'adopted_at TIMESTAMPTZ NULL' in sql
    assert 'fork_groups_user_conversation_idx' in sql
    assert 'fork_groups_active_idx' in sql
    assert 'ALTER TABLE app.runs DROP CONSTRAINT IF EXISTS runs_execution_class_check' in sql
    assert (
        "CHECK (execution_class IN ('interactive', 'goal', 'watch', 'research', 'scheduled', 'speculative_fork'))"
        in sql
    )
    assert 'DROP TABLE' not in sql
    assert 'app.decision_events' not in sql
    assert 'COMMENT ON TABLE app.fork_groups' in sql
    assert 'COMMENT ON TABLE app.fork_group_branches' in sql
    assert 'COMMENT ON COLUMN app.fork_groups.source_excerpt' in sql
    assert 'COMMENT ON COLUMN app.fork_group_branches.adopted_at' in sql


def test_migration_status_consistency_allows_cas_transitions() -> None:
    """CHECK согласованности покрывает proposal, running/adjudicating, decided/tied/failed."""
    sql = _sql()

    assert "status = 'proposed' AND decided_at IS NULL AND finished_at IS NULL" in sql
    assert "status IN ('dismissed', 'accepted') AND decided_at IS NOT NULL" in sql
    assert "status IN ('running', 'adjudicating') AND finished_at IS NULL" in sql
    assert "status = 'decided' AND finished_at IS NOT NULL AND winner_branch_id IS NOT NULL" in sql
    assert "status = 'tied' AND finished_at IS NOT NULL AND winner_branch_id IS NULL" in sql
    assert "status = 'failed' AND finished_at IS NOT NULL AND winner_branch_id IS NULL" in sql


def test_catalog_lists_fork_tables_with_lifecycle() -> None:
    """Каталог описывает обе таблицы, их PII/retention и проходит сверку."""
    catalog = _CATALOG.read_text(encoding='utf-8')
    group_start = catalog.index("name = 'app.fork_groups'")
    group_entry = catalog[group_start : group_start + 260]
    branch_start = catalog.index("name = 'app.fork_group_branches'")
    branch_entry = catalog[branch_start : branch_start + 260]

    assert "owner = 'fork'" in group_entry
    assert "tier = 'T1'" in group_entry
    assert "pii = 'sensitive'" in group_entry
    assert "retention = 'account'" in group_entry
    assert "deletion = 'cascade'" in group_entry
    assert "source = 'system_of_record'" in group_entry
    assert "owner = 'fork'" in branch_entry
    assert "tier = 'T2'" in branch_entry
    assert "pii = 'personal'" in branch_entry
    assert "retention = 'account'" in branch_entry
    assert "deletion = 'cascade'" in branch_entry
    assert "source = 'derived'" in branch_entry
    assert catalog_tool.collect_problems() == []


def test_account_deletion_registry_cascades_from_users_and_groups() -> None:
    """`fork_groups` уходит каскадом от пользователя, ветки — от группы."""
    entries = {entry.table: entry for entry in DELETION_PATHS}

    assert entries['fork_groups'].path is DeletionPath.CASCADE
    assert entries['fork_groups'].parent == 'users'
    assert entries['fork_groups'].column == 'user_id'
    assert entries['fork_group_branches'].path is DeletionPath.CASCADE
    assert entries['fork_group_branches'].parent == 'fork_groups'
    assert entries['fork_group_branches'].column == 'group_id'
    assert 'fork_group_branches' in _REGISTRY.read_text(encoding='utf-8')


def test_restore_drill_and_docs_include_fork_tables() -> None:
    """Restore drill и документация упоминают критические таблицы и выдержку."""
    drill = _RESTORE_DRILL.read_text(encoding='utf-8')
    assert "'app.fork_groups'" in drill
    assert "'app.fork_group_branches'" in drill
    security = _SECURITY.read_text(encoding='utf-8')
    assert 'app.fork_groups' in security
    assert 'app.fork_group_branches' in security
    persistence = _PERSISTENCE.read_text(encoding='utf-8')
    assert 'app.fork_groups' in persistence
    assert 'app.fork_group_branches' in persistence
