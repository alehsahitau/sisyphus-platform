"""Граница прямых импортов проекции: после fold-back пакета нет.

Общий пакет `sisyphus-projection` удалён, его код переехал в `src/`.
Единственный разрешённый источник импорта — `src.application.events`,
`src.application.tool_events`, `src.ui_reflex.projection.*` и
`src.application.i18n`. Тест падает на любом прямом импорте старого модуля и
отдельно проверяет, что namespace логгера не содержит его префикс.

Имя модуля собирается конкатенацией: иначе финальный `grep` по репозиторию
находил бы этот тест.
"""

from __future__ import annotations

import ast
from pathlib import Path

_MODULE = 'sisyphus' + '_projection'

#: После fold-back список исключений пуст: прямых импортов быть не должно.
_ALLOWED_SRC: frozenset[str] = frozenset()
_ALLOWED_TESTS: frozenset[str] = frozenset()

_SKIP_PARTS = frozenset({'__pycache__', '.venv', 'node_modules', '.git'})


def _imports(source: str) -> set[str]:
    """Собрать импортированные модули, совпадающие со старым пакетом."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names if alias.name.split('.')[0] == _MODULE)
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.split('.')[0] == _MODULE:
            found.add(node.module)
    return found


def _scan(root: Path) -> dict[str, str]:
    """Найти файлы каталога, импортирующие старый пакет."""
    offenders: dict[str, str] = {}
    for path in root.rglob('*.py'):
        if _SKIP_PARTS.intersection(path.parts):
            continue
        hits = _imports(path.read_text(encoding='utf-8'))
        if hits:
            offenders[path.as_posix()] = ', '.join(sorted(hits))
    return offenders


def test_direct_projection_imports_match_allowlist() -> None:
    """Прямые импорты `src/` совпадают с allow-list (сейчас он пуст)."""
    assert set(_scan(Path('src'))) == set(_ALLOWED_SRC)


def test_allowlist_has_no_stale_entries() -> None:
    """Устаревшая запись allow-list — тоже ошибка: она маскирует реальное нарушение."""
    assert set(_scan(Path('src'))) >= _ALLOWED_SRC
    assert set(_scan(Path('tests'))) >= _ALLOWED_TESTS


def test_no_projection_imports_after_foldback() -> None:
    """После fold-back ни `src/`, ни `tests/` не импортируют старый пакет."""
    assert not _ALLOWED_SRC
    assert not _ALLOWED_TESTS
    assert _scan(Path('src')) == {}
    assert _scan(Path('tests')) == {}


def test_logger_namespace_has_no_projection_prefix() -> None:
    """Namespace-хук логирования не содержит префикс удалённого пакета."""
    source = Path('src/infrastructure/logging/logger.py').read_text(encoding='utf-8')

    assert _MODULE not in source
