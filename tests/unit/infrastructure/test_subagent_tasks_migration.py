"""Миграция `357_subagent_tasks`: порядок, схема, CHECK, каталог и удаление."""

from __future__ import annotations

from pathlib import Path

import scripts.db.db_catalog as catalog_tool
from scripts.db import sql_syntax

from src.infrastructure.persistence.identity.account_data_registry import DELETION_PATHS, DeletionPath

_MIGRATION = Path('db/migrations/357_subagent_tasks/010_subagent_tasks.sql')
_PREVIOUS = Path('db/migrations/355_message_metadata/010_message_metadata.sql')
_CATALOG = Path('db/catalog.toml')
_SECURITY = Path('docs/arch/security.md')
_PERSISTENCE = Path('docs/arch/src_infrastructure_persistence.md')
_RESTORE_DRILL = Path('scripts/db/restore_drill.py')


def _sql() -> str:
    return _MIGRATION.read_text(encoding='utf-8')


def test_subagent_tasks_migration_sorts_after_355_and_parses() -> None:
    """Новый домен сортируется после последней применённой миграции и валиден для SQL-парсера."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())
    sql = _sql()
    sql_syntax.validate_sql_text(sql, source=str(_MIGRATION))
    assert 'DROP TABLE' not in sql
    assert sql.count('$$') % 2 == 0


def test_migration_creates_tables_constraints_and_indexes() -> None:
    """Обе таблицы, FK, CHECK поколений/терминала, индексы и комментарии на месте."""
    sql = _sql()

    assert 'CREATE TABLE IF NOT EXISTS app.subagent_tasks' in sql
    assert 'CREATE TABLE IF NOT EXISTS app.subagent_task_inputs' in sql
    assert 'REFERENCES app.users (user_id) ON DELETE CASCADE' in sql
    assert 'REFERENCES app.conversations (conversation_id) ON DELETE CASCADE' in sql
    assert 'REFERENCES app.subagent_tasks (task_id) ON DELETE CASCADE' in sql
    assert 'task_conversation_id TEXT NOT NULL UNIQUE' in sql
    assert "CHECK (workspace_access IN ('none', 'artifacts', 'exclusive'))" in sql
    assert "CHECK (status IN ('active', 'succeeded', 'failed', 'cancelled', 'expired'))" in sql
    assert "CHECK (cancel_source IS NULL OR cancel_source IN ('model', 'user', 'cascade'))" in sql
    assert 'CHECK (generation >= 1)' in sql
    assert 'CHECK (settled_generation >= 0)' in sql
    assert 'CHECK (delivered_generation >= 0)' in sql
    assert 'CHECK (wake_attempts >= 0)' in sql
    assert 'subagent_tasks_generation_order_check' in sql
    assert 'settled_generation <= generation' in sql
    assert 'delivered_generation <= settled_generation' in sql
    assert 'subagent_tasks_terminal_check' in sql
    assert "(status = 'active' AND finished_at IS NULL)" in sql
    assert 'settled_generation = generation' in sql
    assert 'PRIMARY KEY (task_id, generation)' in sql
    assert 'CONSTRAINT subagent_task_inputs_call_uniq UNIQUE (source_run_id, source_tool_call_id)' in sql
    assert 'run_id TEXT NULL UNIQUE' in sql
    for index in (
        'subagent_tasks_parent_idx',
        'subagent_tasks_active_idx',
        'subagent_tasks_undelivered_idx',
        'subagent_tasks_exclusive_writer_uniq',
    ):
        assert index in sql
    assert "WHERE status = 'active' AND workspace_access = 'exclusive'" in sql
    assert 'COMMENT ON TABLE app.subagent_tasks' in sql
    assert 'COMMENT ON TABLE app.subagent_task_inputs' in sql
    assert 'parent_run_id TEXT NOT NULL' in sql
    assert 'root_run_id TEXT NOT NULL' in sql
    assert 'REFERENCES app.runs' not in sql


def test_migration_extends_conversation_execution_and_notification_checks() -> None:
    """CHECK разговоров, классов запуска и уведомлений расширены кумулятивно."""
    sql = _sql()

    assert 'DROP CONSTRAINT IF EXISTS conversations_kind_check' in sql
    assert "CHECK (conversation_kind IN ('chat', 'research', 'subagent'))" in sql
    assert 'DROP CONSTRAINT IF EXISTS runs_execution_class_check' in sql
    for execution_class in (
        'interactive',
        'goal',
        'watch',
        'research',
        'scheduled',
        'speculative_fork',
        'subagent',
        'subagent_followup',
    ):
        assert f"'{execution_class}'" in sql
    assert 'DROP CONSTRAINT IF EXISTS notifications_kind_check' in sql
    for kind in (
        'goal.ready',
        'memory.updated',
        'trigger.awaiting_decision',
        'trigger.paused_failures',
        'trigger.budget_exhausted',
        'skill.proposal_ready',
        'skill.auto_applied',
        'subagent_task_ready',
    ):
        assert f"'{kind}'" in sql
    assert 'DROP CONSTRAINT IF EXISTS notifications_artifact_type_check' in sql
    for artifact in (
        'goal',
        'memory_revision',
        'user_trigger',
        'skill_proposal',
        'subagent_task',
    ):
        assert f"'{artifact}'" in sql


def test_catalog_and_docs_describe_subagent_tables() -> None:
    """Каталог, реестр PII и retention-таблица включают обе таблицы."""
    catalog = _CATALOG.read_text(encoding='utf-8')
    task_start = catalog.index("name = 'app.subagent_tasks'")
    task_entry = catalog[task_start : task_start + 260]
    input_start = catalog.index("name = 'app.subagent_task_inputs'")
    input_entry = catalog[input_start : input_start + 260]

    assert "owner = 'subagent'" in task_entry
    assert "tier = 'T1'" in task_entry
    assert "pii = 'sensitive'" in task_entry
    assert "retention = 'account'" in task_entry
    assert "deletion = 'explicit'" in task_entry
    assert "source = 'system_of_record'" in task_entry
    assert "owner = 'subagent'" in input_entry
    assert "tier = 'T1'" in input_entry
    assert "pii = 'sensitive'" in input_entry
    assert "retention = 'account'" in input_entry
    assert "deletion = 'cascade'" in input_entry
    assert catalog_tool.collect_problems() == []

    security = _SECURITY.read_text(encoding='utf-8')
    assert 'app.subagent_tasks' in security
    assert 'app.subagent_task_inputs' in security
    persistence = _PERSISTENCE.read_text(encoding='utf-8')
    assert 'app.subagent_tasks' in persistence
    assert 'app.subagent_task_inputs' in persistence


def test_account_deletion_registry_and_restore_drill_cover_subagent_tables() -> None:
    """Задача удаляется по `user_id`, входы — каскадом от задачи; drill их проверяет."""
    entries = {entry.table: entry for entry in DELETION_PATHS}

    task = entries['subagent_tasks']
    assert task.path is DeletionPath.DELETE
    assert task.column == 'user_id'
    inputs = entries['subagent_task_inputs']
    assert inputs.path is DeletionPath.CASCADE
    assert inputs.parent == 'subagent_tasks'
    assert inputs.parent_key == 'task_id'
    assert inputs.column == 'task_id'
    drill = _RESTORE_DRILL.read_text(encoding='utf-8')
    assert "'app.subagent_tasks'" in drill
    assert "'app.subagent_task_inputs'" in drill
