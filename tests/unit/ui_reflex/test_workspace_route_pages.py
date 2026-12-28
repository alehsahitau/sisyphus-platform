"""Контракт route-splitting workspace: отдельные page-модули и общая оболочка.

Каждый маршрут получает собственный page-callable из `workspace.pages.<section>`;
общий `shell_layout` не импортирует предметные разделы, `shell_pages` держит
только совместимый ленивый диспетчер, а page-модуль — только свой раздел.
"""

from __future__ import annotations

import ast
from pathlib import Path

from src.ui_reflex.workspace.navigation import (
    CATCH_ALL_ROUTE,
    DEEPLINK_ROUTE_PATTERNS,
    ROOT_ROUTE,
    SECTION_ROUTES,
    SHARE_ROUTE_PATTERN,
)

_ROOT = Path(__file__).resolve().parents[3]
_PAGES_DIR = _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'pages'
_COMPONENTS_DIR = _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components'

_SECTION_PAGE_MODULES: dict[str, str] = {
    'today': 'today',
    'chat': 'chat',
    'memory': 'memory',
    'mcp': 'mcp',
    'review': 'review',
    'goals': 'goals',
    'research': 'research',
    'history': 'history',
    'docs': 'docs',
    'settings': 'settings',
}

#: Разрешённые импорты `workspace.components.*` в page-модуле раздела.
_ALLOWED_PAGE_COMPONENT_IMPORTS: dict[str, frozenset[str]] = {
    'today': frozenset({'shell_layout', 'today'}),
    'chat': frozenset({'shell_layout'}),
    'memory': frozenset({'shell_layout', 'memory'}),
    'mcp': frozenset({'shell_layout', 'mcp'}),
    'review': frozenset({'shell_layout', 'review'}),
    'goals': frozenset({'shell_layout', 'goals'}),
    'research': frozenset({'shell_layout', 'research'}),
    'history': frozenset({'shell_layout', 'history'}),
    'docs': frozenset({'shell_layout', 'settings_docs'}),
    'settings': frozenset({'shell_layout', 'settings_layout'}),
}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding='utf-8'))


def _imported_modules(tree: ast.Module, *, top_level_only: bool = False) -> set[str]:
    nodes = tree.body if top_level_only else list(ast.walk(tree))
    modules: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def _workspace_component_imports(tree: ast.Module, *, top_level_only: bool = False) -> set[str]:
    prefix = 'src.ui_reflex.workspace.components.'
    return {
        module.removeprefix(prefix)
        for module in _imported_modules(tree, top_level_only=top_level_only)
        if module.startswith(prefix)
    }


def test_every_section_has_its_own_page_module() -> None:
    """Каждый раздел реестра имеет отдельный page-модуль и импортирует только себя."""
    for section, module_name in _SECTION_PAGE_MODULES.items():
        path = _PAGES_DIR / f'{module_name}.py'
        assert path.is_file(), f'нет page-модуля для раздела {section}: {path}'
        allowed = _ALLOWED_PAGE_COMPONENT_IMPORTS[section]
        assert _workspace_component_imports(_parse(path)) <= allowed, f'{path.name}: импорт чужого раздела'
        assert 'shell_pages' not in _imported_modules(_parse(path)), f'{path.name} зависит от совместимого фасада'


def test_pages_package_does_not_reexport_all_sections() -> None:
    """Импорт одной страницы не тянет остальные: `pages/__init__.py` без импортов."""
    tree = _parse(_PAGES_DIR / '__init__.py')

    assert not _imported_modules(tree, top_level_only=True)


def test_shell_modules_do_not_import_all_sections() -> None:
    """Общая оболочка не тянет разделы, а совместимый фасад — только лениво."""
    layout_imports = _workspace_component_imports(_parse(_COMPONENTS_DIR / 'shell_layout.py'))
    assert layout_imports <= {'helpers', 'shell_chrome', 'shell_navigation'}

    pages_top_level = _workspace_component_imports(_parse(_COMPONENTS_DIR / 'shell_pages.py'), top_level_only=True)
    assert pages_top_level <= {'shell_layout'}
    assert 'shell_pages' not in _imported_modules(_parse(_COMPONENTS_DIR / 'shell_layout.py'))


def _route_key(route: str) -> str:
    """Ключ маршрута в `app._unevaluated_pages` (`/` -> `index`)."""
    return 'index' if route == ROOT_ROUTE else route.lstrip('/')


def test_every_workspace_route_uses_a_distinct_page_callable() -> None:
    """Все маршруты workspace регистрируют отдельные callables из page-модулей разделов."""
    from src.ui_reflex import app as app_module  # noqa: PLC0415 - проверяем собранное приложение

    pages = app_module.app._unevaluated_pages
    expected_modules: dict[str, str] = {}
    for section, route in SECTION_ROUTES.items():
        expected_modules[_route_key(route)] = f'src.ui_reflex.workspace.pages.{_SECTION_PAGE_MODULES[section]}'
    expected_modules[_route_key(ROOT_ROUTE)] = 'src.ui_reflex.workspace.pages.today'
    for section, pattern in DEEPLINK_ROUTE_PATTERNS.items():
        expected_modules[_route_key(pattern)] = f'src.ui_reflex.workspace.pages.{_SECTION_PAGE_MODULES[section]}'
    expected_modules[_route_key(CATCH_ALL_ROUTE)] = 'src.ui_reflex.workspace.pages.today'

    callables = []
    for route_key, expected_module in expected_modules.items():
        assert route_key in pages, f'маршрут {route_key} не зарегистрирован'
        component = pages[route_key].component
        assert callable(component)
        assert component.__module__ == expected_module, route_key
        callables.append(component)

    assert len(set(callables)) == len(callables), 'маршруты делят один page-callable'
    assert _route_key(SHARE_ROUTE_PATTERN) in pages
    assert pages[_route_key(SHARE_ROUTE_PATTERN)].component.__module__ == 'src.ui_reflex.chat.share_components'
