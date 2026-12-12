"""Проверки политики логирования, которые не ловятся линтером общего назначения.

Правила:

* L1 (error) — `FATAL` вне разрешённых файлов. Уровень предназначен для
  сценариев, которые нельзя продолжить; расширение списка — осознанное решение.
* L2 (warning) — `except`, который молча проглатывает ошибку: в теле нет вызова
  логгера и нет `raise`, а сам `except` не помечен `noqa`. Такие места теряют
  причину инцидента; допустимы только с явным обоснованием.

Запуск:
    uv run python scripts/quality/observability_lint.py            # весь src/
    uv run python scripts/quality/observability_lint.py src/app    # только путь

Код возврата 1 при наличии L1; L2 — предупреждения и не валят гейт.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
if not (REPO_ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {REPO_ROOT}')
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
        # Тест проверяет сам уровень FATAL: вызов здесь — предмет проверки,
        # а не операционное событие.
        'tests/unit/infrastructure/test_logging.py',
    }
)
LOG_METHODS = frozenset({'debug', 'info', 'warning', 'error', 'exception', 'critical', 'fatal'})
LOG_OWNERS = frozenset({'_log', 'log', 'logger', 'self._log', 'self.logger'})
#: Вызовы, которые сообщают об ошибке пользователю/модели, но не эксплуатации.
SILENT_CALLS = frozenset({'_fail', '_error', '_memory_error', '_mcp_error', '_decision_error', 'notice'})


@dataclass(frozen=True, slots=True)
class Finding:
    """Одна находка правила."""

    rule: str
    path: Path
    line: int
    detail: str
    error: bool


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
    if node.func.attr not in LOG_METHODS:
        return False
    return _owner_name(node.func.value) in LOG_OWNERS


def _is_logger_call(node: ast.AST) -> bool:
    """`logging.getLogger(...)` тоже считается явной работой с логгером."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    return node.func.attr in {'getLogger', 'get_logger'}


def _line_has_noqa(source_lines: list[str], line: int) -> bool:
    text = source_lines[line - 1] if 0 <= line - 1 < len(source_lines) else ''
    return 'noqa' in text


def _silent_handler(handler: ast.ExceptHandler, source_lines: list[str]) -> bool:
    """Проглатывает ли обработчик ошибку без следа для эксплуатации."""
    if _line_has_noqa(source_lines, handler.lineno):
        return False
    calls = [node for node in ast.walk(handler) if isinstance(node, ast.Call)]
    if any(_is_log_call(node) or _is_logger_call(node) for node in calls):
        return False
    if any(isinstance(node, ast.Raise) for node in ast.walk(handler)):
        return False
    return all(_owner_name(node.func).split('.')[-1] in SILENT_CALLS for node in calls)


def _fatal_calls(tree: ast.AST, source_lines: list[str]) -> Iterator[int]:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != 'fatal':
            continue
        if not _line_has_noqa(source_lines, node.lineno):
            yield node.lineno


def scan(roots: list[Path]) -> list[Finding]:
    """Собрать находки по указанным путям."""
    findings: list[Finding] = []
    for path in _iter_files(roots):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError):
            print(f'warn  {path}: не прочитан, правила не применены', file=sys.stderr)
            continue
        source_lines = text.splitlines()
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            continue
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
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _silent_handler(node, source_lines):
                findings.append(
                    Finding(
                        rule='L2',
                        path=path,
                        line=node.lineno,
                        detail='except без лога и без noqa: причина ошибки теряется',
                        error=False,
                    )
                )
    return findings


def main(argv: list[str] | None = None) -> int:
    """Напечатать находки; L1 валит гейт, L2 — предупреждения."""
    args = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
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
    print(f'\nнаходок: {len(findings)}, ошибок: {errors}, предупреждений: {warnings}', file=sys.stderr)
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
