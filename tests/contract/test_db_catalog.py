"""Контракт единого каталога данных `db/catalog.toml`.

Каталог — источник истины о владельце, уровне данных, классе PII, retention и
пути удаления таблиц `app.*` и `langgraph.*`. Тест падает, если новая таблица
появилась в SQL без записи в каталоге, если запись ссылается на несуществующую
таблицу, если значения полей вне закрытых наборов или если путь удаления
разошёлся с `account_data_registry`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import scripts.db.db_catalog as catalog_tool

from src.infrastructure.config.retention import RETENTION_DURATION_KEYS, RETENTION_NOTES
from src.infrastructure.persistence.identity.account_data_registry import (
    DELETION_PATHS,
    DeletionPath,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_APP_PREFIX = 'app.'
_LANGGRAPH_PREFIX = 'langgraph.'
_REQUIRED_LIFECYCLE_TIERS = frozenset({'T1', 'T2'})


def test_catalog_file_exists() -> None:
    """Каталог — обязательный артефакт, а не опциональная справка."""
    assert catalog_tool.CATALOG_PATH.is_file(), f'нет каталога данных: {catalog_tool.CATALOG_PATH}'


def test_every_schema_table_is_catalogued() -> None:
    """Набор таблиц каталога совпадает с таблицами из миграций и bootstrap."""
    entries = catalog_tool.load_catalog()
    schema = catalog_tool.schema_tables()
    expected = {f'{_APP_PREFIX}{table}' for table in schema.get('app', set())}
    expected |= {f'{_LANGGRAPH_PREFIX}{table}' for table in schema.get('langgraph', set())}
    actual = {entry.name for entry in entries}

    assert actual == expected, (
        f'каталог расходится со схемой: missing={sorted(expected - actual)}, unknown={sorted(actual - expected)}'
    )


def test_catalog_fields_have_valid_values() -> None:
    """Уровень, PII, источник, владелец, retention и удаление — из закрытых наборов."""
    problems = catalog_tool.validate_entries(catalog_tool.load_catalog())

    assert not problems, '\n'.join(problems)


def test_public_schema_is_not_catalogued() -> None:
    """`public.*` — временные дубли LangGraph, каталог их не описывает."""
    names = {entry.name for entry in catalog_tool.load_catalog()}

    assert not {name for name in names if name.startswith('public.')}, 'public.* не должен входить в каталог'


def test_system_of_record_and_execution_state_declare_lifecycle() -> None:
    """У T1/T2 всегда объявлены срок хранения и путь удаления."""
    entries = catalog_tool.load_catalog()
    incomplete = [
        entry.name
        for entry in entries
        if entry.tier in _REQUIRED_LIFECYCLE_TIERS and (not entry.retention or not entry.deletion)
    ]

    assert not incomplete, f'T1/T2 без retention или deletion: {incomplete}'


def test_langgraph_tables_are_derived_execution_state() -> None:
    """Таблицы LangGraph принадлежат persistence и регенерируются из T1."""
    graph_entries = [entry for entry in catalog_tool.load_catalog() if entry.name.startswith(_LANGGRAPH_PREFIX)]

    assert graph_entries, 'в каталоге нет таблиц langgraph.*'
    for entry in graph_entries:
        assert entry.tier == 'T2', f'{entry.name}: ожидался T2'
        assert entry.source == 'derived', f'{entry.name}: ожидался derived'
        assert entry.owner == catalog_tool.LANGGRAPH_OWNER, f'{entry.name}: ожидался владелец persistence'


def test_ui_retention_notes_match_catalog() -> None:
    """Сроки, показанные в интерфейсе, совпадают с каталогом данных."""
    entries = {entry.name: entry for entry in catalog_tool.load_catalog()}
    for note in RETENTION_NOTES:
        assert note.table in entries, f'нет таблицы каталога {note.table}'
        assert entries[note.table].retention == note.retention, (
            f'{note.table}: в UI {note.retention}, в каталоге {entries[note.table].retention}'
        )
        assert note.retention in RETENTION_DURATION_KEYS, f'нет подписи для срока {note.retention}'
        assert note.label_key


def test_account_deletion_registry_matches_catalog() -> None:
    """`app.*` с объявленным удалением совпадает с реестром удаления аккаунта."""
    entries = {entry.name: entry for entry in catalog_tool.load_catalog() if entry.name.startswith(_APP_PREFIX)}
    declared = {f'{_APP_PREFIX}{path.table}': path for path in DELETION_PATHS}

    assert set(entries) == set(declared), (
        f'реестр удаления расходится с каталогом: missing={sorted(set(entries) - set(declared))}, '
        f'unknown={sorted(set(declared) - set(entries))}'
    )
    for name, entry in entries.items():
        path = declared[name].path
        if path is DeletionPath.RETAINED:
            assert entry.deletion.startswith('retained:'), f'{name}: tombstone должен быть retained'
        else:
            expected = 'cascade' if path is DeletionPath.CASCADE else 'explicit'
            assert entry.deletion == expected, f'{name}: каталог обещает {entry.deletion}, реестр — {expected}'


def test_graph_pii_has_sweep_path() -> None:
    """PII в `langgraph.*` удаляется не только retention, но и sweep'ом аккаунта."""
    graph_pii = [
        entry
        for entry in catalog_tool.load_catalog()
        if entry.name.startswith(_LANGGRAPH_PREFIX) and entry.pii != 'none'
    ]

    assert graph_pii, 'в каталоге нет PII-таблиц langgraph.*'
    for entry in graph_pii:
        assert entry.deletion == 'sweep', f'{entry.name}: ожидался путь удаления sweep'


def test_schema_tables_honours_drop_table_in_path_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`DROP TABLE [IF EXISTS]` снимает таблицу из итоговой схемы в порядке путей."""
    # Arrange: create в раннем файле, drop в позднем и повторный drop без create.
    bootstrap = tmp_path / 'bootstrap'
    migrations = tmp_path / 'migrations'
    bootstrap.mkdir()
    migrations.mkdir()
    (bootstrap / '010_langgraph.sql').write_text(
        'CREATE TABLE langgraph.checkpoints (id TEXT);',
        encoding='utf-8',
    )
    (migrations / '080_domain.sql').write_text(
        'CREATE TABLE app.removed (id TEXT);\nCREATE TABLE app.kept (id TEXT);',
        encoding='utf-8',
    )
    (migrations / '340_drop.sql').write_text(
        'DROP TABLE IF EXISTS app.removed;\nDROP TABLE IF EXISTS app.never_created;',
        encoding='utf-8',
    )
    monkeypatch.setattr(catalog_tool, 'SCHEMA_SOURCES', (migrations, bootstrap))

    # Act
    schema = catalog_tool.schema_tables()

    # Assert
    assert schema == {'app': {'kept'}, 'langgraph': {'checkpoints'}}
