"""Миграция `340_memory_v1_drop`: порядок после 330 и безопасное удаление v1-таблиц."""

from __future__ import annotations

import re
from pathlib import Path

_MIGRATION = Path('db/migrations/340_memory_v1_drop/010_drop_memory_v1.sql')
_PREVIOUS = Path('db/migrations/330_conversation_forks/010_conversation_forks.sql')
_OLD_TABLES = (
    'app.memory_suppressions',
    'app.memory_jobs',
    'app.memory_events',
    'app.memory_user_state',
    'app.memories',
)


def test_memory_v1_drop_migration_sorts_after_previous_release() -> None:
    """Новый домен сортируется после `330_conversation_forks` в порядке runner'а."""
    assert _MIGRATION.is_file()
    assert _PREVIOUS.is_file()
    files = sorted(path.as_posix() for path in Path('db/migrations').glob('*/*.sql'))

    assert _MIGRATION.as_posix() in files
    assert files.index(_MIGRATION.as_posix()) > files.index(_PREVIOUS.as_posix())


def test_memory_v1_drop_migration_drops_all_old_tables_without_cascade() -> None:
    """Пять таблиц Memory v1 удаляются `IF EXISTS` в безопасном порядке и без CASCADE."""
    sql = _MIGRATION.read_text(encoding='utf-8')
    positions = []

    for table in _OLD_TABLES:
        statement = f'DROP TABLE IF EXISTS {table};'
        assert statement in sql, statement
        positions.append(sql.index(statement))
    assert positions == sorted(positions)
    assert re.search(r'DROP\s+TABLE[^;]*CASCADE', sql, re.IGNORECASE) is None
