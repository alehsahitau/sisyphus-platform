"""Контракт каталога событий: `docs/reference/events.md` ↔ `EventKind`.

Каталог — публичный контракт UI и журнала, поэтому расхождение документа и
кода ловится тестом, а не ревью: новый `kind` без строки в таблице,
`implemented` без producer'а в `src/` и `reserved` с живым producer'ом одинаково
означают, что потребитель и производитель расходятся.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.application.events import EVENT_SCHEMA_VERSION, TRANSIENT_EVENT_KINDS, EventKind

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOC = _REPO_ROOT / 'docs/reference/events.md'
_SRC = _REPO_ROOT / 'src'
#: Канонический модуль каталога (объявление видов событий).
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
    return sorted(path for path in _SRC.rglob('*.py') if path != _KIND_DEFINITION)


def _event_references(source: str) -> set[str]:
    """Имена членов `EventKind`, которые код реально упоминает в AST.

    Комментарии и строковые литералы (включая docstring) не являются
    ссылками на атрибут: `EventKind.X` в тексте не доказывает, что событие
    эмитится. Импорт под алиасом и доступ через модуль
    (`events.EventKind.X`) учитываются.
    """
    tree = ast.parse(source)
    enum_names = {'EventKind'}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith('application.events'):
            enum_names.update(alias.asname or alias.name for alias in node.names if alias.name == 'EventKind')
    references: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if (isinstance(node.value, ast.Name) and node.value.id in enum_names) or (
            isinstance(node.value, ast.Attribute)
            and node.value.attr == 'EventKind'
            and isinstance(node.value.value, ast.Name)
        ):
            references.add(node.attr)
    return references


@pytest.fixture(scope='module')
def references() -> dict[Path, set[str]]:
    """Имена событий, упомянутые в AST каждого модуля `src/` без каталога."""
    return {path: _event_references(path.read_text(encoding='utf-8')) for path in _source_files()}


@pytest.fixture(scope='module')
def documented() -> dict[str, str]:
    """Разобранная таблица статусов."""
    return _documented()


def test_documentation_covers_every_event_kind(documented: dict[str, str]) -> None:
    """Каждый `EventKind` описан строкой, лишних строк нет."""
    expected = {kind.value for kind in EventKind}

    assert set(documented) == expected
    assert set(documented.values()) <= {'implemented', 'reserved'}


def test_event_reference_extractor_ignores_textual_mentions() -> None:
    """Упоминание в docstring, комментарии и строке не делает событие произведённым."""
    source = '''"""EventKind.RESERVED_EVENT в docstring модуля."""
# EventKind.RESERVED_EVENT в комментарии
def run(factory):
    """EventKind.RESERVED_EVENT в docstring функции."""
    return 'EventKind.RESERVED_EVENT'


'''

    assert _event_references(source) == set()


def test_event_reference_extractor_sees_emit_and_runtime_event() -> None:
    """Реальные ссылки в вызовах и алиас импорта учитываются."""
    source = """
from src.application.events import EventKind as Kind


def run(factory, RuntimeEvent):
    factory.emit(Kind.IMPLEMENTED_EVENT, {})
    return RuntimeEvent(EventKind.OTHER_EVENT, {})
"""

    assert _event_references(source) == {'IMPLEMENTED_EVENT', 'OTHER_EVENT'}


def test_implemented_kinds_have_source_references(
    documented: dict[str, str],
    references: dict[Path, set[str]],
) -> None:
    """`implemented` подтверждён AST-ссылкой на член каталога в `src/`."""
    by_value = {kind.value: kind.name for kind in EventKind}
    referenced = set().union(*references.values())
    missing = [
        kind for kind, status in documented.items() if status == 'implemented' and by_value[kind] not in referenced
    ]

    assert missing == [], f"нет producer'а для implemented-событий: {missing}"


def test_reserved_kinds_have_no_producer(
    documented: dict[str, str],
    references: dict[Path, set[str]],
) -> None:
    """`reserved` не имеет producer'а: AST-ссылка означала бы живое событие."""
    by_value = {kind.value: kind.name for kind in EventKind}
    referenced = set().union(*references.values())
    produced = [kind for kind, status in documented.items() if status == 'reserved' and by_value[kind] in referenced]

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
