"""Проверки политики `noqa` для PLC0415 и S608 (`scripts/quality/ruff_policy.py`).

Сквозная проверка дерева ловит регрессию: `noqa` без причины или подавление
S608 вокруг подстановки нестатического фрагмента в SQL. Синтетические случаи
доказывают, что проверка действительно падает на опасной форме, а не только
проходит на текущем коде.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import scripts.quality.ruff_policy as policy

if TYPE_CHECKING:
    from pathlib import Path

#: Линтуемое дерево: сканирование корня подхватило бы временные файлы
#: параллельных прогонов, которые не входят в `ruff check .`.
SCANNED_ROOTS = ('src', 'tests', 'scripts', 'devtools')


def _write(tmp_path: Path, source: str) -> Path:
    path = tmp_path / 'sample.py'
    path.write_text(source, encoding='utf-8')
    return path


def _findings(tmp_path: Path, source: str) -> list[policy.Finding]:
    return policy.scan([_write(tmp_path, source)])


def test_linted_tree_satisfies_noqa_policy() -> None:
    """В линтуемом дереве нет подавлений без причины и нестатических SQL-фрагментов."""
    roots = [policy.REPO_ROOT / name for name in SCANNED_ROOTS if (policy.REPO_ROOT / name).exists()]

    assert policy.scan(roots) == []


def test_plc0415_without_reason_is_reported(tmp_path: Path) -> None:
    """Подавление без причины не объясняет, почему импорт не вынесен наверх."""
    findings = _findings(tmp_path, 'def f() -> None:\n    import json  # noqa: PLC0415\n')

    assert [finding.rule for finding in findings] == ['PLC0415']


def test_plc0415_with_reason_is_allowed(tmp_path: Path) -> None:
    """Причина на месте импорта — контракт политики."""
    findings = _findings(tmp_path, 'def f() -> None:\n    import json  # noqa: PLC0415 - ленивый импорт OTel\n')

    assert findings == []


def test_file_scoped_plc0415_is_reported(tmp_path: Path) -> None:
    """Файловый noqa скрывает цену всех импортов модуля."""
    findings = _findings(tmp_path, '# ruff: noqa: PLC0415 - ленивый импорт\nVALUE = 1\n')

    assert [finding.rule for finding in findings] == ['PLC0415']


def test_sql_with_variable_fragment_is_reported(tmp_path: Path) -> None:
    """Подстановка рантайм-значения в SQL не должна подавляться S608."""
    source = (
        'def load(table: str) -> str:\n'
        "    sql = f'SELECT * FROM {table}'  # noqa: S608 - статическая таблица\n"
        '    return sql\n'
    )

    findings = _findings(tmp_path, source)

    assert [finding.rule for finding in findings] == ['S608']
    assert 'table' in findings[0].detail


def test_sql_with_module_constant_is_allowed(tmp_path: Path) -> None:
    """Список колонок из константы — идентификатор, а не значение."""
    source = (
        "_COLUMNS = 'user_id, created_at'\n\n\n"
        'def load() -> str:\n'
        "    return f'SELECT {_COLUMNS} FROM app.runs'  # noqa: S608 - константа колонок\n"
    )

    assert _findings(tmp_path, source) == []


def test_sql_with_static_loop_and_join_is_allowed(tmp_path: Path) -> None:
    """Реестр схем и join по литералам — объявленные в коде идентификаторы."""
    source = (
        "_SCHEMAS = ('langgraph', 'public')\n\n\n"
        'def load() -> list[str]:\n'
        '    clauses = ["status = %s"]\n'
        '    clauses.append("role = \'user\'")\n'
        '    statements = []\n'
        '    for schema in _SCHEMAS:\n'
        '        statements.append(\n'
        '            f\'SELECT * FROM {schema}.store WHERE {" AND ".join(clauses)}\'  # noqa: S608 - схема и условия статические\n'
        '        )\n'
        '    return statements\n'
    )

    assert _findings(tmp_path, source) == []


def test_sql_with_static_call_sites_for_parameter_is_allowed(tmp_path: Path) -> None:
    """Параметр доказан, когда все вызовы передают литерал."""
    source = (
        'def _count(table: str) -> str:\n'
        "    return f'SELECT count(*) FROM {table}'  # noqa: S608 - таблица из литералов вызова\n\n\n"
        'def run() -> str:\n'
        "    return _count('app.runs')\n"
    )

    assert _findings(tmp_path, source) == []


def test_sql_with_runtime_parameter_call_site_is_reported(tmp_path: Path) -> None:
    """Вызов с рантайм-значением делает фрагмент нестатическим."""
    source = (
        'def _count(table: str) -> str:\n'
        "    return f'SELECT count(*) FROM {table}'  # noqa: S608 - таблица из литералов вызова\n\n\n"
        'def run(name: str) -> str:\n'
        '    return _count(name)\n'
    )

    findings = _findings(tmp_path, source)

    assert [finding.rule for finding in findings] == ['S608']


def test_sql_with_instance_attribute_is_reported(tmp_path: Path) -> None:
    """Атрибут `self` — состояние объекта, а не объявленный идентификатор."""
    source = (
        'class Repo:\n'
        '    def __init__(self) -> None:\n'
        "        self._table = 'app.runs'\n\n"
        '    def load(self) -> str:\n'
        "        return f'SELECT * FROM {self._table}'  # noqa: S608 - таблица из кода\n"
    )

    findings = _findings(tmp_path, source)

    assert [finding.rule for finding in findings] == ['S608']


def test_s608_without_reason_is_reported(tmp_path: Path) -> None:
    """S608 тоже требует причину рядом с подавлением."""
    source = "def load() -> str:\n    return f'SELECT 1'  # noqa: S608\n"

    findings = _findings(tmp_path, source)

    assert [finding.rule for finding in findings] == ['S608']


def test_sql_without_suppression_is_not_policed(tmp_path: Path) -> None:
    """Проверка смотрит только подавленные места: открытый SQL — забота ruff."""
    source = "def load(table: str) -> str:\n    return f'SELECT * FROM {table}'\n"

    assert _findings(tmp_path, source) == []
