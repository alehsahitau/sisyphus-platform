"""Проверки политики логирования, которые не ловятся линтером общего назначения.

Правила:

* L1 (error) — `FATAL` вне разрешённых файлов. Уровень предназначен для
  сценариев, которые нельзя продолжить; расширение списка — осознанное решение.
* L2 (warning) — `except`, который молча проглатывает ошибку: в теле нет вызова
  логгера, `raise`, а сам `except` не помечен `noqa`. Такие места теряют
  причину инцидента; допустимы только с явным обоснованием. Импортированный
  алиас функции, которая сама логирует (`fail_envelope` как `_fail`), считается
  следом; смешанный набор с реальной ошибкой (`TimeoutError`, `OSError`) не
  становится контрольным потоком.
* L3 (warning) — отдельный, не валящий гейт сигнал: обработчик ловит только
  контрольный поток (`CancelledError`, `TimeoutError`, `StopAsyncIteration`) и
  не логирует, либо `contextlib.suppress(...)` используется без `noqa`.

Запуск:
    uv run python scripts/quality/observability_lint.py            # весь src/
    uv run python scripts/quality/observability_lint.py src/app    # только путь

Код возврата 1 при наличии L1; L2/L3 — предупреждения и не валят гейт.
"""

from __future__ import annotations

import ast
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
if not (REPO_ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {REPO_ROOT}')
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts.quality._common import LOG_METHODS, LOG_OWNERS  # noqa: E402 - путь к корню выставлен выше

SRC_ROOT = REPO_ROOT / 'src'
EXCLUDED_DIRS = frozenset({'__pycache__', '.venv', '.git', 'node_modules'})

#: Файлы, где FATAL действительно означает «продолжить нельзя».
FATAL_ALLOWED = frozenset(
    {
        'src/infrastructure/logging/logger.py',
        'src/agent_core/agent_tracing/tracing.py',
        'src/agent_core/persistence/checkpointer.py',
        'src/agent_core/agents/middlewares/model_fallback.py',
        'src/bootstrap/entrypoints/worker.py',
        # Unified task-worker повторяет семантику run/memory worker'а: без
        # PostgreSQL, пула или advisory lock процесс не стартует, а ошибка
        # после захвата lock останавливает оба loop'а.
        'src/bootstrap/entrypoints/task_worker.py',
        'src/bootstrap/entrypoints/memory_worker.py',
        # Граница запуска: без активного KEK в production процесс не может
        # продолжать (контейнер и UI-процесс поднимают Vault до запросов).
        'src/bootstrap/container.py',
        'src/ui_reflex/app.py',
        # Тест проверяет сам уровень FATAL: вызов здесь — предмет проверки,
        # а не операционное событие.
        'tests/unit/infrastructure/test_logging.py',
    }
)
#: Исключения управления ходом исполнения: их перехват без лога — не L2.
CONTROL_FLOW_EXCEPTIONS = frozenset({'CancelledError', 'TimeoutError', 'StopAsyncIteration'})

#: Имена уровней, дающих `FATAL` при вызове `.log(level, ...)`.
_FATAL_LEVEL_NAMES = frozenset({'FATAL', 'CRITICAL'})


@dataclass(frozen=True, slots=True)
class Finding:
    """Одна находка правила."""

    rule: str
    path: Path
    line: int
    detail: str
    error: bool


@dataclass(slots=True)
class _ModuleContext:
    """Точечные сведения текущего модуля для разбора тел `except`."""

    logging_helpers: frozenset[str]
    suppress_names: frozenset[str]
    contextlib_names: frozenset[str]


def _iter_files(roots: list[Path]) -> Iterator[Path]:
    for root in roots:
        if root.is_file() and root.suffix == '.py':
            yield root
            continue
        for path in root.rglob('*.py'):
            if any(part in EXCLUDED_DIRS for part in path.parts):
                continue
            yield path


def _owner_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f'{_owner_name(node.value)}.{node.attr}'
    return ''


def _is_log_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    owner = _owner_name(node.func.value)
    if node.func.attr in LOG_METHODS:
        return owner in LOG_OWNERS
    if node.func.attr == 'log':
        return owner in LOG_OWNERS or owner == 'logging'
    return False


def _is_logger_call(node: ast.AST) -> bool:
    """`logging.getLogger(...)` тоже считается явной работой с логгером."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    return node.func.attr in {'getLogger', 'get_logger'}


def _line_has_noqa(source_lines: list[str], line: int) -> bool:
    text = source_lines[line - 1] if 0 <= line - 1 < len(source_lines) else ''
    return 'noqa' in text


def _function_logs(node: ast.AST) -> bool:
    """Гарантирует ли функция запись в логгер вне вложенных `except`-веток.

    Лог только в `except` внутри helper'а не доказывает, что исходный отказ
    будет записан: вызов может завершиться успешно и не оставить следа.
    """
    stack = list(getattr(node, 'body', []))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ExceptHandler)):
            continue
        if _is_log_call(current):
            return True
        stack.extend(ast.iter_child_nodes(current))
    return False


def _import_aliases(tree: ast.AST) -> dict[str, tuple[str, str]]:
    aliases: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.name == '*':
                    continue
                aliases[alias.asname or alias.name] = (node.module, alias.name)
    return aliases


def _module_definitions(module: str, cache: dict[Path, dict[str, ast.AST]]) -> dict[str, ast.AST]:
    path = REPO_ROOT.joinpath(*module.split('.')).with_suffix('.py')
    if not path.is_file():
        return {}
    if path not in cache:
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        except OSError, UnicodeDecodeError, SyntaxError:
            cache[path] = {}
        else:
            cache[path] = {
                node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    return cache[path]


def _logging_helper_names(
    tree: ast.AST,
    aliases: dict[str, tuple[str, str]],
    module_cache: dict[Path, dict[str, ast.AST]],
) -> frozenset[str]:
    local_defs = {
        node.name: node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    helpers = {name for name, node in local_defs.items() if _function_logs(node)}
    for local_name, (module, original) in aliases.items():
        target = _module_definitions(module, module_cache).get(original)
        if target is not None and _function_logs(target):
            helpers.add(local_name)
    return frozenset(helpers)


def _suppress_context(tree: ast.AST) -> tuple[frozenset[str], frozenset[str]]:
    names: set[str] = set()
    contextlib_names: set[str] = {'contextlib'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'contextlib':
                    contextlib_names.add(alias.asname or 'contextlib')
        elif isinstance(node, ast.ImportFrom) and node.module == 'contextlib' and node.level == 0:
            for alias in node.names:
                if alias.name == 'suppress':
                    names.add(alias.asname or alias.name)
    return frozenset(names), frozenset(contextlib_names)


def _module_context(tree: ast.AST, module_cache: dict[Path, dict[str, ast.AST]]) -> _ModuleContext:
    aliases = _import_aliases(tree)
    suppress_names, contextlib_names = _suppress_context(tree)
    return _ModuleContext(
        logging_helpers=_logging_helper_names(tree, aliases, module_cache),
        suppress_names=suppress_names,
        contextlib_names=contextlib_names,
    )


def _handler_calls_logging(handler: ast.ExceptHandler, context: _ModuleContext) -> bool:
    for node in ast.walk(handler):
        if not isinstance(node, ast.Call):
            continue
        if _is_log_call(node) or _is_logger_call(node):
            return True
        if isinstance(node.func, ast.Name) and node.func.id in context.logging_helpers:
            return True
    return False


def _exception_names(node: ast.expr | None) -> tuple[str, ...]:
    if node is None:
        return ()
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        return (node.attr,)
    if isinstance(node, ast.Tuple):
        return tuple(name for element in node.elts for name in _exception_names(element))
    return ()


def _is_control_flow_handler(handler: ast.ExceptHandler) -> bool:
    names = _exception_names(handler.type)
    return bool(names) and all(name in CONTROL_FLOW_EXCEPTIONS for name in names)


def _is_suppress_call(call: ast.Call, context: _ModuleContext) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id in context.suppress_names:
        return True
    return (
        isinstance(func, ast.Attribute)
        and func.attr == 'suppress'
        and isinstance(func.value, ast.Name)
        and func.value.id in context.contextlib_names
    )


def _classify_handler(
    handler: ast.ExceptHandler,
    source_lines: list[str],
    context: _ModuleContext,
) -> str | None:
    """Вернуть правило обработчика либо `None`, если он оставляет след."""
    if _line_has_noqa(source_lines, handler.lineno):
        return None
    if _handler_calls_logging(handler, context):
        return None
    if _is_control_flow_handler(handler):
        return 'L3'
    if any(isinstance(node, ast.Raise) for node in ast.walk(handler)):
        return None
    return 'L2'


def _log_level_arg(node: ast.Call) -> ast.expr | None:
    """Вернуть выражение уровня из `.log(level, ...)` (позиционно или `level=`)."""
    if node.args:
        return node.args[0]
    for keyword in node.keywords:
        if keyword.arg == 'level':
            return keyword.value
    return None


def _is_fatal_level(level: ast.expr | None) -> bool:
    """Уровень `.log(...)` означает FATAL: имя/атрибут FATAL|CRITICAL или число >= 50."""
    if level is None:
        return False
    if isinstance(level, ast.Constant) and isinstance(level.value, int) and not isinstance(level.value, bool):
        return level.value >= logging.FATAL
    if isinstance(level, ast.Name):
        return level.id in _FATAL_LEVEL_NAMES
    if isinstance(level, ast.Attribute):
        return level.attr in _FATAL_LEVEL_NAMES
    return False


def _fatal_calls(tree: ast.AST, source_lines: list[str]) -> Iterator[int]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        is_fatal = node.func.attr == 'fatal' or (node.func.attr == 'log' and _is_fatal_level(_log_level_arg(node)))
        if not is_fatal:
            continue
        if not _line_has_noqa(source_lines, node.lineno):
            yield node.lineno


def _suppress_calls(tree: ast.AST, source_lines: list[str], context: _ModuleContext) -> Iterator[int]:
    for node in ast.walk(tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        for item in node.items:
            expr = item.context_expr
            if (
                isinstance(expr, ast.Call)
                and _is_suppress_call(expr, context)
                and not _line_has_noqa(source_lines, expr.lineno)
            ):
                yield expr.lineno


def _scan_tree(
    tree: ast.AST,
    path: Path,
    source_lines: list[str],
    module_cache: dict[Path, dict[str, ast.AST]],
) -> list[Finding]:
    findings: list[Finding] = []
    rel = path.resolve().relative_to(REPO_ROOT).as_posix()
    if rel not in FATAL_ALLOWED:
        for line in _fatal_calls(tree, source_lines):
            findings.append(
                Finding(
                    rule='L1',
                    path=path,
                    line=line,
                    detail='FATAL вне разрешённого файла: нужен ERROR/WARNING по влиянию на сценарий',
                    error=True,
                )
            )
    context = _module_context(tree, module_cache)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        rule = _classify_handler(node, source_lines, context)
        if rule == 'L3':
            findings.append(
                Finding(
                    rule='L3',
                    path=path,
                    line=node.lineno,
                    detail=('обработчик ловит только контрольный поток без лога: убедись, что отказ не теряется'),
                    error=False,
                )
            )
        elif rule == 'L2':
            findings.append(
                Finding(
                    rule='L2',
                    path=path,
                    line=node.lineno,
                    detail='except без лога и без noqa: причина ошибки теряется',
                    error=False,
                )
            )
    for line in _suppress_calls(tree, source_lines, context):
        findings.append(
            Finding(
                rule='L3',
                path=path,
                line=line,
                detail='contextlib.suppress без noqa: обоснуй причину или залогируй отказ',
                error=False,
            )
        )
    return findings


def scan(roots: list[Path]) -> list[Finding]:
    """Собрать находки по указанным путям."""
    findings: list[Finding] = []
    module_cache: dict[Path, dict[str, ast.AST]] = {}
    for path in _iter_files(roots):
        try:
            text = path.read_text(encoding='utf-8')
        except OSError, UnicodeDecodeError:
            print(f'warn  {path}: не прочитан, правила не применены', file=sys.stderr)
            continue
        source_lines = text.splitlines()
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            continue
        findings.extend(_scan_tree(tree, path, source_lines, module_cache))
    return findings


def main(argv: list[str] | None = None) -> int:
    """Напечатать находки; L1 валит гейт, L2/L3 — предупреждения."""
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            reconfigure(encoding='utf-8', errors='replace')
    roots = [Path(item) for item in args] or [SRC_ROOT]
    missing = [str(root) for root in roots if not root.exists()]
    if missing:
        print(f'error путь не найден: {", ".join(missing)}', file=sys.stderr)
        return 2
    findings = scan(roots)
    for item in sorted(findings, key=lambda f: (str(f.path), f.line, f.rule)):
        level = 'ERROR' if item.error else 'warn '
        print(f'{level} {item.path.resolve().relative_to(REPO_ROOT)}:{item.line} [{item.rule}] {item.detail}')
    errors = sum(1 for item in findings if item.error)
    warnings = len(findings) - errors
    l2 = sum(1 for item in findings if item.rule == 'L2')
    l3 = sum(1 for item in findings if item.rule == 'L3')
    print(
        f'\nнаходок: {len(findings)}, ошибок: {errors}, предупреждений: {warnings} (L2: {l2}, L3: {l3})',
        file=sys.stderr,
    )
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
