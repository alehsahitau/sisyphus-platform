"""Контракт версии схемы: ожидание сборки и порядок ledger совпадают.

Readiness доверяет сортировке путей миграций. Поэтому домены и файлы обязаны
иметь трёхзначные числовые префиксы: только тогда лексикографический порядок
`<NNN_домен>/<NNN_файл>.sql` совпадает с порядком применения в `db_manager.sh`.
Уникальность префиксов не даёт двум миграциям делить место в истории, а
проверка нормализации ledger исключает расхождение форматов `db/migrations/...`
и `<NNN_домен>/...`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.agent_core.persistence.schema_version import (
    MIGRATIONS_DIR,
    SchemaVersionError,
    expected_schema_head,
    migration_files,
    normalize_ledger_path,
    repository_root,
)

_ROOT = repository_root() / Path(MIGRATIONS_DIR)
_DOMAIN = re.compile(r'^(\d{3})_[a-z0-9_]+$')
_MIGRATION = re.compile(r'^(\d{3})_[a-z0-9_]+\.sql$')


def _files_on_disk() -> tuple[str, ...]:
    """Независимо от модуля собрать относительные пути миграций."""
    return tuple(path.relative_to(_ROOT).as_posix() for path in sorted(_ROOT.glob('*/*.sql')))


def test_expected_head_is_last_migration_file() -> None:
    """Ожидаемая версия — последний файл `db/migrations/*/*.sql`."""
    files = _files_on_disk()

    assert files, 'в сборке нет миграций'
    assert expected_schema_head() == files[-1]
    assert migration_files() == files


def test_expected_head_has_domain_and_order_prefixes() -> None:
    """Версия разбирается как `<NNN_домен>/<NNN_файл>.sql`."""
    domain, filename = expected_schema_head().split('/')

    assert _DOMAIN.match(domain), f'домен без трёхзначного префикса: {domain}'
    assert _MIGRATION.match(filename), f'файл без трёхзначного префикса: {filename}'


def test_migration_paths_are_unique_and_lexicographically_ordered() -> None:
    """Нет дублей путей, а лексикографическая сортировка совпадает с числовой."""
    files = migration_files()

    assert len(files) == len(set(files)), 'пути миграций повторяются'
    numeric = sorted(
        files,
        key=lambda item: (
            int(item.split('/')[0].split('_', maxsplit=1)[0]),
            int(item.split('/')[1].split('_', maxsplit=1)[0]),
        ),
    )
    assert files == tuple(numeric), 'порядок путей расходится с числовыми префиксами'


def test_domain_and_file_prefixes_are_unique() -> None:
    """Префикс домена и порядковый номер файла внутри домена уникальны."""
    files_by_domain: dict[str, list[str]] = {}
    for relative in migration_files():
        domain, filename = relative.split('/')
        assert _DOMAIN.match(domain), f'некорректный домен: {domain}'
        assert _MIGRATION.match(filename), f'некорректная миграция: {filename}'
        files_by_domain.setdefault(domain, []).append(filename.split('_', maxsplit=1)[0])

    domain_prefixes = [domain.split('_', maxsplit=1)[0] for domain in files_by_domain]
    assert len(set(domain_prefixes)) == len(domain_prefixes), f'префиксы доменов повторяются: {domain_prefixes}'

    for domain, prefixes in files_by_domain.items():
        duplicates = {prefix for prefix in prefixes if prefixes.count(prefix) > 1}
        assert not duplicates, f'порядковые номера повторяются в {domain}: {sorted(duplicates)}'


def test_expected_head_is_deterministic_across_calls() -> None:
    """Повторные вызовы возвращают одну версию: константа не кэширует устаревшее значение."""
    assert {expected_schema_head() for _ in range(3)} == {_files_on_disk()[-1]}


@pytest.mark.parametrize(
    ('ledger_path', 'expected'),
    [
        ('db/migrations/182_deletion/010_deleted_users.sql', '182_deletion/010_deleted_users.sql'),
        ('db\\migrations\\182_deletion\\010_deleted_users.sql', '182_deletion/010_deleted_users.sql'),
        ('./db/migrations/182_deletion/010_deleted_users.sql', '182_deletion/010_deleted_users.sql'),
        ('182_deletion/010_deleted_users.sql', '182_deletion/010_deleted_users.sql'),
        ('other/place.sql', 'other/place.sql'),
    ],
)
def test_ledger_path_normalization_matches_expected_format(ledger_path: str, expected: str) -> None:
    """Путь ledger приводится к формату `expected_schema_head()`."""
    assert normalize_ledger_path(ledger_path) == expected


def test_missing_migrations_directory_is_explicit_error(tmp_path: Path) -> None:
    """Отсутствие `db/migrations` в образе — ошибка, а не пустая версия."""
    with pytest.raises(SchemaVersionError, match='не найден'):
        expected_schema_head(tmp_path / 'absent')


def test_empty_migrations_directory_is_explicit_error(tmp_path: Path) -> None:
    """Пустой каталог миграций не считается валидной сборкой."""
    empty = tmp_path / 'db' / 'migrations'
    empty.mkdir(parents=True)

    with pytest.raises(SchemaVersionError, match='пуст'):
        migration_files(empty)
