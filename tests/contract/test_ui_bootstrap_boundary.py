"""Граница UI с composition root: только публичный `src.bootstrap` и `container`.

Внутренние фабрики, tools и agents — детали composition root; UI
потребляет прикладные операции контейнера, а не собирает зависимости сам.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ALLOWED_BOOTSTRAP_MODULES = frozenset({'src.bootstrap', 'src.bootstrap.container'})
_BOOTSTRAP_PREFIX = 'src.bootstrap'


def _bootstrap_imports(source: str) -> set[str]:
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module == _BOOTSTRAP_PREFIX or node.module.startswith(f'{_BOOTSTRAP_PREFIX}.'):
                modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(
                alias.name
                for alias in node.names
                if alias.name == _BOOTSTRAP_PREFIX or alias.name.startswith(f'{_BOOTSTRAP_PREFIX}.')
            )
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            is_dynamic = (isinstance(func, ast.Name) and func.id in {'import_module', '__import__'}) or (
                isinstance(func, ast.Attribute) and func.attr in {'import_module', '__import__'}
            )
            target = node.args[0]
            if (
                is_dynamic
                and isinstance(target, ast.Constant)
                and isinstance(target.value, str)
                and (target.value == _BOOTSTRAP_PREFIX or target.value.startswith(f'{_BOOTSTRAP_PREFIX}.'))
            ):
                modules.add(target.value)
    return modules


def _forbidden_bootstrap_imports(source: str) -> list[str]:
    return sorted(module for module in _bootstrap_imports(source) if module not in _ALLOWED_BOOTSTRAP_MODULES)


def test_ui_imports_only_public_bootstrap_surface() -> None:
    """UI не импортирует фабрики/tools/agents/entrypoints composition root."""
    offenders: list[str] = []
    for py_file in Path('src/ui_reflex').rglob('*.py'):
        if '__pycache__' in py_file.parts:
            continue
        for module in _forbidden_bootstrap_imports(py_file.read_text(encoding='utf-8')):
            offenders.append(f'{py_file}: {module}')

    assert not offenders, f'UI импортирует внутренности composition root: {sorted(offenders)}'


def test_ui_bootstrap_boundary_distinguishes_public_and_internal_modules() -> None:
    """Публичный `src.bootstrap`/`container` разрешён, внутренние пакеты — нет."""
    allowed = """
from src.bootstrap import get_app_container
import src.bootstrap.container
"""
    forbidden = """
from src.bootstrap import AppContainer
from src.bootstrap.factories.persistence import provision_user
from importlib import import_module
import_module('src.bootstrap.tools.tool_catalog')
import src.bootstrap.tools
"""

    assert _forbidden_bootstrap_imports(allowed) == []
    assert _forbidden_bootstrap_imports(forbidden) == [
        'src.bootstrap.factories.persistence',
        'src.bootstrap.tools',
        'src.bootstrap.tools.tool_catalog',
    ]
