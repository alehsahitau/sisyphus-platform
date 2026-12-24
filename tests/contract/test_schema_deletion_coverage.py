"""Контракт покрытия удаления: у каждой user-таблицы объявлен путь удаления.

Тест парсит `CREATE TABLE app.*` в миграциях и вычисляет user-связанность:
явная колонка `user_id`/`owner_user_id` либо FK-путь до такой таблицы. Источник
истины о путях удаления — реестр адаптера, из которого строится и `DELETE`-набор.
Новая таблица с данными пользователя без объявленного пути валит gate, а не
обходит его молча.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from src.infrastructure.persistence.identity.account_data_registry import (
    DELETION_PATHS,
    RETAINED_TABLES,
    DeletionPath,
    delete_tables,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_MIGRATIONS = Path(__file__).resolve().parents[2] / 'db' / 'migrations'
_CREATE_TABLE = re.compile(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?app\.([a-z_][a-z0-9_]*)\s*\(', re.IGNORECASE)
_DROP_TABLE = re.compile(r'DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?app\.([a-z_][a-z0-9_]*)', re.IGNORECASE)
_REFERENCES = re.compile(r'REFERENCES\s+app\.([a-z_][a-z0-9_]*)', re.IGNORECASE)
_COMMENT = re.compile(r'--[^\n]*')
_COLUMN = re.compile(r'^\s*([a-z_][a-z0-9_]*)\s', re.IGNORECASE)
_NON_COLUMN_STARTS = frozenset({'CONSTRAINT', 'PRIMARY', 'UNIQUE', 'CHECK', 'FOREIGN', 'EXCLUDE'})
_USER_COLUMNS = frozenset({'user_id', 'owner_user_id'})


def _sql_files() -> list[Path]:
    """Вернуть все SQL-миграции в порядке применения."""
    return sorted(_MIGRATIONS.glob('*/*.sql'))


def _table_blocks(sql: str) -> Iterator[tuple[str, str]]:
    """Разобрать `CREATE TABLE app.* (...)` с балансировкой скобок тела."""
    for match in _CREATE_TABLE.finditer(sql):
        start = match.end()
        depth = 1
        index = start
        while index < len(sql) and depth > 0:
            char = sql[index]
            if char == '(':
                depth += 1
            elif char == ')':
                depth -= 1
            index += 1
        yield match.group(1).lower(), sql[start : index - 1]


def _columns(body: str) -> set[str]:
    """Вернуть имена колонок таблицы без table-level constraints."""
    names: set[str] = set()
    for line in body.splitlines():
        match = _COLUMN.match(line)
        if match is None:
            continue
        name = match.group(1)
        if name.upper() in _NON_COLUMN_STARTS:
            continue
        names.add(name.lower())
    return names


def _schema() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Собрать `(колонки по таблицам, FK-родители по таблицам)` с учётом DROP TABLE.

    Миграции обходятся в порядке применения: удалённая таблица исчезает из
    схемы и не обязана иметь путь удаления в реестре аккаунта.
    """
    columns: dict[str, set[str]] = {}
    references: dict[str, set[str]] = {}
    for path in _sql_files():
        sql = _COMMENT.sub('', path.read_text(encoding='utf-8'))
        for table, body in _table_blocks(sql):
            columns.setdefault(table, set()).update(_columns(body))
            parents = {parent.lower() for parent in _REFERENCES.findall(body)}
            if parents:
                references.setdefault(table, set()).update(parents)
        for table in _DROP_TABLE.findall(sql):
            columns.pop(table.lower(), None)
            references.pop(table.lower(), None)
    return columns, references


def _user_related(columns: dict[str, set[str]], references: dict[str, set[str]]) -> set[str]:
    """Вычислить таблицы, достижимые до явной user-колонки по FK-путям."""
    related = {table for table, names in columns.items() if names & _USER_COLUMNS}
    changed = True
    while changed:
        changed = False
        for table, parents in references.items():
            if table in related:
                continue
            if parents & related:
                related.add(table)
                changed = True
    return related


def test_every_user_table_has_declared_deletion_path() -> None:
    """Каждая user-таблица либо удаляется, либо явно сохранена как tombstone."""
    columns, references = _schema()
    related = _user_related(columns, references)
    declared = {entry.table for entry in DELETION_PATHS}

    missing = sorted(related - declared)
    assert not missing, f'user-таблицы без объявленного пути удаления: {missing}'

    undeclared = sorted(set(columns) - declared)
    assert not undeclared, f'таблицы схемы app вне реестра удаления: {undeclared}'

    stale = sorted(declared - set(columns))
    assert not stale, f'реестр ссылается на несуществующие таблицы: {stale}'

    retained_unknown = sorted(RETAINED_TABLES - related)
    assert not retained_unknown, f'tombstone-таблицы должны быть user-связанными: {retained_unknown}'


def test_delete_paths_match_schema_columns() -> None:
    """Путь `DELETE`/`CASCADE` ссылается на существующую колонку и родителя."""
    columns, _references = _schema()
    for entry in DELETION_PATHS:
        if entry.path is DeletionPath.RETAINED:
            continue
        assert entry.column in columns[entry.table], f'{entry.table}: нет колонки {entry.column}'
        if entry.path is DeletionPath.CASCADE:
            assert entry.parent in columns, f'{entry.table}: неизвестный родитель {entry.parent}'
            assert entry.parent not in RETAINED_TABLES, f'{entry.table}: каскад от tombstone невозможен'
            assert entry.parent_key in columns[entry.parent or ''], (
                f'{entry.table}: у родителя {entry.parent} нет колонки {entry.parent_key}'
            )


def test_required_tables_are_deleted_before_users() -> None:
    """`app.users` удаляется последней, чтобы FK-каскады успели сработать."""
    tables = delete_tables()
    assert tables[-1] == 'users'
    assert {'user_llm_providers', 'web_search_usage'} <= set(tables)
    assert {'conversations', 'runs', 'sessions'} <= set(tables)


def test_dropped_tables_are_not_required_in_schema_registry() -> None:
    """Memory v1 удалена миграцией 340: её таблиц нет в схеме и реестре удаления."""
    columns, _references = _schema()
    removed = {'memories', 'memory_user_state', 'memory_events', 'memory_jobs', 'memory_suppressions'}
    assert removed.isdisjoint(columns)
    assert removed.isdisjoint({entry.table for entry in DELETION_PATHS})
