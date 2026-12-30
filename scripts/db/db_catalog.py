"""Единый каталог данных PostgreSQL и его сверка с SQL и документацией.

Источник истины о владельце, уровне данных, классе PII, retention и пути
удаления — `db/catalog.toml`. Скрипт проверяет:

* каждая таблица `app.*` и `langgraph.*`, созданная миграциями или bootstrap,
  описана в каталоге, и в каталоге нет лишних таблиц;
* значения полей входят в закрытые наборы (уровень, класс PII, источник,
  владелец, retention, путь удаления);
* сроки и пути удаления отражены в реестре PII `docs/arch/security.md`,
  retention-таблице `docs/arch/src_infrastructure_persistence.md` и
  пользовательской справке `docs/user/09-settings.md`.

Сверка документации идёт по именам таблиц и меткам сроков, а не по полному
тексту: документ может объяснять политику своими словами, но не может забыть
таблицу или срок.

Запуск:
    uv run python scripts/db/db_catalog.py --check
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts._bootstrap import REPO_ROOT

CATALOG_PATH = REPO_ROOT / 'db' / 'catalog.toml'
SCHEMA_SOURCES = (REPO_ROOT / 'db' / 'migrations', REPO_ROOT / 'db' / 'bootstrap')
SECURITY_DOC = REPO_ROOT / 'docs' / 'arch' / 'security.md'
PERSISTENCE_DOC = REPO_ROOT / 'docs' / 'arch' / 'src_infrastructure_persistence.md'
SETTINGS_DOC = REPO_ROOT / 'docs' / 'user' / '09-settings.md'

#: Поля, которые обязана содержать каждая запись каталога.
FIELDS: tuple[str, ...] = ('name', 'owner', 'tier', 'pii', 'retention', 'deletion', 'source')

TIERS: frozenset[str] = frozenset({'T1', 'T2', 'T3'})
PII_CLASSES: frozenset[str] = frozenset({'none', 'personal', 'sensitive'})
SOURCES: frozenset[str] = frozenset({'system_of_record', 'derived', 'transport'})
OWNERS: frozenset[str] = frozenset(
    {
        'identity',
        'autonomy',
        'hitl',
        'runs',
        'conversations',
        'memory',
        'mcp',
        'search',
        'llm',
        'secrets',
        'notifications',
        'goals',
        'research',
        'fork',
        'subagent',
        'persistence',
        'triggers',
    }
)

#: Метки сроков: значение в каталоге → фраза, которую обязана содержать документация.
RETENTION_LABELS: dict[str, str] = {
    'account': 'до удаления аккаунта',
    'account + 30 days after revoke': 'до удаления аккаунта + 30 дней после отзыва',
    'conversation': 'до удаления разговора',
    'run': 'до терминала запуска',
    '1 day after run': 'сутки после терминала запуска',
    '6 months': '6 месяцев',
    '180 days': '180 дней',
    '90 days': '90 дней',
    '30 days': '30 дней',
    '7 days after deletion': '7 дней после удаления',
    '1 day after expiry': 'сутки после истечения',
    'ttl': 'до истечения TTL',
    'lifetime': 'постоянно',
    'retained': 'переживает удаление аккаунта',
}

#: Внутренние сроки, которые не выводятся в пользовательскую справку.
USER_DOC_EXCLUDED_RETENTIONS: frozenset[str] = frozenset(
    {'run', '1 day after run', 'lifetime', 'retained', 'ttl', '1 day after expiry'}
)

#: Владелец таблиц LangGraph: слой персистентности, а не продуктовая capability.
LANGGRAPH_OWNER = 'persistence'

NAME_PATTERN = re.compile(r'^(?:app|langgraph)\.[a-z_][a-z0-9_]*$')
DELETION_PATTERN = re.compile(r'^(?:cascade|explicit|sweep|retained:[a-z][a-z0-9_-]*)$')
_CREATE_TABLE = re.compile(
    r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)',
    re.IGNORECASE,
)
_DROP_TABLE = re.compile(
    r'DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)',
    re.IGNORECASE,
)
_SQL_COMMENT = re.compile(r'--[^\n]*')
_TABLE_REFERENCE = re.compile(r'\b(?:app|langgraph)\.[a-z_][a-z0-9_]*')


@dataclass(frozen=True, slots=True)
class CatalogTable:
    """Одна таблица каталога со всеми полями жизненного цикла."""

    name: str
    owner: str
    tier: str
    pii: str
    retention: str
    deletion: str
    source: str


def load_catalog(path: Path = CATALOG_PATH) -> tuple[CatalogTable, ...]:
    """Прочитать и структурно проверить `db/catalog.toml`.

    Raises:
        FileNotFoundError: каталога нет.
        ValueError: запись неполная, содержит неизвестное поле или массив пуст.
    """
    if not path.is_file():
        raise FileNotFoundError(f'нет каталога данных: {path}')
    data = tomllib.loads(path.read_text(encoding='utf-8'))
    entries = data.get('tables')
    if not isinstance(entries, list) or not entries:
        raise ValueError(f'{path}: нет непустого массива [[tables]]')

    result: list[CatalogTable] = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f'{path}: запись #{index} — не таблица TOML')
        unknown = sorted(set(entry) - set(FIELDS))
        if unknown:
            raise ValueError(f'{path}: запись #{index} содержит неизвестные поля: {unknown}')
        missing = sorted(set(FIELDS) - set(entry))
        if missing:
            raise ValueError(f'{path}: запись #{index} не содержит поля: {missing}')
        result.append(
            CatalogTable(
                name=str(entry['name']),
                owner=str(entry['owner']),
                tier=str(entry['tier']),
                pii=str(entry['pii']),
                retention=str(entry['retention']),
                deletion=str(entry['deletion']),
                source=str(entry['source']),
            )
        )
    return tuple(result)


def schema_tables() -> dict[str, set[str]]:
    """Собрать итоговые таблицы по схемам из `db/migrations` и `db/bootstrap`.

    Файлы обходятся в порядке применения: `DROP TABLE [IF EXISTS]` удаляет
    таблицу из набора, поэтому удалённые Memory v1 таблицы не требуют записи
    в каталоге и не считаются «созданными».
    """
    found: dict[str, set[str]] = {}
    for root in SCHEMA_SOURCES:
        for path in sorted(root.rglob('*.sql')):
            sql = _SQL_COMMENT.sub('', path.read_text(encoding='utf-8'))
            for schema, table in _CREATE_TABLE.findall(sql):
                found.setdefault(schema.lower(), set()).add(table.lower())
            for schema, table in _DROP_TABLE.findall(sql):
                found.get(schema.lower(), set()).discard(table.lower())
    return found


def _validate_closed_sets(entry: CatalogTable) -> list[str]:
    """Проверить значения, которые обязаны входить в закрытые наборы."""
    prefix = f'{entry.name}:'
    problems: list[str] = []
    if entry.owner not in OWNERS:
        problems.append(f'{prefix} неизвестный владелец {entry.owner!r}')
    if entry.tier not in TIERS:
        problems.append(f'{prefix} неизвестный уровень {entry.tier!r}')
    if entry.pii not in PII_CLASSES:
        problems.append(f'{prefix} неизвестный класс PII {entry.pii!r}')
    if entry.source not in SOURCES:
        problems.append(f'{prefix} неизвестный источник {entry.source!r}')
    if entry.retention not in RETENTION_LABELS:
        problems.append(f'{prefix} неизвестный retention {entry.retention!r}')
    if not DELETION_PATTERN.fullmatch(entry.deletion):
        problems.append(f'{prefix} неизвестный путь удаления {entry.deletion!r}')
    return problems


def _validate_langgraph(entry: CatalogTable) -> list[str]:
    """Таблицы LangGraph — производное состояние исполнения под владением persistence."""
    if not entry.name.startswith('langgraph.'):
        return []
    prefix = f'{entry.name}:'
    problems: list[str] = []
    if entry.tier != 'T2':
        problems.append(f'{prefix} таблицы LangGraph обязаны быть уровнем T2')
    if entry.source != 'derived':
        problems.append(f'{prefix} таблицы LangGraph обязаны быть derived')
    if entry.owner != LANGGRAPH_OWNER:
        problems.append(f'{prefix} владельцем таблиц LangGraph должен быть {LANGGRAPH_OWNER}')
    return problems


def validate_entries(entries: Iterable[CatalogTable]) -> list[str]:
    """Проверить имена, уникальность и закрытые наборы значений записей."""
    problems: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        if not NAME_PATTERN.fullmatch(entry.name):
            problems.append(f'{entry.name}: имя должно быть schema.table в схемах app или langgraph')
        if entry.name in seen:
            problems.append(f'{entry.name}: запись повторяется')
        seen.add(entry.name)
        problems += _validate_closed_sets(entry)
        problems += _validate_langgraph(entry)
    return problems


def compare_with_schema(entries: Iterable[CatalogTable], schema: dict[str, set[str]]) -> list[str]:
    """Сверить каталог с таблицами, которые создают SQL-файлы."""
    catalogued = {entry.name for entry in entries}
    expected = {f'app.{table}' for table in schema.get('app', set())}
    expected |= {f'langgraph.{table}' for table in schema.get('langgraph', set())}
    problems = [f'таблица {name} создаётся в SQL, но отсутствует в каталоге' for name in sorted(expected - catalogued)]
    problems += [
        f'каталог содержит {name}, которой нет в миграциях или bootstrap' for name in sorted(catalogued - expected)
    ]
    problems += [f'неожиданная схема в SQL: {name}' for name in sorted(set(schema) - {'app', 'langgraph', 'public'})]
    return problems


def _mentioned_tables(text: str) -> set[str]:
    """Вернуть упомянутые в тексте имена `schema.table`."""
    return set(_TABLE_REFERENCE.findall(text))


def _retention_rows(text: str) -> dict[str, set[str]]:
    """Собрать строки retention-таблицы: метка срока → упомянутые таблицы."""
    rows: dict[str, set[str]] = {}
    labels = set(RETENTION_LABELS.values())
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith('|'):
            continue
        cells = [cell.strip() for cell in stripped.strip('|').split('|')]
        if not cells:
            continue
        label = cells[0]
        if label not in labels:
            continue
        rows.setdefault(label, set()).update(_mentioned_tables(stripped))
    return rows


def check_documents(entries: Iterable[CatalogTable]) -> list[str]:
    """Сверить каталог с реестром PII, retention-таблицей и справкой пользователя."""
    items = tuple(entries)
    problems: list[str] = []

    security_tables = _mentioned_tables(SECURITY_DOC.read_text(encoding='utf-8'))
    for entry in items:
        if entry.pii != 'none' and entry.name not in security_tables:
            problems.append(f'{SECURITY_DOC.name}: нет таблицы {entry.name} с классом PII {entry.pii}')

    retention_rows = _retention_rows(PERSISTENCE_DOC.read_text(encoding='utf-8'))
    for entry in items:
        label = RETENTION_LABELS[entry.retention]
        if entry.name not in retention_rows.get(label, set()):
            problems.append(f'{PERSISTENCE_DOC.name}: {entry.name} отсутствует в строке «{label}»')

    settings_text = SETTINGS_DOC.read_text(encoding='utf-8')
    required = {entry.retention for entry in items if entry.retention not in USER_DOC_EXCLUDED_RETENTIONS}
    for retention in sorted(required):
        label = RETENTION_LABELS[retention]
        if label not in settings_text:
            problems.append(f'{SETTINGS_DOC.name}: не описан срок «{label}»')
    return problems


def collect_problems() -> list[str]:
    """Выполнить все сверки и вернуть список расхождений."""
    entries = load_catalog()
    problems = validate_entries(entries)
    problems += compare_with_schema(entries, schema_tables())
    problems += check_documents(entries)
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: `--check` сверяет каталог с SQL и документацией."""
    parser = argparse.ArgumentParser(description='Единый каталог данных PostgreSQL')
    parser.add_argument('--check', action='store_true', help='сверить каталог с миграциями и документацией')
    args = parser.parse_args(argv)
    if not args.check:
        parser.print_help()
        return 0

    try:
        problems = collect_problems()
        total = len(load_catalog())
    except (OSError, ValueError) as error:
        print(f'ОШИБКА: {error}', file=sys.stderr)
        return 1

    if problems:
        print(f'Каталог данных: {len(problems)} расхождений', file=sys.stderr)
        for problem in problems:
            print(f'- {problem}', file=sys.stderr)
        return 1
    print(f'Каталог данных в порядке: {total} таблиц')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
