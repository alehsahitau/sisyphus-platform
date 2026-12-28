"""Контракт `component_map` markdown: без состояния, хуков и реактивного i18n.

Фабрики `markdown_component_map` вызываются при каждом рендере ответа. Если
внутри появится `rx.State`/`t()` или другой реактивный источник, каждый пузырь
ответа начнёт зависеть от состояния и потянет его в общий markdown-блок.
Локальные `rx.Var`/`rx.cond` над аргументами react-markdown (`value`,
`language`) и статический fallback `resolve(ключ, DEFAULT_LOCALE)` допустимы:
они не читают состояние приложения. Проверка идёт по AST модуля и по
фактическому рендеру фабрик.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import reflex as rx

from src.infrastructure.config.ui import UiConfig
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, markdown_component_map

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MARKDOWN_PATH = _REPO_ROOT / 'src' / 'ui_reflex' / 'design' / 'markdown.py'

#: `design/markdown.py` может опираться на конфиг оформления, токены и
#: статический fallback из каталога без реактивного `t()`.
_ALLOWED_IMPORT_ROOTS = frozenset(
    {
        '__future__',
        'collections',
        'typing',
        'reflex',
        'src.infrastructure.config.ui',
        'src.ui_reflex.design',
    }
)
_STATIC_I18N_MODULE = 'src.ui_reflex.i18n'
_STATIC_I18N_NAMES = frozenset({'DEFAULT_LOCALE', 'resolve'})

_FORBIDDEN_NAMES = frozenset(
    {
        'CATALOGS',
        'I18nState',
        'State',
        'Var',
        'cond',
        'foreach',
        'get_state',
        'local_storage',
        'match',
        'router',
        't',
        'translate_error',
        'var',
    }
)
_FORBIDDEN_RX_CALLS = frozenset({'rx.State', 'rx.var', 'rx.get_state', 'rx.local_storage'})


def _is_allowed_import(module: str) -> bool:
    if module == _STATIC_I18N_MODULE:
        return True
    return any(module == root or module.startswith(f'{root}.') for root in _ALLOWED_IMPORT_ROOTS)


def _imported_modules(tree: ast.Module) -> list[tuple[str, int]]:
    modules: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ''
            if node.level:
                modules.append(('.' * node.level + module, node.lineno))
            else:
                modules.append((module, node.lineno))
    return modules


def _import_violations(tree: ast.Module) -> list[str]:
    """Запрещённые импорты и нестатические имена из i18n."""
    violations: list[str] = [
        f'{line}: импорт {module!r} запрещён для статичного component_map'
        for module, line in _imported_modules(tree)
        if not _is_allowed_import(module)
    ]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == _STATIC_I18N_MODULE or alias.name.startswith(f'{_STATIC_I18N_MODULE}.'):
                    violations.append(
                        f'{node.lineno}: импорт {alias.name!r} запрещён: i18n только как статические имена'
                    )
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            module = node.module or ''
            if module == _STATIC_I18N_MODULE:
                for alias in node.names:
                    if alias.name not in _STATIC_I18N_NAMES:
                        violations.append(
                            f'{node.lineno}: i18n-имя {alias.name!r} запрещено для статичного component_map'
                        )
            elif module.startswith(f'{_STATIC_I18N_MODULE}.'):
                violations.append(f'{node.lineno}: импорт {module!r} запрещён для статичного component_map')
    return violations


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f'{parent}.{node.attr}' if parent else node.attr
    return ''


def _is_forbidden_name(name: str) -> bool:
    return name in _FORBIDDEN_NAMES or name.endswith('State') or name == 'Var'


def _static_resolve_violations(function: ast.FunctionDef) -> list[str]:
    """`resolve()` допустим только с литеральным ключом и статической локалью."""
    violations: list[str] = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != 'resolve':
            continue
        args = node.args
        key_ok = len(args) >= 1 and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str)
        locale_ok = len(args) == 2 and (
            (isinstance(args[1], ast.Name) and args[1].id == 'DEFAULT_LOCALE')
            or (isinstance(args[1], ast.Constant) and isinstance(args[1].value, str))
        )
        if not (key_ok and locale_ok):
            violations.append(
                f'{node.lineno}: resolve() в component_map должен быть статическим (ключ, DEFAULT_LOCALE)'
            )
    return violations


def _component_map_violations(source: str) -> list[str]:
    """Нарушения статичности `markdown_component_map` с файлом и строкой."""
    tree = ast.parse(source)
    violations: list[str] = _import_violations(tree)
    function = next(
        (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'markdown_component_map'),
        None,
    )
    if function is None:
        return [*violations, 'markdown_component_map не найдена']
    violations.extend(_static_resolve_violations(function))
    for node in ast.walk(function):
        if isinstance(node, ast.Name):
            if _is_forbidden_name(node.id):
                violations.append(f'{node.lineno}: зависимость от состояния или i18n: {node.id}')
        elif isinstance(node, ast.Attribute):
            full_name = _dotted_name(node)
            root = full_name.split('.', 1)[0]
            if full_name in _FORBIDDEN_RX_CALLS or _is_forbidden_name(root):
                violations.append(f'{node.lineno}: реактивная зависимость: {full_name}')
    return violations


def _render_expressions(component: rx.Component) -> str:
    """Все строки и JS-выражения дерева рендера компонента."""
    chunks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for nested in value.values():
                walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)
        elif isinstance(value, str):
            chunks.append(value)
        else:
            expression = getattr(value, '_js_expr', None)
            if expression is not None:
                chunks.append(str(expression))

    walk(component.render())
    return '\n'.join(chunks)


def test_markdown_module_imports_only_ui_config_and_design() -> None:
    """Модуль стилей markdown не импортирует состояния, чат и реактивный i18n."""
    source = _MARKDOWN_PATH.read_text(encoding='utf-8')
    tree = ast.parse(source, filename=str(_MARKDOWN_PATH))

    assert _import_violations(tree) == []


def test_markdown_component_map_has_no_state_or_i18n_dependencies() -> None:
    """AST `markdown_component_map` не содержит State/t()/реактивного resolve."""
    source = _MARKDOWN_PATH.read_text(encoding='utf-8')

    assert _component_map_violations(source) == []


def test_markdown_component_map_factories_render_without_state_bindings() -> None:
    """Фактический рендер фабрик не содержит ссылок на `rx.State`."""
    ui = UiConfig()
    mapping = markdown_component_map(ui)

    assert set(MARKDOWN_COMPONENT_MAP) == set(mapping)
    for tag, factory in mapping.items():
        component = factory('фрагмент')
        assert isinstance(component, rx.Component), tag
        rendered = _render_expressions(component)
        assert '_rx_state_' not in rendered, f'{tag}: {rendered}'


def test_state_dependency_detector_catches_injected_state_and_t() -> None:
    """Детектор не вакуумен: `ChatState`, `t()` и нестатический `resolve` ловятся."""
    clean = """
import reflex as rx
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve

def markdown_component_map(ui):
    def _paragraph(value):
        return rx.cond(value != '', rx.text(value, title=resolve('chat.copy', DEFAULT_LOCALE)), rx.fragment())
    return {'p': _paragraph}
"""
    dirty = """
import reflex as rx
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n import t

def markdown_component_map(ui):
    def _paragraph(value):
        return rx.text(value, color=rx.cond(ChatState.is_busy, 'red', 'blue'), title=t('common.close'))
    return {'p': _paragraph}
"""
    dynamic_locale = """
import reflex as rx
from src.ui_reflex.i18n import resolve

def markdown_component_map(ui):
    def _paragraph(value):
        return rx.text(value, title=resolve('chat.copy', ui.locale))
    return {'p': _paragraph}
"""

    assert _component_map_violations(clean) == []
    violations = _component_map_violations(dirty)
    assert any('ChatState' in item for item in violations), violations
    assert any('i18n' in item for item in violations), violations
    assert any("'t'" in item or ': t' in item for item in violations), violations
    dynamic_violations = _component_map_violations(dynamic_locale)
    assert any('resolve' in item for item in dynamic_violations), dynamic_violations
