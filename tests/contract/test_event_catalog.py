"""Контракт каталога событий: `docs/reference/events.md` ↔ `EventKind`.

Каталог — публичный контракт UI и журнала, поэтому расхождение документа и
кода ловится тестом, а не ревью: новый `kind` без строки в таблице,
`implemented` без producer'а в `src/` и `reserved` с живым producer'ом одинаково
означают, что потребитель и производитель расходятся.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.application.events import EVENT_SCHEMA_VERSION, TRANSIENT_EVENT_KINDS, EventKind

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOC = _REPO_ROOT / 'docs/reference/events.md'
_SRC = _REPO_ROOT / 'src'
_KIND_DEFINITION = _SRC / 'application/events.py'

#: Строка обзорной таблицы: `| \`kind\` | implemented | ... |`.
_ROW = re.compile(r'^\|\s*`(?P<kind>[a-z][\w.]*)`\s*\|\s*(?P<status>implemented|reserved)\s*\|')


def _documented() -> dict[str, str]:
    """Разобрать таблицу статусов каталога: `kind` → `implemented`/`reserved`."""
    rows: dict[str, str] = {}
    for line in _DOC.read_text(encoding='utf-8').splitlines():
        match = _ROW.match(line.strip())
        if match is None:
            continue
        kind = match.group('kind')
        assert kind not in rows, f'каталог событий: `{kind}` описан дважды'
        rows[kind] = match.group('status')
    return rows


def _source_files() -> list[Path]:
    """Файлы `src/`, где producer обязан сослаться на член каталога."""
    return [path for path in _SRC.rglob('*.py') if path != _KIND_DEFINITION]


@pytest.fixture(scope='module')
def sources() -> dict[Path, str]:
    """Тексты исходников `src/` без объявления самого каталога."""
    return {path: path.read_text(encoding='utf-8') for path in _source_files()}


@pytest.fixture(scope='module')
def documented() -> dict[str, str]:
    """Разобранная таблица статусов."""
    return _documented()


def test_documentation_covers_every_event_kind(documented: dict[str, str]) -> None:
    """Каждый `EventKind` описан строкой, лишних строк нет."""
    expected = {kind.value for kind in EventKind}

    assert set(documented) == expected
    assert set(documented.values()) <= {'implemented', 'reserved'}


def test_implemented_kinds_have_source_references(
    documented: dict[str, str],
    sources: dict[Path, str],
) -> None:
    """`implemented` подтверждён ссылкой `EventKind.<NAME>` в `src/`."""
    by_value = {kind.value: kind.name for kind in EventKind}
    missing = [
        kind
        for kind, status in documented.items()
        if status == 'implemented' and not any(f'EventKind.{by_value[kind]}' in text for text in sources.values())
    ]

    assert missing == [], f"нет producer'а для implemented-событий: {missing}"


def test_reserved_kinds_have_no_producer(
    documented: dict[str, str],
    sources: dict[Path, str],
) -> None:
    """`reserved` не имеет producer'а: ссылка в `src/` означала бы живое событие."""
    by_value = {kind.value: kind.name for kind in EventKind}
    produced = [
        kind
        for kind, status in documented.items()
        if status == 'reserved' and any(f'EventKind.{by_value[kind]}' in text for text in sources.values())
    ]

    assert produced == [], f'reserved-события уже эмитятся: обновите статус в каталоге: {produced}'


def test_schema_version_matches_catalog_title(documented: dict[str, str]) -> None:
    """Версия схемы в коде и в заголовке документа совпадают."""
    assert EVENT_SCHEMA_VERSION == 1
    assert 'schema v1' in _DOC.read_text(encoding='utf-8').splitlines()[0]
    assert documented


def test_transient_kinds_are_documented_as_implemented(documented: dict[str, str]) -> None:
    """Транзитные события существуют в контракте доставки, а не в резерве."""
    for kind in TRANSIENT_EVENT_KINDS:
        assert documented.get(kind.value) == 'implemented', kind.value
