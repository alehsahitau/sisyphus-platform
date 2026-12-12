"""Карта структуры `src/` по AST: пакеты, LOC, импорты, метрики и архитектурные дефекты.

Скрипт читает только файлы исходников и не импортирует код проекта. Отчёт
детерминирован: пути, рёбра и находки сортируются; в шапку попадает только
SHA HEAD, без времени сборки.

Что считается:

* Модуль — каждый `*.py`; `__init__.py` не становится узлом графа, его
  реэкспорт разрешается в модуль-определение символа. LOC — непустые строки,
  не считая строк, начинающихся с комментария.
* Ребро `A -> B` — статическая зависимость, классифицированная как `module`
  (исполняется при импорте), `func` (ленивый импорт в функции или
  `import_module('...')`) или `tc` (под `TYPE_CHECKING`).
* Ca — сколько модулей импортируют данный; Ce — сколько импортирует он;
  I = Ce / (Ca + Ce); A — доля абстрактных классов (ABC, Protocol, метакласс
  ABCMeta, `@abstractmethod`, класс-интерфейс из `raise NotImplementedError`);
  D = |A + I - 1|.
* SCC строится по всем статическим рёбрам; вердикт `import-time` требует
  сильной связности только по `module`-рёбрам, иначе цикл разорван `func`/`tc`.
* Недостижимые модули — не связаны с entrypoints и разрешёнными
  dynamic/string-рёбрами (`import_module('src...')`, `'src...:attr'`).
* Разрешённые направления заданы префиксами `LAYER_MATRIX`; источник один —
  контрактная матрица clean architecture.

Запуск:
    uv run python scripts/quality/project_structure.py
    uv run python scripts/quality/project_structure.py --format json --out report.json
    uv run python scripts/quality/project_structure.py --format mermaid --max-depth 2
    uv run python scripts/quality/project_structure.py --fail-on violations

Код возврата 0 — отчёт построен, 2 — неверный корень/аргументы либо
`--fail-on violations` при нарушениях матрицы или import-time циклах.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

DEFAULT_ROOT = 'src'
DEFAULT_ENTRYPOINTS = (
    'src/bootstrap/entrypoints',
    'src/ui_reflex/app.py',
    'src/ui_reflex/run.py',
    'scripts',
)
DEFAULT_MAX_DEPTH = 3
DEFAULT_TOP = 10
#: Каталоги, которые не являются частью исходников: кэши, окружение, артефакты.
EXCLUDED_DIRS = frozenset(
    {
        '.git',
        '.venv',
        '.web',
        '__pycache__',
        '.mypy_cache',
        '.pytest_cache',
        '.ruff_cache',
        'node_modules',
        'logs',
    },
)
#: Внутренние зависимости по префиксам. Источник истины — контрактный тест;
#: тест карты сверяет словари, расширять разрешения нужно в обоих местах.
LAYER_MATRIX: dict[str, tuple[str, ...]] = {
    'domain': ('src.domain',),
    'application': ('src.application', 'src.domain'),
    'agent_core': (
        'src.agent_core',
        'src.infrastructure.config',
        'src.infrastructure.http',
        'src.infrastructure.logging',
        'src.infrastructure.masking',
    ),
    'infrastructure': ('src.infrastructure', 'src.domain', 'src.application', 'src.agent_core'),
    'bootstrap': ('src.bootstrap', 'src.domain', 'src.application', 'src.agent_core', 'src.infrastructure'),
    'ui_reflex': (
        'src.ui_reflex',
        'src.application',
        'src.bootstrap',
        'src.infrastructure.config',
        'src.infrastructure.logging',
    ),
}
ABSTRACT_BASES = frozenset(
    {
        'ABC',
        'ABCMeta',
        'Protocol',
        'abc.ABC',
        'abc.ABCMeta',
        'typing.Protocol',
        'typing_extensions.Protocol',
    },
)
ABSTRACT_METACLASSES = frozenset({'ABCMeta', 'abc.ABCMeta'})
ABSTRACT_METHODS = frozenset({'abstractmethod', 'abc.abstractmethod'})
DYNAMIC_IMPORT_CALLS = frozenset({'__import__', 'import_module', 'importlib.import_module'})
GETATTR_MIN_ARGS = 2
EDGE_MODULE = 'module'
EDGE_FUNC = 'func'
EDGE_TC = 'tc'
EDGE_PRIORITY = {EDGE_TC: 1, EDGE_FUNC: 2, EDGE_MODULE: 3}
IMPORT_TIME = 'import-time'
BROKEN = 'broken'
#: Порядок показа dynamic/string-рёбер: разрешённые ссылки раньше `getattr`.
DYNAMIC_KIND_PRIORITY = {'string': 0, 'import': 1, 'getattr': 2}
#: Ссылка на модуль или `module:attr` в строковой константе.
MODULE_REFERENCE = re.compile(
    r'src(?:\.[A-Za-z_][A-Za-z0-9_]*)+(?::[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)?',
)
MAX_EXAMPLES = 5
MAX_MERMAID_DEPTH = 3
#: Минимум компонентов в имени модуля, чтобы у него был архитектурный слой.
MIN_LAYER_PARTS = 2


@dataclass(frozen=True)
class _RawImport:
    """Объявленный импорт до разрешения в модуль проекта."""

    module: str | None
    level: int
    names: tuple[str, ...]
    kind: str


@dataclass(frozen=True)
class _RawDynamic:
    """Строковая или динамическая ссылка на модуль/атрибут."""

    kind: str
    target: str | None
    detail: str


@dataclass(frozen=True)
class _RawClass:
    """Класс модуля и признак абстрактности."""

    name: str
    abstract: bool


@dataclass(frozen=True)
class _RawModule:
    """Разобранный модуль: файл, LOC, импорты, классы и динамические ссылки."""

    name: str
    path: Path
    is_package: bool
    is_main: bool
    loc: int
    classes: tuple[_RawClass, ...]
    imports: tuple[_RawImport, ...]
    dynamics: tuple[_RawDynamic, ...]


@dataclass(frozen=True)
class Edge:
    """Статическая зависимость между модулями с сильнейшей классификацией."""

    source: str
    target: str
    kind: str


@dataclass(frozen=True)
class DynamicEdge:
    """Строковая или динамическая ссылка; `target` пуст, если не разрешилась."""

    source: str
    kind: str
    target: str | None
    detail: str


@dataclass(frozen=True)
class ModuleMetrics:
    """Метрики Martin и размер одного модуля."""

    name: str
    path: str
    loc: int
    classes: int
    abstract_classes: int
    ca: int
    ce: int
    instability: float
    abstractness: float
    distance: float
    imports: tuple[str, ...]


@dataclass(frozen=True)
class PackageMetrics:
    """Агрегированные метрики пакета по всем его модулям, включая `__init__`."""

    name: str
    path: str
    loc: int
    modules: int
    classes: int
    abstract_classes: int
    ca: int
    ce: int
    instability: float
    abstractness: float
    distance: float


@dataclass(frozen=True)
class Cycle:
    """Компонента сильной связности и её вердикт по времени исполнения."""

    members: tuple[str, ...]
    edges: tuple[Edge, ...]
    verdict: str
    break_points: tuple[Edge, ...]


@dataclass(frozen=True)
class LayerViolation:
    """Импорты между слоями против разрешённой матрицы, сгруппированные по паре."""

    source_layer: str
    target_layer: str
    count: int
    examples: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Orphan:
    """Модуль, недостижимый от entrypoints."""

    module: str
    dynamic_hint: bool


@dataclass(frozen=True)
class Report:
    """Полный результат анализа; основа для md, json и mermaid."""

    head: str
    root: str
    summary: dict[str, int]
    modules: tuple[ModuleMetrics, ...]
    packages: tuple[PackageMetrics, ...]
    edges: tuple[Edge, ...]
    dynamic_edges: tuple[DynamicEdge, ...]
    cycles: tuple[Cycle, ...]
    violations: tuple[LayerViolation, ...]
    orphans: tuple[Orphan, ...]
    entrypoints: tuple[str, ...]
    notes: tuple[str, ...]
    max_depth: int
    top: int

    def as_dict(self) -> dict[str, object]:
        """Преобразует отчёт в JSON-совместимый словарь."""
        return {
            'head': self.head,
            'root': self.root,
            'summary': dict(self.summary),
            'entrypoints': list(self.entrypoints),
            'notes': list(self.notes),
            'modules': [
                {
                    'name': module.name,
                    'path': module.path,
                    'loc': module.loc,
                    'classes': module.classes,
                    'abstract_classes': module.abstract_classes,
                    'ca': module.ca,
                    'ce': module.ce,
                    'instability': module.instability,
                    'abstractness': module.abstractness,
                    'distance': module.distance,
                    'imports': list(module.imports),
                }
                for module in self.modules
            ],
            'packages': [
                {
                    'name': package.name,
                    'path': package.path,
                    'loc': package.loc,
                    'modules': package.modules,
                    'classes': package.classes,
                    'abstract_classes': package.abstract_classes,
                    'ca': package.ca,
                    'ce': package.ce,
                    'instability': package.instability,
                    'abstractness': package.abstractness,
                    'distance': package.distance,
                }
                for package in self.packages
            ],
            'edges': [{'source': edge.source, 'target': edge.target, 'kind': edge.kind} for edge in self.edges],
            'dynamic_edges': [
                {
                    'source': edge.source,
                    'kind': edge.kind,
                    'target': edge.target,
                    'detail': edge.detail,
                }
                for edge in self.dynamic_edges
            ],
            'cycles': [
                {
                    'members': list(cycle.members),
                    'verdict': cycle.verdict,
                    'edges': [
                        {'source': edge.source, 'target': edge.target, 'kind': edge.kind} for edge in cycle.edges
                    ],
                    'break_points': [
                        {'source': edge.source, 'target': edge.target, 'kind': edge.kind} for edge in cycle.break_points
                    ],
                }
                for cycle in self.cycles
            ],
            'violations': [
                {
                    'source_layer': violation.source_layer,
                    'target_layer': violation.target_layer,
                    'count': violation.count,
                    'examples': [list(example) for example in violation.examples],
                }
                for violation in self.violations
            ],
            'orphans': [{'module': orphan.module, 'dynamic_hint': orphan.dynamic_hint} for orphan in self.orphans],
        }


def _dotted(node: ast.expr | None) -> str:
    """Возвращает точечное имя выражения или пустую строку."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted(node.value)
        return f'{prefix}.{node.attr}' if prefix else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Subscript):
        return _dotted(node.value)
    return ''


def _is_abstract_class(node: ast.ClassDef) -> bool:
    """Определяет абстрактный или интерфейсный класс."""
    if any(_dotted(base) in ABSTRACT_BASES for base in node.bases):
        return True
    if any(keyword.arg == 'metaclass' and _dotted(keyword.value) in ABSTRACT_METACLASSES for keyword in node.keywords):
        return True
    methods = [item for item in node.body if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)]
    if any(_dotted(decorator) in ABSTRACT_METHODS for method in methods for decorator in method.decorator_list):
        return True
    public = [method for method in methods if not method.name.startswith('__')]
    return bool(public) and all(_raises_not_implemented(method) for method in public)


def _raises_not_implemented(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Класс-интерфейс: каждый публичный метод только объявлен и не реализован."""
    body = [
        statement
        for statement in node.body
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))
    ]
    meaningful = [statement for statement in body if not isinstance(statement, ast.Pass)]
    if not meaningful:
        return False
    return all(
        isinstance(statement, ast.Raise) and _dotted(statement.exc).endswith('NotImplementedError')
        for statement in meaningful
    )


def _module_loc(source: str) -> int:
    """Считает LOC как непустые строки, исключая строки-комментарии."""
    return sum(1 for line in source.splitlines() if line.strip() and not line.lstrip().startswith('#'))


def _collect_classes(tree: ast.Module) -> tuple[_RawClass, ...]:
    """Собирает классы верхнего уровня с признаком абстрактности."""
    return tuple(
        _RawClass(name=node.name, abstract=_is_abstract_class(node))
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    )


def _is_type_checking(node: ast.expr) -> bool:
    """Распознаёт `TYPE_CHECKING` и `typing.TYPE_CHECKING` в условии `if`."""
    if isinstance(node, ast.Name):
        return node.id == 'TYPE_CHECKING'
    if isinstance(node, ast.Attribute):
        return node.attr == 'TYPE_CHECKING'
    if isinstance(node, ast.BoolOp):
        return any(_is_type_checking(value) for value in node.values)
    return False


def _collect_imports(tree: ast.Module) -> tuple[_RawImport, ...]:
    """Собирает импорты с классификацией `module`/`func`/`tc`."""
    imports: list[_RawImport] = []
    _walk_imports(tree, in_function=False, in_type_checking=False, imports=imports)
    return tuple(imports)


def _walk_imports(
    node: ast.AST,
    *,
    in_function: bool,
    in_type_checking: bool,
    imports: list[_RawImport],
) -> None:
    """Обходит AST, помечая импорты внутри функций и `TYPE_CHECKING`."""
    kind = EDGE_TC if in_type_checking else EDGE_FUNC if in_function else EDGE_MODULE
    if _record_import(node, kind, imports):
        return
    _record_dynamic_import(node, EDGE_TC if in_type_checking else EDGE_FUNC, imports)
    if _walk_type_checking(node, in_function=in_function, in_type_checking=in_type_checking, imports=imports):
        return
    if _walk_function(node, in_function=in_function, in_type_checking=in_type_checking, imports=imports):
        return
    for child in ast.iter_child_nodes(node):
        _walk_imports(child, in_function=in_function, in_type_checking=in_type_checking, imports=imports)


def _walk_type_checking(
    node: ast.AST,
    *,
    in_function: bool,
    in_type_checking: bool,
    imports: list[_RawImport],
) -> bool:
    """Обходит ветку `if TYPE_CHECKING`, помечая импорты как `tc`."""
    if not (isinstance(node, ast.If) and _is_type_checking(node.test)):
        return False
    _walk_imports(node.test, in_function=in_function, in_type_checking=in_type_checking, imports=imports)
    for child in node.body:
        _walk_imports(child, in_function=in_function, in_type_checking=True, imports=imports)
    for child in node.orelse:
        _walk_imports(child, in_function=in_function, in_type_checking=in_type_checking, imports=imports)
    return True


def _walk_function(
    node: ast.AST,
    *,
    in_function: bool,
    in_type_checking: bool,
    imports: list[_RawImport],
) -> bool:
    """Обходит тело функции, помечая импорты как `func`."""
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return False
    for decorator in node.decorator_list:
        _walk_imports(decorator, in_function=in_function, in_type_checking=in_type_checking, imports=imports)
    for statement in node.body:
        _walk_imports(statement, in_function=True, in_type_checking=in_type_checking, imports=imports)
    return True


def _record_dynamic_import(node: ast.AST, kind: str, imports: list[_RawImport]) -> None:
    """Добавляет `import_module('src...')` как статическую зависимость."""
    if not isinstance(node, ast.Call):
        return
    module = _dynamic_import_constant(node)
    if module is not None:
        imports.append(_RawImport(module=module, level=0, names=(), kind=kind))


def _record_import(node: ast.AST, kind: str, imports: list[_RawImport]) -> bool:
    """Добавляет `Import`/`ImportFrom` и сообщает, что узел обработан."""
    if isinstance(node, ast.Import):
        imports.extend(_RawImport(module=alias.name, level=0, names=(), kind=kind) for alias in node.names)
        return True
    if isinstance(node, ast.ImportFrom):
        imports.append(_RawImport(module=node.module, level=node.level, names=_import_names(node), kind=kind))
        return True
    return False


def _import_names(node: ast.ImportFrom) -> tuple[str, ...]:
    """Имена `from ... import ...` без разрешения в символы."""
    return tuple(alias.name for alias in node.names)


def _dynamic_import_constant(node: ast.Call) -> str | None:
    """Возвращает константное имя модуля из `import_module`/`__import__`."""
    if _dotted(node.func) not in DYNAMIC_IMPORT_CALLS:
        return None
    target = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == 'name'), None)
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        return target.value
    return None


def _collect_dynamics(tree: ast.Module) -> tuple[_RawDynamic, ...]:
    """Собирает `'src...:attr'`, `import_module(<var>)` и `getattr(obj, 'cap')`."""
    found: list[_RawDynamic] = []
    consumed: set[int] = set()
    _walk_dynamics(tree, found=found, consumed=consumed)
    unique = {(item.kind, item.target, item.detail): item for item in found}
    return tuple(sorted(unique.values(), key=lambda item: (item.kind, item.target or '', item.detail)))


def _walk_dynamics(node: ast.AST, *, found: list[_RawDynamic], consumed: set[int]) -> None:
    """Обходит AST и складывает строковые/динамические ссылки."""
    if isinstance(node, ast.Call):
        _dynamic_call(node, found=found, consumed=consumed)
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in consumed
        and MODULE_REFERENCE.fullmatch(node.value)
    ):
        found.append(_RawDynamic(kind='string', target=node.value, detail=node.value))
    for child in ast.iter_child_nodes(node):
        _walk_dynamics(child, found=found, consumed=consumed)


def _dynamic_call(node: ast.Call, *, found: list[_RawDynamic], consumed: set[int]) -> None:
    """Добавляет ссылку для вызова динамического импорта или `getattr`."""
    name = _dotted(node.func)
    if name in DYNAMIC_IMPORT_CALLS:
        target = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == 'name'), None)
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            consumed.add(id(target))
            found.append(
                _RawDynamic(kind='import', target=target.value, detail=f'import_module({target.value!r})'),
            )
        elif target is not None:
            found.append(
                _RawDynamic(kind='import', target=None, detail=f'import_module({ast.unparse(target)})'),
            )
    if name in {'getattr', 'builtins.getattr'} and len(node.args) >= GETATTR_MIN_ARGS:
        attribute = node.args[1]
        if isinstance(attribute, ast.Constant) and isinstance(attribute.value, str):
            found.append(
                _RawDynamic(
                    kind='getattr',
                    target=None,
                    detail=f'getattr({ast.unparse(node.args[0])}, {attribute.value!r})',
                ),
            )


def _is_main_module(path: Path, tree: ast.Module) -> bool:
    """Модуль запускается сам: `__main__.py` или guard `__name__ == '__main__'`."""
    if path.name == '__main__.py':
        return True
    return any(_is_main_guard(node) for node in ast.walk(tree) if isinstance(node, ast.If))


def _is_main_guard(node: ast.If) -> bool:
    """Проверяет сравнение `__name__` с литералом `__main__`."""
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    left = test.left
    right = test.comparators[0]
    return (
        isinstance(test.ops[0], ast.Eq)
        and isinstance(left, ast.Name)
        and left.id == '__name__'
        and isinstance(right, ast.Constant)
        and right.value == '__main__'
    )


def _module_name(root: Path, path: Path) -> str:
    """Строит точечное имя модуля от корня сканирования."""
    relative = path.relative_to(root)
    parts = list(relative.with_suffix('').parts)
    if parts and parts[-1] == '__init__':
        parts.pop()
    return '.'.join([root.name, *parts]) if parts else root.name


def _scan(root: Path) -> tuple[tuple[_RawModule, ...], tuple[str, ...]]:
    """Разбирает все Python-файлы корня; нечитаемый файл становится заметкой."""
    modules: list[_RawModule] = []
    notes: list[str] = []
    for path in sorted(root.rglob('*.py')):
        if any(part in EXCLUDED_DIRS for part in path.relative_to(root).parts):
            continue
        module = _scan_module(root, path, notes)
        if module is not None:
            modules.append(module)
    return tuple(sorted(modules, key=lambda item: item.name)), tuple(sorted(set(notes)))


def _scan_module(root: Path, path: Path, notes: list[str]) -> _RawModule | None:
    """Читает и разбирает один файл; сбой чтения или синтаксиса — заметка."""
    try:
        source = path.read_text(encoding='utf-8')
        tree = ast.parse(source, filename=str(path))
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        notes.append(f'не разобран `{path.relative_to(root).as_posix()}`: {type(exc).__name__}')
        return None
    return _RawModule(
        name=_module_name(root, path),
        path=path,
        is_package=path.name == '__init__.py',
        is_main=_is_main_module(path, tree),
        loc=_module_loc(source),
        classes=_collect_classes(tree),
        imports=_collect_imports(tree),
        dynamics=_collect_dynamics(tree),
    )


def _longest_module(name: str, module_names: set[str]) -> str | None:
    """Ищет самый длинный существующий префикс импортированного имени."""
    parts = name.split('.')
    for end in range(len(parts), 0, -1):
        candidate = '.'.join(parts[:end])
        if candidate in module_names:
            return candidate
    return None


def _import_base(module_name: str, raw: _RawImport, *, is_package: bool) -> str | None:
    """Разрешает относительный импорт в абсолютное имя пакета."""
    if raw.level == 0:
        return raw.module
    parts = module_name.split('.')
    package_parts = parts if is_package else parts[:-1]
    drop = raw.level - 1
    if drop > len(package_parts):
        return None
    base_parts = package_parts[: len(package_parts) - drop] if drop else package_parts
    if raw.module:
        base_parts = [*base_parts, *raw.module.split('.')]
    return '.'.join(base_parts) or None


def _symbol_target(base: str, name: str, module_names: set[str], reexports: Mapping[tuple[str, str], str]) -> str:
    """Разрешает импортированный символ в подмодуль или модуль-определение."""
    submodule = f'{base}.{name}'
    if submodule in module_names:
        return submodule
    return reexports.get((base, name), base)


def _resolve_targets(
    module: _RawModule,
    raw: _RawImport,
    module_names: set[str],
    reexports: Mapping[tuple[str, str], str],
) -> tuple[str, ...]:
    """Возвращает модули проекта, на которые указывает один импорт."""
    base = _import_base(module.name, raw, is_package=module.is_package)
    if base is None:
        return ()
    resolved_base = _longest_module(base, module_names)
    if resolved_base is None:
        return ()
    if not raw.names or raw.names == ('*',):
        return (resolved_base,)
    return tuple(sorted({_symbol_target(resolved_base, name, module_names, reexports) for name in raw.names}))


def _build_reexports(
    modules: tuple[_RawModule, ...],
    module_names: set[str],
) -> dict[tuple[str, str], str]:
    """Строит карту «пакет + символ -> модуль-определение» по `__init__.py`."""
    reexports: dict[tuple[str, str], str] = {}
    packages = sorted((item for item in modules if item.is_package), key=lambda item: (item.name.count('.'), item.name))
    for package in packages:
        for raw in package.imports:
            if not raw.names or raw.names == ('*',):
                continue
            base = _import_base(package.name, raw, is_package=True)
            if base is None:
                continue
            resolved_base = _longest_module(base, module_names)
            if resolved_base is None:
                continue
            for name in raw.names:
                reexports[(package.name, name)] = _symbol_target(resolved_base, name, module_names, reexports)
    return reexports


def _merge_edge(edges: dict[str, dict[str, str]], source: str, target: str, kind: str) -> None:
    """Сохраняет сильнейшую классификацию для пары модулей."""
    current = edges.setdefault(source, {}).get(target)
    if current is None or EDGE_PRIORITY[kind] > EDGE_PRIORITY[current]:
        edges[source][target] = kind


def _build_edges(
    modules: tuple[_RawModule, ...],
    module_names: set[str],
    graph_names: set[str],
    reexports: Mapping[tuple[str, str], str],
) -> dict[str, dict[str, str]]:
    """Строит граф модулей без пакетных `__init__` и без петель."""
    edges: dict[str, dict[str, str]] = {}
    for module in modules:
        if module.is_package:
            continue
        for raw in module.imports:
            for target in _resolve_targets(module, raw, module_names, reexports):
                if target in graph_names and target != module.name:
                    _merge_edge(edges, module.name, target, raw.kind)
    return edges


def _to_edges(edges: Mapping[str, Mapping[str, str]]) -> tuple[Edge, ...]:
    """Разворачивает словарь рёбер в сортированный кортеж."""
    return tuple(
        Edge(source=source, target=target, kind=kind)
        for source in sorted(edges)
        for target, kind in sorted(edges[source].items())
    )


def _adjacency(edges: Mapping[str, Mapping[str, str]]) -> dict[str, tuple[str, ...]]:
    """Строит список смежности из словаря рёбер."""
    return {source: tuple(sorted(targets)) for source, targets in edges.items()}


def _resolve_entrypoints(
    entries: Sequence[str],
    module_names: set[str],
    base: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Переводит пути entrypoints в модули; путь вне корня становится заметкой."""
    resolved: set[str] = set()
    notes: list[str] = []
    for entry in entries:
        normalized = entry.strip().replace('\\', '/').strip('/')
        if not normalized:
            continue
        relative = normalized.replace('/', '.').removesuffix('.py')
        candidate = relative if relative == base or relative.startswith(f'{base}.') else f'{base}.{relative}'
        if candidate in module_names or any(name.startswith(f'{candidate}.') for name in module_names):
            resolved.add(candidate)
        else:
            notes.append(f'entrypoint вне корня `{base}` или не найден: `{entry}`')
    return tuple(sorted(resolved)), tuple(sorted(set(notes)))


def _entry_modules(roots: tuple[str, ...], graph_names: set[str]) -> tuple[str, ...]:
    """Разворачивает каталог-entrypoint во все его модули графа."""
    expanded: set[str] = set()
    for root in roots:
        expanded.update(name for name in graph_names if name == root or name.startswith(f'{root}.'))
    return tuple(sorted(expanded))


def _reachable(entries: tuple[str, ...], edges: Mapping[str, tuple[str, ...]]) -> set[str]:
    """Обход графа от entrypoints вглубь по импортам."""
    seen: set[str] = set()
    stack = list(entries)
    while stack:
        node = stack.pop()
        if node in seen or node not in edges:
            continue
        seen.add(node)
        stack.extend(edges[node])
    return seen


def _find_cycles(edges: tuple[Edge, ...]) -> tuple[Cycle, ...]:
    """Находит SCC и отделяет import-time цикл от разорванного lazy/tc."""
    adjacency: dict[str, tuple[str, ...]] = {}
    module_adjacency: dict[str, tuple[str, ...]] = {}
    kinds: dict[tuple[str, str], str] = {}
    grouped: dict[str, dict[str, list[str]]] = {}
    for edge in edges:
        grouped.setdefault(edge.source, {}).setdefault(edge.kind, []).append(edge.target)
        kinds[(edge.source, edge.target)] = edge.kind
    for source, groups in grouped.items():
        targets = sorted({target for values in groups.values() for target in values})
        adjacency[source] = tuple(targets)
        module_adjacency[source] = tuple(sorted(groups.get(EDGE_MODULE, [])))
    components = sorted(_Tarjan(adjacency).run())
    return tuple(_cycle(component, adjacency, module_adjacency, kinds) for component in components)


def _cycle(
    members: tuple[str, ...],
    adjacency: Mapping[str, tuple[str, ...]],
    module_adjacency: Mapping[str, tuple[str, ...]],
    kinds: Mapping[tuple[str, str], str],
) -> Cycle:
    """Собирает SCC с внутренними рёбрами и точками разрыва."""
    member_set = set(members)
    internal = tuple(
        Edge(source=source, target=target, kind=kinds[(source, target)])
        for source in members
        for target in adjacency.get(source, ())
        if target in member_set
    )
    import_time = all(
        _reachable((member,), _restrict(module_adjacency, member_set)) >= member_set for member in members
    )
    return Cycle(
        members=members,
        edges=internal,
        verdict=IMPORT_TIME if import_time else BROKEN,
        break_points=() if import_time else tuple(edge for edge in internal if edge.kind != EDGE_MODULE),
    )


def _restrict(adjacency: Mapping[str, tuple[str, ...]], members: set[str]) -> dict[str, tuple[str, ...]]:
    """Оставляет в графе только вершины компоненты."""
    return {
        source: tuple(target for target in targets if target in members)
        for source, targets in adjacency.items()
        if source in members
    }


class _Tarjan:
    """Итеративное состояние алгоритма Tarjan для модульного графа."""

    def __init__(self, edges: Mapping[str, tuple[str, ...]]) -> None:
        """Запоминает граф и обнуляет состояние обхода."""
        self._edges = edges
        self._index: dict[str, int] = {}
        self._low: dict[str, int] = {}
        self._stack: list[str] = []
        self._on_stack: set[str] = set()
        self._components: list[tuple[str, ...]] = []
        self._counter = 0

    def run(self) -> list[tuple[str, ...]]:
        """Обходит все узлы в детерминированном порядке."""
        for node in sorted(self._edges):
            if node not in self._index:
                self._visit(node)
        return self._components

    def _visit(self, node: str) -> None:
        """Открывает узел, обходит потомков и закрывает компоненту."""
        self._enter(node)
        for target in self._edges.get(node, ()):
            self._follow(node, target)
        self._close(node)

    def _enter(self, node: str) -> None:
        """Присваивает узлу индекс и кладёт его в стек."""
        self._index[node] = self._counter
        self._low[node] = self._counter
        self._counter += 1
        self._stack.append(node)
        self._on_stack.add(node)

    def _follow(self, node: str, target: str) -> None:
        """Спускается в непосещённого потомка или обновляет low-link."""
        if target not in self._index:
            self._visit(target)
            self._low[node] = min(self._low[node], self._low[target])
        elif target in self._on_stack:
            self._low[node] = min(self._low[node], self._index[target])

    def _close(self, node: str) -> None:
        """Снимает компоненту, если узел — её корень."""
        if self._low[node] != self._index[node]:
            return
        component: list[str] = []
        while True:
            member = self._stack.pop()
            self._on_stack.discard(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1:
            self._components.append(tuple(sorted(component)))


def _ratio(numerator: int, denominator: int) -> float:
    """Делит, возвращая 0.0 при пустом знаменателе."""
    return round(numerator / denominator, 3) if denominator else 0.0


def _abstractness(classes: int, abstract: int) -> float:
    """Доля абстрактных классов."""
    return _ratio(abstract, classes)


def _distance(instability: float, abstractness: float) -> float:
    """Нормированное расстояние от главной последовательности."""
    return round(abs(abstractness + instability - 1.0), 3)


def _module_metrics(
    modules: tuple[_RawModule, ...],
    edges: Mapping[str, Mapping[str, str]],
    root: Path,
) -> tuple[ModuleMetrics, ...]:
    """Считает Ca/Ce/I/A/D для каждого модуля графа."""
    graph_modules = [item for item in modules if not item.is_package]
    incoming = dict.fromkeys((item.name for item in graph_modules), 0)
    for targets in edges.values():
        for target in targets:
            incoming[target] += 1
    result: list[ModuleMetrics] = []
    for module in graph_modules:
        ca = incoming[module.name]
        ce = len(edges.get(module.name, ()))
        instability = _ratio(ce, ca + ce)
        abstract = sum(1 for item in module.classes if item.abstract)
        abstractness = _abstractness(len(module.classes), abstract)
        result.append(
            ModuleMetrics(
                name=module.name,
                path=module.path.relative_to(root).as_posix(),
                loc=module.loc,
                classes=len(module.classes),
                abstract_classes=abstract,
                ca=ca,
                ce=ce,
                instability=instability,
                abstractness=abstractness,
                distance=_distance(instability, abstractness),
                imports=tuple(sorted(edges.get(module.name, ()))),
            ),
        )
    return tuple(sorted(result, key=lambda item: item.name))


def _package_names(modules: tuple[_RawModule, ...], base: str) -> dict[str, tuple[str, ...]]:
    """Собирает пакеты как префиксы имён модулей глубже корня."""
    prefixes: dict[str, list[str]] = {}
    for module in modules:
        parts = module.name.split('.')
        for depth in range(2, len(parts) + 1):
            prefix = '.'.join(parts[:depth])
            if prefix == base:
                continue
            prefixes.setdefault(prefix, []).append(module.name)
    return {name: tuple(sorted(members)) for name, members in prefixes.items()}


def _package_metrics(
    modules: tuple[_RawModule, ...],
    edges: Mapping[str, Mapping[str, str]],
    base: str,
) -> tuple[PackageMetrics, ...]:
    """Агрегирует метрики по пакетам и их поддеревьям."""
    raw_by_name = {item.name: item for item in modules}
    result: list[PackageMetrics] = []
    for package, members in _package_names(modules, base).items():
        member_set = set(members)
        ca = len(
            {
                source
                for source, targets in edges.items()
                if source not in member_set and member_set.intersection(targets)
            }
        )
        ce = len({target for source in member_set for target in edges.get(source, ()) if target not in member_set})
        classes = sum(len(raw_by_name[member].classes) for member in members)
        abstract = sum(sum(1 for item in raw_by_name[member].classes if item.abstract) for member in members)
        instability = _ratio(ce, ca + ce)
        package_abstractness = _abstractness(classes, abstract)
        result.append(
            PackageMetrics(
                name=package,
                path='/'.join(package.split('.')[1:]),
                loc=sum(raw_by_name[member].loc for member in members),
                modules=len(members),
                classes=classes,
                abstract_classes=abstract,
                ca=ca,
                ce=ce,
                instability=instability,
                abstractness=package_abstractness,
                distance=_distance(instability, package_abstractness),
            ),
        )
    return tuple(sorted(result, key=lambda item: item.name))


def _module_allowed(module: str, allowed: tuple[str, ...]) -> bool:
    """Считать модуль разрешённым, если он совпадает с префиксом или вложен в него."""
    return any(module == prefix or module.startswith(f'{prefix}.') for prefix in allowed)


def _layer(name: str, base: str) -> str | None:
    """Возвращает архитектурный слой модуля или None для корня и чужих имён."""
    parts = name.split('.')
    if len(parts) < MIN_LAYER_PARTS or parts[0] != base:
        return None
    return parts[1]


def _layer_violations(
    modules: tuple[_RawModule, ...],
    module_names: set[str],
    reexports: Mapping[tuple[str, str], str],
    base: str,
) -> tuple[LayerViolation, ...]:
    """Группирует импорты, нарушающие разрешённую матрицу слоёв."""
    grouped: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for module in modules:
        source_layer = _layer(module.name, base)
        if source_layer is None or source_layer not in LAYER_MATRIX:
            continue
        allowed = LAYER_MATRIX[source_layer]
        for raw in module.imports:
            for target in _resolve_targets(module, raw, module_names, reexports):
                target_layer = _layer(target, base)
                if target_layer is None or _module_allowed(target, allowed):
                    continue
                grouped.setdefault((source_layer, target_layer), []).append((module.name, target))
    violations = [
        LayerViolation(
            source_layer=source_layer,
            target_layer=target_layer,
            count=len(pairs),
            examples=tuple(sorted(pairs)[:MAX_EXAMPLES]),
        )
        for (source_layer, target_layer), pairs in grouped.items()
    ]
    return tuple(sorted(violations, key=lambda item: (-item.count, item.source_layer, item.target_layer)))


def _resolve_dynamics(
    modules: tuple[_RawModule, ...],
    module_names: set[str],
    graph_names: set[str],
) -> tuple[DynamicEdge, ...]:
    """Разрешает строковые/динамические ссылки в модули графа."""
    edges: set[DynamicEdge] = set()
    for module in modules:
        if module.is_package:
            continue
        for raw in module.dynamics:
            target = _dynamic_target(raw, module_names, graph_names)
            edges.add(DynamicEdge(source=module.name, kind=raw.kind, target=target, detail=raw.detail))
    return tuple(
        sorted(
            edges,
            key=lambda item: (DYNAMIC_KIND_PRIORITY.get(item.kind, 9), item.source, item.target or '', item.detail),
        )
    )


def _package_targets(
    modules: tuple[_RawModule, ...],
    module_names: set[str],
    graph_names: set[str],
    reexports: Mapping[tuple[str, str], str],
) -> dict[str, tuple[str, ...]]:
    """Собирает импорты пакетных `__init__` как неявные зависимости пакета."""
    targets: dict[str, set[str]] = {}
    for module in modules:
        if not module.is_package:
            continue
        for raw in module.imports:
            for target in _resolve_targets(module, raw, module_names, reexports):
                if target in graph_names and target != module.name:
                    targets.setdefault(module.name, set()).add(target)
    return {name: tuple(sorted(values)) for name, values in targets.items()}


def _ancestor_packages(module: str) -> tuple[str, ...]:
    """Возвращает пакеты-предки модуля от ближайшего к корню."""
    parts = module.split('.')
    return tuple('.'.join(parts[:end]) for end in range(2, len(parts)))


def _dynamic_target(raw: _RawDynamic, module_names: set[str], graph_names: set[str]) -> str | None:
    """Разрешает строковую ссылку в узел графа, если это модуль проекта."""
    if raw.target is None:
        return None
    base = raw.target.split(':', 1)[0]
    resolved = _longest_module(base, module_names)
    return resolved if resolved in graph_names else None


def _facade_edges(
    modules: tuple[_RawModule, ...],
    module_names: set[str],
    graph_names: set[str],
    reexports: Mapping[tuple[str, str], str],
    package_targets: Mapping[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    """Находит импорты модулей, которые адресованы пакетному `__init__`."""
    facades: dict[str, set[str]] = {}
    for module in modules:
        if module.is_package:
            continue
        for raw in module.imports:
            for target in _resolve_targets(module, raw, module_names, reexports):
                if target in package_targets and target not in graph_names:
                    facades.setdefault(module.name, set()).add(target)
    return {source: tuple(sorted(values)) for source, values in facades.items()}


def _reach_adjacency(
    edges: Mapping[str, Mapping[str, str]],
    dynamic_edges: tuple[DynamicEdge, ...],
    graph_names: set[str],
    package_targets: Mapping[str, tuple[str, ...]],
    facade_edges: Mapping[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    """Объединяет статические, динамические и пакетные рёбра для достижимости."""
    targets: dict[str, set[str]] = {name: set() for name in graph_names}
    for source, values in edges.items():
        targets.setdefault(source, set()).update(values)
    for edge in dynamic_edges:
        if edge.target is not None:
            targets.setdefault(edge.source, set()).add(edge.target)
    for source, facade_values in facade_edges.items():
        targets.setdefault(source, set()).update(facade_values)
    for package, package_values in package_targets.items():
        targets.setdefault(package, set()).update(package_values)
    for name in graph_names:
        for package in _ancestor_packages(name):
            targets[name].update(package_targets.get(package, ()))
    return {source: tuple(sorted(values)) for source, values in sorted(targets.items())}


def _dynamic_targets(dynamic_edges: tuple[DynamicEdge, ...]) -> set[str]:
    """Модули, на которые указывают разрешённые динамические ссылки."""
    return {edge.target for edge in dynamic_edges if edge.target is not None}


def _orphan_notes(orphans: tuple[Orphan, ...], raw_by_name: Mapping[str, _RawModule]) -> tuple[str, ...]:
    """Заметки о недостижимых модулях с возможным динамическим импортом."""
    notes: list[str] = []
    for orphan in orphans:
        if not orphan.dynamic_hint:
            continue
        details = sorted({item.detail for item in raw_by_name[orphan.module].dynamics if item.kind == 'import'})
        names = ', '.join(details) or 'цель строкового импорта'
        notes.append(f'`{orphan.module}` недостижим от entrypoints: возможен динамический импорт ({names})')
    return tuple(notes)


def _head_sha() -> str:
    """Возвращает короткий SHA HEAD; вне git или при ошибке — `unknown`."""
    git = shutil.which('git')
    try:
        root = _repository_root()
    except SystemExit:
        return 'unknown'
    if git is None:
        return 'unknown'
    try:
        completed = subprocess.run(  # noqa: S603 - аргументы фиксированы, shell=False
            [git, 'rev-parse', '--short', 'HEAD'],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return 'unknown'
    sha = completed.stdout.strip()
    return sha if completed.returncode == 0 and sha else 'unknown'


def build_report(
    root: Path,
    entrypoints: Sequence[str] = DEFAULT_ENTRYPOINTS,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    top: int = DEFAULT_TOP,
) -> Report:
    """Строит отчёт по дереву `root`.

    Args:
        root: Каталог сканирования; имена модулей начинаются с имени этого каталога.
        entrypoints: Пути точек входа относительно репозитория или корня.
        max_depth: Глубина дерева пакетов и агрегации mermaid.
        top: Сколько строк списков показывать в markdown.

    Returns:
        Детерминированный отчёт без абсолютных путей.
    """
    root = root.resolve()
    max_depth = max(1, max_depth)
    top = max(0, top)
    modules, scan_notes = _scan(root)
    module_names = {module.name for module in modules}
    graph_names = {module.name for module in modules if not module.is_package}
    reexports = _build_reexports(modules, module_names)
    edges_map = _build_edges(modules, module_names, graph_names, reexports)
    edges = _to_edges(edges_map)
    dynamic_edges = _resolve_dynamics(modules, module_names, graph_names)
    package_targets = _package_targets(modules, module_names, graph_names, reexports)
    facade_edges = _facade_edges(modules, module_names, graph_names, reexports, package_targets)
    base = root.name
    entry_roots, entry_notes = _resolve_entrypoints(entrypoints, module_names, base)
    auto_entries = tuple(sorted(module.name for module in modules if module.is_main and not module.is_package))
    all_entries = tuple(sorted(set(_entry_modules(entry_roots, graph_names)).union(auto_entries)))
    reachable = _reachable(
        all_entries,
        _reach_adjacency(edges_map, dynamic_edges, graph_names, package_targets, facade_edges),
    )
    dynamic_targets = _dynamic_targets(dynamic_edges)
    raw_by_name = {module.name: module for module in modules}
    orphans = tuple(
        Orphan(
            module=module.name,
            dynamic_hint=module.name in dynamic_targets or any(item.kind == 'import' for item in module.dynamics),
        )
        for module in modules
        if not module.is_package and module.name not in reachable
    )
    module_metrics = _module_metrics(modules, edges_map, root)
    packages = _package_metrics(modules, edges_map, base)
    cycles = _find_cycles(edges)
    violations = _layer_violations(modules, module_names, reexports, base)
    summary = _summary(modules, graph_names, packages, edges, dynamic_edges, cycles, violations, orphans)
    notes = tuple(sorted(set(scan_notes).union(entry_notes).union(_orphan_notes(orphans, raw_by_name))))
    return Report(
        head=_head_sha(),
        root=base,
        summary=summary,
        modules=module_metrics,
        packages=packages,
        edges=edges,
        dynamic_edges=dynamic_edges,
        cycles=cycles,
        violations=violations,
        orphans=orphans,
        entrypoints=tuple(sorted(set(entry_roots).union(auto_entries))),
        notes=notes,
        max_depth=max_depth,
        top=top,
    )


def _summary(
    modules: tuple[_RawModule, ...],
    graph_names: set[str],
    packages: tuple[PackageMetrics, ...],
    edges: tuple[Edge, ...],
    dynamic_edges: tuple[DynamicEdge, ...],
    cycles: tuple[Cycle, ...],
    violations: tuple[LayerViolation, ...],
    orphans: tuple[Orphan, ...],
) -> dict[str, int]:
    """Собирает счётчики для шапки и JSON."""
    return {
        'modules': len(modules),
        'graph_nodes': len(graph_names),
        'packages': len(packages),
        'loc': sum(item.loc for item in modules),
        'classes': sum(len(item.classes) for item in modules),
        'abstract_classes': sum(sum(1 for entry in item.classes if entry.abstract) for item in modules),
        'edges': len(edges),
        'dynamic_edges': len(dynamic_edges),
        'cycles': len(cycles),
        'import_cycles': sum(1 for cycle in cycles if cycle.verdict == IMPORT_TIME),
        'broken_cycles': sum(1 for cycle in cycles if cycle.verdict == BROKEN),
        'violations': sum(item.count for item in violations),
        'orphans': len(orphans),
        'dynamic_orphans': sum(1 for item in orphans if item.dynamic_hint),
    }


def _tree_lines(report: Report) -> list[str]:
    """Формирует ASCII-дерево пакетов с LOC и числом модулей."""
    lines = [
        (
            f'{report.root}/  LOC {report.summary["loc"]} · модулей {report.summary["modules"]} · '
            f'пакетов {report.summary["packages"]} · классов {report.summary["classes"]}'
        )
    ]
    for package in report.packages:
        depth = package.name.count('.')
        if depth > report.max_depth:
            continue
        lines.append(
            f'{"  " * (depth - 1)}|-- {package.name.split(".")[-1]}/  '
            f'LOC {package.loc} · модулей {package.modules} · классов {package.classes}',
        )
    return lines


def _metrics_rows(report: Report) -> list[str]:
    """Таблица модулей, отсортированных по расстоянию от главной последовательности."""
    ordered = sorted(report.modules, key=lambda item: (-item.distance, -item.ca, -item.loc, item.name))[: report.top]
    rows = ['| модуль | LOC | Ca | Ce | I | A | D |', '|---|---:|---:|---:|---:|---:|---:|']
    rows.extend(
        f'| `{item.name}` | {item.loc} | {item.ca} | {item.ce} | '
        f'{item.instability:.2f} | {item.abstractness:.2f} | {item.distance:.2f} |'
        for item in ordered
    )
    return rows


def _package_rows(report: Report) -> list[str]:
    """Таблица пакетов, отсортированных по расстоянию от главной последовательности."""
    ordered = sorted(
        report.packages,
        key=lambda item: (-item.distance, -item.ca, -item.modules, -item.loc, item.name),
    )[: report.top]
    rows = ['| пакет | LOC | Ca | Ce | I | A | D |', '|---|---:|---:|---:|---:|---:|---:|']
    rows.extend(
        f'| `{item.name}` | {item.loc} | {item.ca} | {item.ce} | '
        f'{item.instability:.2f} | {item.abstractness:.2f} | {item.distance:.2f} |'
        for item in ordered
    )
    return rows


def _cycle_lines(report: Report) -> list[str]:
    """Список SCC с вердиктом и точками разрыва lazy/tc."""
    if not report.cycles:
        return ['Циклы не обнаружены.']
    lines: list[str] = []
    for number, cycle in enumerate(report.cycles[: report.top], start=1):
        members = ' ↔ '.join(f'`{member}`' for member in cycle.members)
        if cycle.verdict == IMPORT_TIME:
            lines.append(f'{number}. {members} — import-time цикл')
            continue
        breaks = ', '.join(f'`{edge.source}` -> `{edge.target}` ({edge.kind})' for edge in cycle.break_points)
        lines.append(f'{number}. {members} — разорван lazy/tc: {breaks or "нет module-пути"}')
    if len(report.cycles) > report.top:
        lines.append(f'… ещё {len(report.cycles) - report.top}.')
    return lines


def _violation_rows(report: Report) -> list[str]:
    """Таблица нарушений слоёв с примерами рёбер."""
    if not report.violations:
        return ['Нарушения матрицы не обнаружены.']
    rows = ['| источник → цель | связей | примеры |', '|---|---:|---|']
    rows.extend(
        f'| `{item.source_layer}` → `{item.target_layer}` | {item.count} | '
        + ', '.join(f'`{source}` → `{target}`' for source, target in item.examples)
        + ' |'
        for item in report.violations
    )
    return rows


def _dynamic_rows(report: Report) -> list[str]:
    """Таблица строковых/динамических рёбер с разрешённой целью."""
    if not report.dynamic_edges:
        return ['Строковых/динамических рёбер нет.']
    rows = ['| источник | тип | цель | деталь |', '|---|---|---|---|']
    rows.extend(
        f'| `{item.source}` | `{item.kind}` | {f"`{item.target}`" if item.target else "—"} | `{item.detail}` |'
        for item in report.dynamic_edges[: report.top]
    )
    if len(report.dynamic_edges) > report.top:
        rows.append(f'| … | | | ещё {len(report.dynamic_edges) - report.top} |')
    return rows


def _orphan_lines(report: Report) -> list[str]:
    """Список недостижимых модулей с пометкой динамического импорта."""
    if not report.orphans:
        return ['Недостижимых модулей нет.']
    lines = []
    for orphan in report.orphans[: report.top]:
        suffix = ' — возможен динамический импорт' if orphan.dynamic_hint else ''
        lines.append(f'- `{orphan.module}`{suffix}')
    if len(report.orphans) > report.top:
        lines.append(f'- … ещё {len(report.orphans) - report.top}.')
    return lines


def render_markdown(report: Report) -> str:
    """Рендерит отчёт в markdown-обзор структуры и архитектурных дефектов."""
    summary = report.summary
    lines = [
        f'# Структура `{report.root}`',
        '',
        f'HEAD `{report.head}`',
        (
            f'Модулей: {summary["modules"]} · узлов графа: {summary["graph_nodes"]} · '
            f'пакетов: {summary["packages"]} · LOC: {summary["loc"]} · '
            f'классов: {summary["classes"]} (абстрактных {summary["abstract_classes"]}) · '
            f'рёбер импорта: {summary["edges"]}'
        ),
        f'Нарушений матрицы: {summary["violations"]}',
        f'Import-time циклов: {summary["import_cycles"]}',
        f'Разорванных SCC: {summary["broken_cycles"]}',
        f'Недостижимых модулей: {summary["orphans"]} · строковых/динамических рёбер: {summary["dynamic_edges"]}',
        '',
        '## Дерево пакетов',
        '',
        '```text',
        *_tree_lines(report),
        '```',
        '',
        '## Entrypoints и недостижимые модули',
        '',
        'Entrypoints: ' + (', '.join(f'`{item}`' for item in report.entrypoints) or 'не найдены'),
        '',
        *_orphan_lines(report),
        '',
        '## Циклы',
        '',
        *_cycle_lines(report),
        '',
        '## Нарушения матрицы',
        '',
        *_violation_rows(report),
        '',
        '## Dynamic/string edges',
        '',
        *_dynamic_rows(report),
        '',
        f'## Метрики Martin: модули (top {report.top} по D)',
        '',
        *_metrics_rows(report),
        '',
        f'## Метрики Martin: пакеты (top {report.top} по D)',
        '',
        *_package_rows(report),
    ]
    if report.notes:
        lines.extend(['', '## Заметки', '', *[f'- {note}' for note in report.notes]])
    return '\n'.join(lines) + '\n'


def render_json(report: Report) -> str:
    """Рендерит отчёт в стабильный JSON-документ."""
    return json.dumps(report.as_dict(), ensure_ascii=False, indent=2, sort_keys=True) + '\n'


def _mermaid_node(module: str, base: str, depth: int) -> str:
    """Агрегирует модуль до узла-пакета заданной глубины."""
    parts = module.split('.')[1:]
    if not parts:
        return base
    return '.'.join(parts[:depth])


def _mermaid_id(name: str) -> str:
    """Безопасный идентификатор узла mermaid."""
    return 'n_' + ''.join(character if character.isalnum() else '_' for character in name)


def render_mermaid(report: Report, *, depth: int | None = None) -> str:
    """Рендерит агрегированный граф пакетов для вставки в markdown."""
    aggregate_depth = max(1, min(depth or report.max_depth, MAX_MERMAID_DEPTH))
    node_loc: dict[str, int] = {}
    node_edges: dict[tuple[str, str], int] = {}
    for item in report.modules:
        node = _mermaid_node(item.name, report.root, aggregate_depth)
        node_loc[node] = node_loc.get(node, 0) + item.loc
    for edge in report.edges:
        source_node = _mermaid_node(edge.source, report.root, aggregate_depth)
        target_node = _mermaid_node(edge.target, report.root, aggregate_depth)
        if source_node == target_node:
            continue
        node_edges[(source_node, target_node)] = node_edges.get((source_node, target_node), 0) + 1
    lines = ['flowchart LR']
    lines.extend(f'    {_mermaid_id(node)}["{node} · {loc} LOC"]' for node, loc in sorted(node_loc.items()))
    lines.extend(
        f'    {_mermaid_id(source)} -->|{count}| {_mermaid_id(target)}'
        for (source, target), count in sorted(node_edges.items())
    )
    return '\n'.join(lines) + '\n'


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разбирает аргументы CLI."""
    parser = argparse.ArgumentParser(description='Read-only карта структуры и архитектурных дефектов src/.')
    parser.add_argument('--root', default=DEFAULT_ROOT, help='каталог сканирования; по умолчанию src')
    parser.add_argument('--format', default='md', choices=('md', 'json', 'mermaid'), help='формат отчёта')
    parser.add_argument('--out', help='файл отчёта; без него вывод в stdout')
    parser.add_argument(
        '--entrypoints',
        default=','.join(DEFAULT_ENTRYPOINTS),
        help='точки входа через запятую (пути относительно репозитория)',
    )
    parser.add_argument('--max-depth', type=int, default=DEFAULT_MAX_DEPTH, help='глубина дерева пакетов')
    parser.add_argument('--top', type=int, default=DEFAULT_TOP, help='сколько строк списков показывать')
    parser.add_argument(
        '--fail-on',
        default='none',
        choices=('violations', 'none'),
        help='exit 2 при нарушениях матрицы или import-time цикле',
    )
    return parser.parse_args(argv)


def _repository_root() -> Path:
    """Ищет корень репозитория по `pyproject.toml` выше скрипта."""
    for candidate in Path(__file__).resolve().parents:
        if (candidate / 'pyproject.toml').is_file():
            return candidate
    raise SystemExit(f'не найден корень репозитория: {Path(__file__).resolve().parent}')


def _resolve_root(value: str) -> Path:
    """Приводит `--root` к абсолютному пути и проверяет, что это каталог."""
    path = Path(value)
    if not path.is_absolute():
        path = _repository_root() / path
    path = path.resolve()
    if not path.is_dir():
        raise SystemExit(f'каталог сканирования не найден: {value}')
    return path


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа CLI: строит отчёт и пишет его в stdout или `--out`."""
    args = _parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    report = build_report(
        _resolve_root(args.root),
        entrypoints=tuple(args.entrypoints.split(',')),
        max_depth=args.max_depth,
        top=args.top,
    )
    renderers: dict[str, Callable[[Report], str]] = {
        'md': render_markdown,
        'json': render_json,
        'mermaid': render_mermaid,
    }
    text = renderers[args.format](report)
    if args.out:
        destination = Path(args.out)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding='utf-8', newline='\n')
    else:
        sys.stdout.write(text)
    if args.fail_on == 'violations' and (report.summary['violations'] or report.summary['import_cycles']):
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
