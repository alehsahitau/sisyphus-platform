"""Проверка политики подавлений ruff для PLC0415 и S608.

`ruff` видит только наличие `# noqa`, но не проверяет, что подавлено именно
безопасное место. Без отдельной проверки `noqa` становится способом отключить
правило где угодно — включая подстановку пользовательского значения в SQL.
Этот скрипт закрывает две политики:

* **PLC0415** (импорт внутри функции). Подавление обязано быть построчным и
  нести причину: глобальный импорт тяжёлой или опциональной зависимости на
  старте, разрыв цикла импортов, тестовый сценарий. Файловый
  `# ruff: noqa: PLC0415` запрещён: он скрывает цену всех импортов модуля.
* **S608** (SQL, собранный строкой). Подавление допустимо только тогда, когда
  каждый подставляемый в строку фрагмент — идентификатор из статического
  источника, а значения идут параметрами (`%s`/`$1`). `noqa` внутри строкового
  литерала подавлением не считается: комментарии разбираются `tokenize`.

Статическим фрагментом считается замкнутый набор форм:

* литерал;
* модульная константа и имя, присвоенное из статических частей;
* переменная цикла по статической коллекции (включая распаковку и `.items()`);
* атрибут записи из статической коллекции (`entry.table` в реестре);
* `join`/`format` от константы, `len`/`sorted`/`tuple`/`set` от статики;
* пересечение (`&`) со статической коллекцией — результат ограничен ею;
* вызов функции проекта без аргументов (объявленный в коде реестр);
* имя, импортированное из `src.*` в верхнем регистре (константа по конвенции).

Проверка не доказывает безопасность SQL: она не прослеживает данные через
несколько модулей и не видит вызовы извне дерева. Это осознанная цена за
проверяемое правило вместо `noqa` без причины. Границы анализа, состав
статических форм и причины отказа от per-file ignore — `docs/arch/lint_policy.md`.

Запуск:
    uv run python scripts/quality/ruff_policy.py              # корень репозитория
    uv run python scripts/quality/ruff_policy.py src tests    # только указанные пути

Код возврата 1 при находках.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
if not (REPO_ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {REPO_ROOT}')
#: Те же границы, что у `ruff check .`: отдельные проекты и не-Python каталоги.
EXCLUDED_DIRS = frozenset(
    {
        '.git',
        '.venv',
        '.web',
        'node_modules',
        '__pycache__',
        '.ruff_cache',
        '.mypy_cache',
        '.pytest_cache',
        'worktrees',
        'logs',
        'db',
        'migrations',
        'spikes',
    }
)
EXCLUDED_PREFIXES = ('devtools/agent/',)
NOQA = re.compile(r'#\s*(?P<file_scope>ruff:\s*)?noqa:\s*(?P<codes>[A-Z]+[0-9]+(?:[,\s]+[A-Z]+[0-9]+)*)(?P<rest>.*)$')
NOQA_REASON = re.compile(r'^\s*(?:-|—|:)\s*(?P<text>\S.*?)\s*$')
#: Причина — хотя бы слово-категория («DTO», «после skip»); пустая не годится.
MIN_REASON_WORDS = 1
SQL_KEYWORD = re.compile(r'\b(?:SELECT|INSERT|UPDATE|DELETE|WITH|VALUES|CREATE|ALTER|DROP|TRUNCATE)\b', re.IGNORECASE)
#: Вызовы, которые не порождают новое значение из данных, а собирают статику.
COLLECTION_CALLS = frozenset({'len', 'sorted', 'tuple', 'list', 'set', 'frozenset', 'reversed', 'enumerate'})
MUTATING_METHODS = frozenset({'append', 'extend', 'add', 'update'})
CHECKED_CODES = ('PLC0415', 'S608')
#: Глубина разрешения имён: защита от циклов в графе присваиваний.
MAX_DEPTH = 8
_SCOPE_NODES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)
#: Собственный модуль не сканируется: docstring правил содержит примеры `noqa`.
SELF = Path(__file__).resolve()


@dataclass(frozen=True)
class Finding:
    """Нарушение политики подавлений."""

    path: Path
    line: int
    rule: str
    detail: str


@dataclass
class _Bindings:
    """Связывания имён в одной области видимости."""

    assigns: dict[str, list[ast.expr]] = field(default_factory=dict)
    #: Пары «источник перебора, индекс элемента»: распаковка кортежа в цикле
    #: привязывает имя к конкретной позиции, а не к элементу целиком.
    loops: dict[str, list[tuple[ast.expr, int | None]]] = field(default_factory=dict)
    params: dict[str, int] = field(default_factory=dict)
    mutations: dict[str, list[ast.Call]] = field(default_factory=dict)
    untracked: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _Suppressions:
    """Собранные `noqa` файла: коды и причины по строкам и на уровне файла."""

    line_codes: dict[int, set[str]]
    line_reasons: dict[int, str]
    file_codes: set[str]
    file_reason: str


def _iter_files(roots: list[Path]) -> Iterator[Path]:
    for root in roots:
        if root.is_file() and root.suffix == '.py':
            if root.resolve() != SELF:
                yield root
            continue
        for path in sorted(root.rglob('*.py')):
            if EXCLUDED_DIRS.intersection(path.parts) or path.resolve() == SELF:
                continue
            yield path


def _is_excluded_project(path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return False
    return relative.startswith(EXCLUDED_PREFIXES)


def _comment_tokens(text: str) -> list[tuple[int, str]]:
    """Настоящие комментарии по `tokenize`: `noqa` внутри литерала — не подавление."""
    comments: list[tuple[int, str]] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                comments.append((token.start[0], token.string))
    except (tokenize.TokenError, IndentationError):
        return []
    return comments


def _collect_suppressions(comments: list[tuple[int, str]]) -> _Suppressions:
    line_codes: dict[int, set[str]] = {}
    line_reasons: dict[int, str] = {}
    file_codes: set[str] = set()
    file_reasons: list[str] = []
    for number, comment in comments:
        match = NOQA.search(comment)
        if match is None:
            continue
        codes = {code.strip() for code in re.split(r'[,\s]+', match.group('codes')) if code}
        if match.group('file_scope'):
            file_codes |= codes
            file_reasons.append(match.group('rest'))
        else:
            line_codes.setdefault(number, set()).update(codes)
            line_reasons[number] = match.group('rest')
    return _Suppressions(line_codes, line_reasons, file_codes, ' '.join(file_reasons))


def _reason_is_missing(rest: str) -> bool:
    match = NOQA_REASON.match(rest)
    if match is None:
        return True
    return len(match.group('text').split()) < MIN_REASON_WORDS


class _ModuleIndex:
    """AST-индекс одного модуля: области видимости, связывания и импорты."""

    def __init__(self, path: Path, tree: ast.Module) -> None:
        self.path = path
        self.tree = tree
        self.parents: dict[ast.AST, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
        self.imports: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = node.module
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.imports[alias.asname or alias.name.split('.')[0]] = alias.name
        self.bindings: dict[ast.AST, _Bindings] = {
            scope: self._collect_bindings(scope) for scope in ast.walk(tree) if isinstance(scope, _SCOPE_NODES)
        }

    def _collect_bindings(self, scope: ast.AST) -> _Bindings:
        bindings = _Bindings()
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._collect_params(scope, bindings)
        for node in self._inner_nodes(scope):
            self._bind_node(node, bindings)
        return bindings

    @staticmethod
    def _collect_params(scope: ast.FunctionDef | ast.AsyncFunctionDef, bindings: _Bindings) -> None:
        for index, arg in enumerate([*scope.args.posonlyargs, *scope.args.args]):
            bindings.params[arg.arg] = index
        for arg in scope.args.kwonlyargs:
            bindings.params[arg.arg] = -1
        for extra in (scope.args.vararg, scope.args.kwarg):
            if extra is not None:
                bindings.untracked.add(extra.arg)

    def _bind_node(self, node: ast.AST, bindings: _Bindings) -> None:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                self._bind_target(bindings, target, node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            self._bind_target(bindings, node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            self._bind_loop_target(bindings, node.target, node.iter)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            bindings.untracked.add(node.target.id)
        elif isinstance(node, ast.Subscript):
            self._bind_subscript(node, bindings)
        elif isinstance(node, ast.Call):
            self._bind_method_call(node, bindings)

    def _inner_nodes(self, scope: ast.AST) -> Iterator[ast.AST]:
        """Обойти тело области видимости, не заходя во вложенные области."""
        stack = list(ast.iter_child_nodes(scope))
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            yield node
            stack.extend(ast.iter_child_nodes(node))

    @staticmethod
    def _bind_target(bindings: _Bindings, target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, ast.Name):
            bindings.assigns.setdefault(target.id, []).append(value)

    def _bind_loop_target(self, bindings: _Bindings, target: ast.expr, iterable: ast.expr) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for index, item in enumerate(target.elts):
                if isinstance(item, ast.Name):
                    bindings.loops.setdefault(item.id, []).append((iterable, index))
                elif isinstance(item, (ast.Tuple, ast.List)):
                    # Вложенную распаковку не разворачиваем: элемент не доказан.
                    self._bind_loop_target(bindings, item, iterable)
            return
        if isinstance(target, ast.Name):
            bindings.loops.setdefault(target.id, []).append((iterable, None))

    @staticmethod
    def _bind_subscript(node: ast.Subscript, bindings: _Bindings) -> None:
        if isinstance(node.ctx, ast.Store) and isinstance(node.value, ast.Name):
            bindings.untracked.add(node.value.id)

    @staticmethod
    def _bind_method_call(node: ast.Call, bindings: _Bindings) -> None:
        if not isinstance(node.func, ast.Attribute) or not isinstance(node.func.value, ast.Name):
            return
        owner = node.func.value.id
        if node.func.attr in MUTATING_METHODS:
            bindings.mutations.setdefault(owner, []).append(node)
        else:
            bindings.untracked.add(owner)

    def scope_of(self, node: ast.AST) -> ast.AST:
        """Ближайшая объемлющая область видимости."""
        current = self.parents.get(node)
        while current is not None and current not in self.bindings:
            current = self.parents.get(current)
        return current if current is not None else self.tree

    def _outer_scope(self, scope: ast.AST) -> ast.AST | None:
        parent = self.parents.get(scope)
        while parent is not None and parent not in self.bindings:
            parent = self.parents.get(parent)
        return parent

    def is_static(self, expr: ast.expr, scope: ast.AST, depth: int = 0) -> bool:
        """Доказан ли статический источник фрагмента SQL."""
        if depth > MAX_DEPTH:
            return False
        if isinstance(expr, ast.Constant):
            return True
        if isinstance(expr, ast.Name):
            return self._name_static(expr.id, scope, depth)
        if isinstance(expr, ast.Attribute):
            return self.is_static(expr.value, scope, depth)
        return self._value_static(expr, scope, depth)

    def _value_static(self, expr: ast.expr, scope: ast.AST, depth: int) -> bool:
        if isinstance(expr, ast.BinOp):
            return self._binop_static(expr, scope, depth)
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return all(self.is_static(item, scope, depth) for item in expr.elts)
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            # Условие только сужает выборку, поэтому статичность элемента
            # проверяется без него.
            return self.is_static(expr.elt, scope, depth)
        if isinstance(expr, (ast.Dict, ast.DictComp)):
            return self._mapping_static(expr, scope, depth)
        if isinstance(expr, ast.Subscript):
            return self.is_static(expr.value, scope, depth) and self._slice_static(expr.slice, scope, depth)
        return self._tail_static(expr, scope, depth)

    def _mapping_static(self, expr: ast.Dict | ast.DictComp, scope: ast.AST, depth: int) -> bool:
        if isinstance(expr, ast.DictComp):
            return self.is_static(expr.key, scope, depth) and self.is_static(expr.value, scope, depth)
        return all(self.is_static(item, scope, depth) for item in [*expr.keys, *expr.values] if item is not None)

    def _tail_static(self, expr: ast.expr, scope: ast.AST, depth: int) -> bool:
        if isinstance(expr, ast.JoinedStr):
            return all(
                self.is_static(value.value, scope, depth)
                for value in expr.values
                if isinstance(value, ast.FormattedValue)
            )
        if isinstance(expr, ast.UnaryOp):
            return self.is_static(expr.operand, scope, depth)
        if isinstance(expr, ast.IfExp):
            return self.is_static(expr.body, scope, depth) and self.is_static(expr.orelse, scope, depth)
        if isinstance(expr, ast.Call):
            return self._call_static(expr, scope, depth)
        return False

    def _slice_static(self, node: ast.expr, scope: ast.AST, depth: int) -> bool:
        if isinstance(node, ast.Slice):
            parts = [part for part in (node.lower, node.upper, node.step) if part is not None]
            return all(self.is_static(part, scope, depth) for part in parts)
        return self.is_static(node, scope, depth)

    def _binop_static(self, expr: ast.BinOp, scope: ast.AST, depth: int) -> bool:
        left = self.is_static(expr.left, scope, depth)
        right = self.is_static(expr.right, scope, depth)
        # `x & constant` ограничен константой; `x | constant` — нет, поэтому не принимается.
        if isinstance(expr.op, ast.BitAnd):
            return left or right
        return left and right

    def _call_static(self, expr: ast.Call, scope: ast.AST, depth: int) -> bool:
        func = expr.func
        if isinstance(func, ast.Name):
            return self._named_call_static(func.id, expr, scope, depth)
        if isinstance(func, ast.Attribute) and func.attr in {'join', 'format'}:
            return self._join_static(func.value, expr, scope, depth)
        return False

    def _named_call_static(self, name: str, expr: ast.Call, scope: ast.AST, depth: int) -> bool:
        if name in COLLECTION_CALLS and len(expr.args) == 1 and not expr.keywords:
            return self.is_static(expr.args[0], scope, depth)
        local = self._local_function(name, scope)
        if local is not None:
            return self._returns_static(local, depth)
        return not expr.args and not expr.keywords and self._imported_zero_arg_call(name)

    def _join_static(self, separator: ast.expr, expr: ast.Call, scope: ast.AST, depth: int) -> bool:
        if not self.is_static(separator, scope, depth):
            return False
        arguments = [*expr.args, *(keyword.value for keyword in expr.keywords)]
        return all(self.is_static(argument, scope, depth) for argument in arguments)

    def _local_function(self, name: str, scope: ast.AST) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        current: ast.AST | None = scope
        while current is not None:
            if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)) and current.name == name:
                return current
            current = self._outer_scope(current)
        for node in self.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                return node
        return None

    def _returns_static(self, func: ast.FunctionDef | ast.AsyncFunctionDef, depth: int) -> bool:
        """Функция возвращает только статику: объявленный в коде источник."""
        returns = [node for node in ast.walk(func) if isinstance(node, ast.Return) and self.scope_of(node) is func]
        if not returns:
            return False
        return all(node.value is not None and self.is_static(node.value, func, depth + 1) for node in returns)

    def _imported_zero_arg_call(self, name: str) -> bool:
        """Вызов функции проекта без аргументов: реестр объявлен в коде."""
        module = self.imports.get(name)
        return module is not None and module.startswith('src.')

    def _name_static(self, name: str, scope: ast.AST, depth: int) -> bool:
        current: ast.AST | None = scope
        while current is not None:
            bindings = self.bindings.get(current)
            if bindings is not None:
                if name in bindings.params:
                    return self._param_static(current, name, depth)
                if name in bindings.assigns or name in bindings.loops:
                    return self._binding_static(bindings, name, current, depth)
            current = self._outer_scope(current)
        return self._imported_static(name)

    def _imported_static(self, name: str) -> bool:
        """Импортированная константа проекта: верхний регистр по конвенции."""
        module = self.imports.get(name)
        return module is not None and name.upper() == name and module.startswith('src.')

    def _binding_static(self, bindings: _Bindings, name: str, scope: ast.AST, depth: int) -> bool:
        if name in bindings.untracked:
            return False
        values = bindings.assigns.get(name, [])
        iterables = bindings.loops.get(name, [])
        mutations = bindings.mutations.get(name, [])
        if not (values or iterables or mutations):
            return False
        if not all(self.is_static(value, scope, depth + 1) for value in values):
            return False
        if not all(self._element_static(iterable, index, scope, depth + 1) for iterable, index in iterables):
            return False
        return all(
            not call.keywords and all(self.is_static(arg, scope, depth + 1) for arg in call.args) for call in mutations
        )

    def _element_static(self, iterable: ast.expr, index: int | None, scope: ast.AST, depth: int) -> bool:
        """Статичен ли элемент, привязанный к имени в цикле."""
        if index is None:
            return self._iterable_static(iterable, scope, depth)
        if (
            isinstance(iterable, ast.Call)
            and isinstance(iterable.func, ast.Attribute)
            and iterable.func.attr == 'items'
        ):
            return self._mapping_side_static(iterable.func.value, index, scope, depth)
        if isinstance(iterable, (ast.Tuple, ast.List, ast.Set)):
            return self._sequence_element_static(iterable, index, scope, depth)
        return self._iterable_static(iterable, scope, depth)

    def _sequence_element_static(
        self, sequence: ast.Tuple | ast.List | ast.Set, index: int, scope: ast.AST, depth: int
    ) -> bool:
        if not sequence.elts:
            return False
        checks: list[bool] = []
        for element in sequence.elts:
            if isinstance(element, (ast.Tuple, ast.List)):
                checks.append(index < len(element.elts) and self.is_static(element.elts[index], scope, depth))
            else:
                checks.append(self.is_static(element, scope, depth))
        return all(checks)

    def _mapping_side_static(self, source: ast.expr, index: int, scope: ast.AST, depth: int) -> bool:
        literal = self._literal_of(source, scope)
        if not isinstance(literal, ast.Dict):
            return False
        side = literal.keys if index == 0 else literal.values
        return all(self.is_static(item, scope, depth) for item in side if item is not None)

    def _literal_of(self, expr: ast.expr, scope: ast.AST) -> ast.expr:
        """Развернуть имя в единственное присвоенное значение в текущей области."""
        current: ast.AST | None = scope
        while current is not None:
            bindings = self.bindings.get(current)
            if bindings is not None and isinstance(expr, ast.Name):
                values = bindings.assigns.get(expr.id)
                if values is not None:
                    return values[0] if len(values) == 1 else expr
            current = self._outer_scope(current)
        return expr

    def _iterable_static(self, iterable: ast.expr, scope: ast.AST, depth: int) -> bool:
        if isinstance(iterable, ast.Call):
            func = iterable.func
            if isinstance(func, ast.Attribute) and func.attr in {'items', 'keys', 'values'}:
                return self.is_static(func.value, scope, depth)
            if isinstance(func, ast.Name) and func.id in COLLECTION_CALLS and len(iterable.args) == 1:
                return self._iterable_static(iterable.args[0], scope, depth)
        return self.is_static(iterable, scope, depth)

    def _param_static(self, scope: ast.AST, name: str, depth: int) -> bool:
        """Параметр статичен, если все вызовы функции в модуле передают статику."""
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        positional = [arg.arg for arg in [*scope.args.posonlyargs, *scope.args.args]]
        is_method = bool(positional) and positional[0] in {'self', 'cls'}
        params = [*positional[1:], *(arg.arg for arg in scope.args.kwonlyargs)] if is_method else positional
        provable = (
            name in params
            and scope.args.vararg is None
            and scope.args.kwarg is None
            # Публичный метод могут звать извне модуля: доказать аргументы нельзя.
            and (not is_method or scope.name.startswith('_'))
        )
        if not provable:
            return False
        calls = self._calls_to(scope.name, is_method)
        return bool(calls) and self._arguments_static(calls, name, positional[1:] if is_method else positional, depth)

    def _arguments_static(self, calls: list[ast.Call], name: str, positional: list[str], depth: int) -> bool:
        for call in calls:
            arguments = self._argument_map(call, positional)
            if arguments is None or name not in arguments:
                return False
            if not self.is_static(arguments[name], self.scope_of(call), depth + 1):
                return False
        return True

    def _calls_to(self, name: str, is_method: bool) -> list[ast.Call]:
        calls: list[ast.Call] = []
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            if self._is_target_call(node, name, is_method):
                calls.append(node)
        return calls

    @staticmethod
    def _is_target_call(node: ast.Call, name: str, is_method: bool) -> bool:
        func = node.func
        if not is_method:
            return isinstance(func, ast.Name) and func.id == name
        return (
            isinstance(func, ast.Attribute)
            and func.attr == name
            and isinstance(func.value, ast.Name)
            and func.value.id in {'self', 'cls'}
        )

    @staticmethod
    def _argument_map(call: ast.Call, positional: list[str]) -> dict[str, ast.expr] | None:
        if any(isinstance(arg, ast.Starred) for arg in call.args):
            return None
        if any(keyword.arg is None for keyword in call.keywords):
            return None
        arguments = dict(zip(positional, call.args, strict=False))
        arguments.update({keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None})
        return arguments


def _looks_like_sql(expr: ast.JoinedStr) -> bool:
    literal = ''.join(
        value.value for value in expr.values if isinstance(value, ast.Constant) and isinstance(value.value, str)
    )
    return bool(SQL_KEYWORD.search(literal))


def _suppressed(suppressions: _Suppressions, node: ast.JoinedStr, code: str) -> bool:
    if code in suppressions.file_codes:
        return True
    start = node.lineno
    end = node.end_lineno or node.lineno
    return any(code in suppressions.line_codes.get(number, set()) for number in range(start, end + 1))


def _reason_findings(path: Path, suppressions: _Suppressions) -> list[Finding]:
    findings: list[Finding] = []
    for number, codes in suppressions.line_codes.items():
        for code in CHECKED_CODES:
            if code in codes and _reason_is_missing(suppressions.line_reasons.get(number, '')):
                findings.append(Finding(path, number, code, 'noqa подавляет правило без причины'))
    for code in CHECKED_CODES:
        if code not in suppressions.file_codes:
            continue
        if code == 'PLC0415':
            findings.append(Finding(path, 1, code, 'файловый noqa запрещён: причина нужна на месте импорта'))
        elif _reason_is_missing(suppressions.file_reason):
            findings.append(Finding(path, 1, code, 'файловый noqa подавляет правило без причины'))
    return findings


def _sql_findings(index: _ModuleIndex, suppressions: _Suppressions) -> list[Finding]:
    findings: list[Finding] = []
    for node in ast.walk(index.tree):
        if not isinstance(node, ast.JoinedStr) or not _looks_like_sql(node):
            continue
        if not _suppressed(suppressions, node, 'S608'):
            continue
        scope = index.scope_of(node)
        for value in node.values:
            if isinstance(value, ast.FormattedValue) and not index.is_static(value.value, scope):
                fragment = ast.unparse(value.value)
                findings.append(
                    Finding(index.path, value.lineno, 'S608', f'подставляется нестатический фрагмент: {fragment}')
                )
    return findings


def scan(roots: list[Path]) -> list[Finding]:
    """Собрать нарушения политики noqa по указанным путям."""
    findings: list[Finding] = []
    for path in _iter_files(roots):
        if _is_excluded_project(path):
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError) as exc:
            print(f'warn  {path}: не прочитан ({type(exc).__name__}), правила не применены', file=sys.stderr)
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        suppressions = _collect_suppressions(_comment_tokens(text))
        findings.extend(_reason_findings(path, suppressions))
        findings.extend(_sql_findings(_ModuleIndex(path, tree), suppressions))
    return findings


def main(argv: list[str] | None = None) -> int:
    """Напечатать нарушения и вернуть код 1, если они есть."""
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    roots = [Path(item) for item in args] or [REPO_ROOT]
    missing = [str(root) for root in roots if not root.exists()]
    if missing:
        print(f'error путь не найден: {", ".join(missing)}', file=sys.stderr)
        return 2
    findings = scan(roots)
    for item in sorted(findings, key=lambda finding: (str(finding.path), finding.line, finding.rule)):
        print(f'ERROR {item.path}:{item.line} [{item.rule}] {item.detail}')
    print(f'\nнарушений политики: {len(findings)}', file=sys.stderr)
    return 1 if findings else 0


if __name__ == '__main__':
    raise SystemExit(main())
