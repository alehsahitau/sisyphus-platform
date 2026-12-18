"""AST-хелперы контрактных проверок покрытия.

Вынесены из тестов, чтобы одну и ту же проверку использовали отдельный
contract-файл и исторический тест в `test_clean_architecture_contracts.py`.
"""

from __future__ import annotations

import ast
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path


def postgres_adapter_names(sources: Iterable[str]) -> set[str]:
    """Имена конкретных PG-адаптеров: top-level классы `Postgres*` в persistence.

    Абстрактный `_PoolBound` и служебные классы без префикса `Postgres` в
    контракт не входят: покрытие доказывается для конкретной реализации порта.
    """
    names: set[str] = set()
    for source in sources:
        for node in ast.parse(source).body:
            if isinstance(node, ast.ClassDef) and node.name.startswith('Postgres'):
                names.add(node.name)
    return names


def _from_aliases(node: ast.ImportFrom) -> dict[str, str]:
    return {alias.asname or alias.name: alias.name for alias in node.names if alias.name != '*'}


def _module_aliases(node: ast.Import) -> dict[str, str]:
    return {alias.asname or alias.name.split('.')[0]: alias.name.split('.')[-1] for alias in node.names}


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            aliases.update(_from_aliases(node))
        elif isinstance(node, ast.Import):
            aliases.update(_module_aliases(node))
    return aliases


def called_names(source: str) -> set[str]:
    """Имена классов, конструкторы которых вызываются в модуле.

    Импорт под алиасом (`from ... import PostgresX as Repo`) резолвится в
    оригинальное имя; вызов через модуль (`module.PostgresX(...)`) сравнивается
    по хвосту атрибута. Простое упоминание имени или импорт без вызова не
    считается покрытием.
    """
    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    called: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            called.add(aliases.get(func.id, func.id))
        elif isinstance(func, ast.Attribute):
            called.add(func.attr)
    return called


def missing_integration_adapters(
    adapter_sources: Iterable[str],
    integration_sources: Iterable[str],
) -> list[str]:
    """PG-адаптеры, чей конструктор не вызывается ни в одном integration-тесте."""
    adapters = postgres_adapter_names(adapter_sources)
    called: set[str] = set()
    for source in integration_sources:
        called.update(called_names(source))
    return sorted(adapters - called)


def read_sources(paths: Iterable[Path]) -> list[str]:
    """Прочитать тексты модулей, пропуская кэш байткода."""
    return [path.read_text(encoding='utf-8') for path in paths if '__pycache__' not in path.parts]
