"""Контракт миграции 348: таблицы, ограничения и расширение существующих CHECK."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/348_user_triggers/010_user_triggers.sql')


def _sql() -> str:
    return _MIGRATION.read_text(encoding='utf-8')


def test_migration_creates_trigger_tables_constraints_and_indexes() -> None:
    """Таблицы, уникальность имени/срабатывания и обязательные индексы на месте."""
    sql = _sql()

    assert _MIGRATION.parent.name.startswith('348_')
    assert 'CREATE TABLE IF NOT EXISTS app.user_triggers' in sql
    assert 'CREATE TABLE IF NOT EXISTS app.trigger_runs' in sql
    assert 'REFERENCES app.users (user_id) ON DELETE CASCADE' in sql
    assert 'REFERENCES app.user_triggers (trigger_id) ON DELETE CASCADE' in sql
    assert 'REFERENCES app.runs (run_id) ON DELETE SET NULL' in sql
    assert 'UNIQUE (user_id, name)' in sql
    assert 'UNIQUE (trigger_id, scheduled_for)' in sql
    assert 'interval_seconds >= 900' in sql
    assert 'max_runs_per_day >= 1 AND max_runs_per_day <= 96' in sql
    assert 'CREATE INDEX IF NOT EXISTS user_triggers_user_updated_idx' in sql
    assert 'CREATE INDEX IF NOT EXISTS user_triggers_due_idx' in sql
    assert 'WHERE enabled AND next_fire_at IS NOT NULL' in sql
    assert 'CREATE INDEX IF NOT EXISTS trigger_runs_user_created_idx' in sql
    assert 'CREATE INDEX IF NOT EXISTS trigger_runs_status_idx' in sql


def test_migration_extends_runs_and_notifications_checks_cumulatively() -> None:
    """Класс scheduled и trigger-уведомления добавлены без потери прежних значений."""
    sql = _sql()

    assert "execution_class IN ('interactive', 'goal', 'watch', 'research', 'scheduled')" in sql
    for kind in (
        'goal.ready',
        'memory.updated',
        'trigger.awaiting_decision',
        'trigger.paused_failures',
        'trigger.budget_exhausted',
    ):
        assert f"'{kind}'" in sql
    for artifact in ('goal', 'memory_revision', 'user_trigger'):
        assert f"'{artifact}'" in sql
    assert "'watch.delta'" not in sql
