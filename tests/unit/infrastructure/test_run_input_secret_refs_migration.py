"""Миграция `343_run_input_secret_refs`: порядок, secret_refs и удаление secrets."""

from __future__ import annotations

from pathlib import Path

_MIGRATION = Path('db/migrations/343_run_input_secret_refs/010_run_input_secret_refs.sql')
_PREVIOUS = Path('db/migrations/342_run_metrics_prompt_cache/010_run_metrics_prompt_cache.sql')


def test_run_input_secret_refs_migration_sorts_after_342() -> None:
    """Новый домен идёт после последней применённой миграции."""
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.is_file()
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_run_input_secret_refs_migration_adds_refs_and_drops_raw_secrets() -> None:
    """Колонка `secret_refs` заменяет legacy `secrets`; raw-значений в схеме нет."""
    sql = _MIGRATION.read_text(encoding='utf-8')

    assert 'ALTER TABLE app.run_inputs' in sql
    assert 'ADD COLUMN IF NOT EXISTS secret_refs JSONB' in sql
    assert "jsonb_typeof(secret_refs) = 'array'" in sql
    assert 'DROP COLUMN IF EXISTS secrets' in sql
    assert 'COMMENT ON COLUMN app.run_inputs.secret_refs' in sql
    assert 'secret_id' in sql
    assert 'binding_key' in sql
