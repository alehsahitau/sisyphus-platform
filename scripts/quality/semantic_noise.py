"""Эвристики поиска семантического шума в комментариях и docstrings.

Проверяет правила из раздела «Семантика комментариев, docstrings и логов»:

* N1 — ссылка-заглушка вместо локального правила, номера требований и разделов;
* N1b — блок `#` длиннее трёх строк со ссылкой на документ: пересказ документа;
* N2 — блоки из трёх и более подряд идущих строк `#`;
* N4 — сообщения логов с пересказом механики или хвостом-именем метода;
* N9 — маркеры `TODO`/`FIXME`/`XXX`/`HACK` в комментариях и docstrings.

Область N2 и N1b — `.py`, `.toml`, `.sh`. В `.py` три строки подряд дают
предупреждение, четыре и больше — ошибку; в `.toml`/`.sh` три строки штатны и
только четыре становятся ошибкой. Из блока исключены shebang, закомментированные
примеры конфигурации (`# [section]`, `# key = value`) и блок-легенда: первая
строка `#: legend <id>` объявляет словарь значений рядом с данными. N1, N4 и N9
применяются только к Python: в конфигурации те же символы часто являются данными.

Разбор Python опирается на AST (настоящие module/class/function docstrings) и
`tokenize` (комментарии), поэтому SQL, промпты и тестовые данные внутри строковых
литералов не считаются объяснениями. Для TOML строки внутри многострочных
значений (`\"\"\"`/`'''`) комментариями не считаются. Ссылка на канонический
документ допустима, если рядом сформулирован сам контракт; ошибка — только
ссылка-заглушка без содержания или ссылка на номер требования.

Запуск:
    uv run python scripts/quality/semantic_noise.py            # корень репозитория
    uv run python scripts/quality/semantic_noise.py src tests  # только указанные пути

Код возврата 1, если есть находки уровня error (N1, N1b, N2 >= 4 строк, N9);
предупреждения (N2 из 3 строк в Python, N4) печатаются, но не валят проверку.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
if not (REPO_ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {REPO_ROOT}')
EXCLUDED_DIRS = frozenset(
    {'.git', '.venv', '.web', 'node_modules', '__pycache__', '.ruff_cache', 'worktrees', 'logs', '.bench'}
)
#: `devtools/agent` — отдельный проект со своим gate; `devtools/audit` проверяется.
EXCLUDED_PREFIXES = ('devtools/agent/',)
RUN_WARN_LINES = 3
RUN_ERROR_LINES = 4
#: Форматы, где комментарий начинается с `#` и проверяется на блоки N2/N1b.
SCANNED_SUFFIXES = frozenset({'.py', '.toml', '.sh'})
LOG_MESSAGE_SOFT_LIMIT = 110
LOG_LEVELS = frozenset({'debug', 'info', 'warning', 'error', 'exception', 'critical', 'fatal'})
LOG_OWNERS = frozenset({'_log', 'log', 'logger'})

#: Ссылки на номера требований, разделов и плана — запрещены всегда.
NUMBER_REF = re.compile(
    r'(§|раздел\s+\d|п\.\s?\d|аудит\w*\s+harness'
    r'|\((?:H|Q|D|S|P|R|T|M|A)\d+(?:\.\d+)?[^)]*\)|P\d+-\d+)'
)
#: Ссылка на файл документа или модуль: сама по себе допустима.
DOC_PATH_REF = re.compile(r'(?:docs/[\w./-]+|[\w./-]+\.(?:md|py)\b)')
#: Слова-указатели: без содержательного текста рядом это «см. там».
POINTER_WORDS = re.compile(
    r'^\s*(?:[-*]\s*)?(?:см\.|смотри\b|подробнее\b|подробности\b|see\b|details\b)', re.IGNORECASE
)
POINTER_MAX_WORDS = 4
#: `AGENTS.md` — ссылка только рядом со словами про правила и без кавычек:
#: имя в кавычках/бэктиках — литерал данных (ключ Store, файл памяти), а не ссылка.
RULE_AGENTS_MD = re.compile(
    r'(?:правил|инвариант|контракт|согласн)[^\n]{0,40}(?<![\'"`])AGENTS\.md'
    r'|(?<![\'"`])AGENTS\.md[^\n]{0,40}(?:правил|инвариант|контракт)',
    re.IGNORECASE,
)
COMMENT = re.compile(r'^(\s*)#\s?(.*)$')
#: Первая строка блока — объявление словаря значений: исключение из лимита N2.
LEGEND_MARKER = re.compile(r'^#\s*:\s*legend\s+[A-Za-z][\w.-]*\s*$')
#: Закомментированный пример конфигурации: шаблон секции или присваивание с
#: литеральным значением. Проза с `VAR=...` в начале строки сюда не попадает.
CONFIG_EXAMPLE = re.compile(r'^(?:\[{1,2}[\w."\':-]|[\w."\'][\w."\'\[\]-]*\s*=\s*(?:["\'\[{0-9]|(?:true|false)\b))')
TODO = re.compile(r'\b(TODO|FIXME|XXX|HACK)\b')
METHOD_TAIL = re.compile(r'\((?:a?invoke|a?stream|native)\)')
BUSINESS_WORDS = re.compile(r'(пользовател|подтвержд|бизнес|правил|требован|контракт)', re.IGNORECASE)
SELF = Path(__file__).resolve()
#: Исключение собственного модуля действует и для явного пути-аргумента
#: (pre-commit передаёт staged-файлы поимённо): docstring правил содержит
#: слова-маркеры N9, и скрипт не должен сканировать свою документацию.


@dataclass(frozen=True)
class Finding:
    """Одна находка: файл, строка, правило и текст."""

    path: Path
    line: int
    rule: str
    detail: str
    error: bool


def _iter_files(roots: list[Path]) -> list[Path]:
    """Отдать файлы проверяемых форматов; чужой проект и сам скрипт исключены."""
    files: list[Path] = []
    for root in roots:
        if root.is_file():
            if root.suffix in SCANNED_SUFFIXES and root.resolve() != SELF:
                files.append(root)
            continue
        # Один обход дерева вместо обхода на каждый суффикс: `.venv` и `.git`
        # фильтруются по пути, но всё равно попадают в обход.
        for path in sorted(root.rglob('*')):
            if path.suffix not in SCANNED_SUFFIXES or not path.is_file():
                continue
            if EXCLUDED_DIRS.intersection(path.parts) or path.resolve() == SELF:
                continue
            if _is_excluded_project(path):
                continue
            files.append(path)
    return files


def _is_excluded_project(path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return False
    return relative.startswith(EXCLUDED_PREFIXES)


def _docstring_spans(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Отдать настоящие docstrings (module/class/function) с номером первой строки."""
    doc_owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, doc_owners):
            continue
        body = getattr(node, 'body', [])
        if not body:
            continue
        first = body[0]
        if not isinstance(first, ast.Expr) or not isinstance(first.value, ast.Constant):
            continue
        text = first.value.value
        if isinstance(text, str) and first.value.lineno:
            yield first.value.lineno, text


def _comment_lines(text: str) -> list[tuple[int, str]]:
    """Отдать комментарии по данным `tokenize` (без строк и docstrings)."""
    comments: list[tuple[int, str]] = []
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for token in tokens:
            if token.type == tokenize.COMMENT:
                body = token.string.lstrip('#').strip()
                comments.append((token.start[0], body))
    except (tokenize.TokenError, IndentationError):
        return []
    return comments


def _toml_comment_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Отдать полнострочные `#`-комментарии TOML, пропустив многострочные значения.

    Значение `\"\"\"…\"\"\"` или `'''…'''` — данные поставки (подписи i18n): строка
    внутри него может начинаться с `#` и не является комментарием.
    """
    comments: list[tuple[int, str]] = []
    in_multiline = False
    for number, line in enumerate(lines, 1):
        match = COMMENT.match(line)
        if match is not None and not in_multiline:
            comments.append((number, match.group(2).strip()))
        for delimiter in ('"""', "'''"):
            if line.count(delimiter) % 2:
                in_multiline = not in_multiline
    return comments


def _shell_comment_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Отдать полнострочные `#`-комментарии shell; shebang разбирает сканер блоков."""
    comments: list[tuple[int, str]] = []
    for number, line in enumerate(lines, 1):
        match = COMMENT.match(line)
        if match is not None:
            comments.append((number, match.group(2).strip()))
    return comments


def _parse(text: str) -> ast.AST | None:
    try:
        return ast.parse(text)
    except SyntaxError:
        return None


def _is_pointer_only(line: str) -> bool:
    """Ссылка без локального содержания: «см. docs/...», «подробнее — файл»."""
    without_ref = DOC_PATH_REF.sub(' ', line)
    leftover = re.sub(r'[`\[\]()<>:;,.«»—–-]', ' ', without_ref).split()
    if not leftover:
        return True
    return bool(POINTER_WORDS.match(line)) and len(leftover) <= POINTER_MAX_WORDS


def _n1_finding(path: Path, number: int, body: str) -> Finding | None:
    if NUMBER_REF.search(body) or RULE_AGENTS_MD.search(body):
        return Finding(path, number, 'N1', body.strip(), True)
    if DOC_PATH_REF.search(body) and _is_pointer_only(body):
        return Finding(path, number, 'N1', body.strip(), True)
    return None


def _scan_doc_refs(path: Path, tree: ast.AST | None, comments: list[tuple[int, str]]) -> list[Finding]:
    out: list[Finding] = []
    if tree is not None:
        for start, text in _docstring_spans(tree):
            for offset, body in enumerate(text.splitlines()):
                finding = _n1_finding(path, start + offset, body)
                if finding is not None:
                    out.append(finding)
    for number, body in comments:
        finding = _n1_finding(path, number, body)
        if finding is not None:
            out.append(finding)
    return out


def _scan_comment_runs(
    path: Path, lines: list[str], comments: list[tuple[int, str]], *, warn_short: bool
) -> list[Finding]:
    """Найти блоки подряд идущих `#`-строк и длинные пересказы документа."""
    out: list[Finding] = []
    run_start = 0
    run_length = 0
    previous = 0
    for number, _body in comments:
        if not 0 < number <= len(lines):
            continue
        match = COMMENT.match(lines[number - 1])
        if match is None:
            # Строчный комментарий после кода — примечание к строке, а не блок.
            continue
        body = match.group(2).strip()
        if CONFIG_EXAMPLE.match(body):
            # Закомментированный шаблон конфигурации прерывает блок: это пример.
            out.extend(_run_findings(path, lines, run_start, run_length, warn_short))
            run_start = 0
            run_length = 0
            previous = 0
            continue
        if not body or body.startswith('!'):
            # Пустая `#` внутри блока не разрывает серию: иначе четыре
            # содержательные строки через `#` проходят как две пары.
            previous = number
            continue
        if run_length and number == previous + 1:
            run_length += 1
            previous = number
            continue
        out.extend(_run_findings(path, lines, run_start, run_length, warn_short))
        run_start = number
        run_length = 1
        previous = number
    out.extend(_run_findings(path, lines, run_start, run_length, warn_short))
    return out


def _run_findings(path: Path, lines: list[str], start: int, length: int, warn_short: bool) -> list[Finding]:
    """Оценить блок: N2 по длине и N1b, если длинный блок ссылается на документ."""
    if length < RUN_WARN_LINES or (length < RUN_ERROR_LINES and not warn_short):
        return []
    block = lines[start - 1 : start - 1 + length]
    if block and LEGEND_MARKER.match(block[0].strip()):
        return []
    findings = [_run_finding(path, lines, start, length)]
    reference = next((DOC_PATH_REF.search(line) for line in block if DOC_PATH_REF.search(line)), None)
    if length >= RUN_ERROR_LINES and reference is not None:
        findings.append(
            Finding(
                path,
                start,
                'N1b',
                f'блок из {length} строк пересказывает документ `{reference.group(0)}`',
                True,
            )
        )
    return findings


def _run_finding(path: Path, lines: list[str], start: int, length: int) -> Finding:
    first_line = lines[start - 1].strip() if 0 < start <= len(lines) else ''
    return Finding(
        path,
        start,
        'N2',
        f'{length} подряд идущих строк `#`: {first_line[:90]}',
        length >= RUN_ERROR_LINES,
    )


def _log_message(node: ast.Call) -> str | None:
    """Вернуть строковый литерал первого аргумента, если это вызов лога."""
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in LOG_LEVELS:
        return None
    owner = func.value
    if not isinstance(owner, ast.Name) or owner.id not in LOG_OWNERS:
        return None
    if not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def _scan_logs(path: Path, tree: ast.AST | None) -> list[Finding]:
    if tree is None:
        return []
    out: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        message = _log_message(node)
        if message is None:
            continue
        noisy_tail = bool(METHOD_TAIL.search(message))
        noisy_logic = len(message) > LOG_MESSAGE_SOFT_LIMIT and bool(BUSINESS_WORDS.search(message))
        if noisy_tail or noisy_logic:
            out.append(Finding(path, node.lineno, 'N4', message[:120], False))
    return out


def _scan_todos(path: Path, tree: ast.AST | None, comments: list[tuple[int, str]]) -> list[Finding]:
    out: list[Finding] = []
    for number, body in comments:
        if TODO.search(body):
            out.append(Finding(path, number, 'N9', body[:120], True))
    if tree is not None:
        for start, text in _docstring_spans(tree):
            for offset, body in enumerate(text.splitlines()):
                if TODO.search(body):
                    out.append(Finding(path, start + offset, 'N9', body.strip()[:120], True))
    return out


def scan(roots: list[Path]) -> list[Finding]:
    """Собрать находки по файлам указанных путей.

    N1, N4 и N9 проверяются только в Python; блоки N2/N1b — во всех
    проверяемых форматах, потому что правило про длину блока не зависит от языка.
    """
    findings: list[Finding] = []
    for path in _iter_files(roots):
        try:
            text = path.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError) as exc:
            print(f'warn  {path}: не прочитан ({type(exc).__name__}), правила не применены', file=sys.stderr)
            continue
        lines = text.splitlines()
        is_python = path.suffix == '.py'
        tree = _parse(text) if is_python else None
        if is_python:
            comments = _comment_lines(text)
        elif path.suffix == '.toml':
            comments = _toml_comment_lines(lines)
        else:
            comments = _shell_comment_lines(lines)
        findings.extend(_scan_comment_runs(path, lines, comments, warn_short=is_python))
        if not is_python:
            continue
        findings.extend(_scan_doc_refs(path, tree, comments))
        findings.extend(_scan_logs(path, tree))
        findings.extend(_scan_todos(path, tree, comments))
    return findings


def main(argv: list[str] | None = None) -> int:
    """Напечатать находки и вернуть код 1 при наличии ошибок."""
    args = list(sys.argv[1:] if argv is None else argv)
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    roots = [Path(item) for item in args] or [REPO_ROOT]
    missing = [str(root) for root in roots if not root.exists()]
    if missing:
        print(f'error путь не найден: {", ".join(missing)}', file=sys.stderr)
        return 2
    findings = scan(roots)
    for item in sorted(findings, key=lambda f: (str(f.path), f.line, f.rule)):
        level = 'ERROR' if item.error else 'warn '
        print(f'{level} {item.path}:{item.line} [{item.rule}] {item.detail}')
    errors = sum(1 for item in findings if item.error)
    print(f'\nнаходок: {len(findings)}, ошибок: {errors}', file=sys.stderr)
    return 1 if errors else 0


if __name__ == '__main__':
    raise SystemExit(main())
