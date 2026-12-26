"""Миграция `349_skill_curator`: порядок, таблицы, ограничения и уведомления."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/349_skill_curator/010_skill_curator.sql')
_PREVIOUS = Path('db/migrations/348_user_triggers/010_user_triggers.sql')
_CATALOG = Path('db/catalog.toml')


def test_skill_curator_migration_sorts_after_348() -> None:
    """Новый домен сортируется после последней миграции `348_user_triggers`."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_skill_curator_migration_declares_control_plane_and_notifications() -> None:
    """Три control-plane таблицы, partial unique active и кумулятивный CHECK уведомлений."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    for table in (
        'app.skill_curator_state',
        'app.skill_curation_jobs',
        'app.skill_proposals',
    ):
        assert f'CREATE TABLE IF NOT EXISTS {table}' in sql
    for fragment in (
        'update_paused',
        'BOOLEAN NOT NULL DEFAULT FALSE',
        "DEFAULT 'patches_only'",
        'DOUBLE PRECISION NOT NULL DEFAULT 0.85',
        "CHECK (automode_scope IN ('patches_only', 'create_and_patch'))",
        'CHECK (automode_min_confidence >= 0.5 AND automode_min_confidence <= 0.99)',
        '"trigger"',
        '"trigger"',
        "CHECK (\"trigger\" IN ('schedule', 'manual', 'cron_trigger'))",
        "status IN ('pending', 'running', 'completed', 'no_changes', 'discarded', 'failed')",
        'skill_curation_jobs_active_uniq',
        "WHERE status IN ('pending', 'running')",
        "CHECK (kind IN ('create', 'update'))",
        "status IN ('pending', 'applying', 'applied', 'rejected', 'rolling_back', 'rolled_back')",
        "auto_mode IN ('disabled', 'allowed', 'blocked', 'error', 'user_edited')",
        "applied_mode IN ('manual', 'auto')",
        'skill_proposals_kind_target_check',
        'UNIQUE (user_id, dedupe_key)',
        'risk_score IS NULL OR (risk_score >= 0 AND risk_score <= 1)',
        "source_conversation_ids TEXT[] NOT NULL DEFAULT '{}'",
        "'skill.proposal_ready'",
        "'skill.auto_applied'",
        "'skill_proposal'",
        "'trigger.awaiting_decision'",
        "'trigger.paused_failures'",
        "'trigger.budget_exhausted'",
        "'memory.updated'",
    ):
        assert fragment in sql, fragment
    assert 'DROP TABLE' not in sql
    assert sql.count('$$') % 2 == 0


def test_catalog_lists_skill_curator_tables() -> None:
    """Каталог содержит все три таблицы как personal derived control plane."""
    catalog = _CATALOG.read_text(encoding='utf-8')

    for table in ('app.skill_curator_state', 'app.skill_curation_jobs', 'app.skill_proposals'):
        assert f"name = '{table}'" in catalog
    assert catalog.count("name = 'app.skill_curator_state'") == 1
    assert catalog.count("name = 'app.skill_curation_jobs'") == 1
    assert catalog.count("name = 'app.skill_proposals'") == 1
