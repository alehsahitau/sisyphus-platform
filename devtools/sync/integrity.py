"""Предпуш-проверки diff синка: секреты в новых строках и CRLF.

GitHub push protection отклоняет push с токенами в добавленных строках уже
после создания коммитов зеркала. Здесь те же типовые токены ловятся локально до
записи зеркала и до push; значение секрета в отчёт не попадает.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from devtools.sync.gitutil import git_output

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ['SecretMatch', 'find_added_crlf', 'find_crlf_lines', 'scan_diff', 'scan_lines', 'scan_text']

#: Высокоточные шаблоны токенов: без общих `password=...`, чтобы не ловить
#: тестовые фикстуры и документацию. Шаблоны не содержат готовых секретов.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('slack-token', re.compile(r'xox[baprs]-[0-9A-Za-z-]{10,}')),
    ('github-token', re.compile(r'gh[pousr]_[A-Za-z0-9]{20,}')),
    ('github-fine-grained-token', re.compile(r'github_pat_[A-Za-z0-9_]{20,}')),
    ('openai-token', re.compile(r'(?<![A-Za-z0-9])sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}')),
    ('aws-access-key', re.compile(r'AKIA[0-9A-Z]{16}')),
    ('gitlab-token', re.compile(r'glpat-[A-Za-z0-9_-]{16,}')),
    ('google-api-key', re.compile(r'AIza[0-9A-Za-z_-]{35}')),
    ('private-key', re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----')),
)

_HUNK = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@')

#: Очевидно тестовые токены (`AKIA...EXAMPLE`, `sk-proj-abc...xyz`): их не
#: блокирует и GitHub push protection, но Slack-токены проверяем всегда — на
#: них push protection срабатывал даже на фикстуре из цифр и букв.
_PLACEHOLDER_MARKERS = (
    'example',
    'placeholder',
    'dummy',
    'fake',
    'abcdefghijklmnopqrstuvwxyz',
    '1234567890abcdef',
    'super-secret',
    'boundary-secret',
)


def _matches_line(line: str, kind: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(line):
        if kind == 'slack-token':
            return True
        lowered = match.group(0).lower()
        if not any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
            return True
    return False


@dataclass(frozen=True, slots=True)
class SecretMatch:
    """Найденный токен: только вид и позиция, без самого значения."""

    path: str
    line: int
    kind: str


def scan_text(path: str, text: str, *, start_line: int = 1) -> tuple[SecretMatch, ...]:
    """Найти типовые токены в тексте, не возвращая их значения."""
    matches: list[SecretMatch] = []
    for offset, line in enumerate(text.split('\n')):
        for kind, pattern in _SECRET_PATTERNS:
            if _matches_line(line, kind, pattern):
                matches.append(SecretMatch(path=path, line=start_line + offset, kind=kind))
    return tuple(matches)


def scan_lines(path: str, lines: tuple[tuple[int, str], ...]) -> tuple[SecretMatch, ...]:
    """Найти токены в строках diff с их номерами в новой версии файла."""
    matches: list[SecretMatch] = []
    for number, text in lines:
        for kind, pattern in _SECRET_PATTERNS:
            if _matches_line(text, kind, pattern):
                matches.append(SecretMatch(path=path, line=number, kind=kind))
    return tuple(matches)


def _added_lines(diff_text: str) -> list[tuple[str, tuple[tuple[int, str], ...]]]:
    """Разобрать unified diff на добавленные строки по файлам (с номерами)."""
    files: list[tuple[str, tuple[tuple[int, str], ...]]] = []
    current_path: str | None = None
    collected: list[tuple[int, str]] = []
    new_line = 0
    for raw in diff_text.split('\n'):
        line = raw.rstrip('\r') if raw.endswith('\r') and raw.startswith(('+++', '---', '@@', 'diff ')) else raw
        if line.startswith('+++ '):
            if current_path is not None:
                files.append((current_path, tuple(collected)))
            current_path = None
            collected = []
            target = line[4:].strip()
            if target == '/dev/null':
                continue
            current_path = target.removeprefix('b/')
            continue
        if line.startswith('@@ '):
            match = _HUNK.match(line)
            new_line = int(match.group(1)) if match else 0
            continue
        if current_path is None or new_line == 0:
            continue
        if line.startswith('+') and not line.startswith('+++'):
            collected.append((new_line, line[1:]))
            new_line += 1
        elif not line.startswith('-') and not line.startswith('\\'):
            new_line += 1
    if current_path is not None:
        files.append((current_path, tuple(collected)))
    return files


def _diff_text(repo: Path, left: str, right: str) -> str:
    return git_output(
        repo,
        ['diff', '--no-color', '--no-ext-diff', '--unified=0', left, right, '--'],
        timeout=300.0,
    )


def scan_diff(repo: Path, left: str, right: str) -> tuple[SecretMatch, ...]:
    """Найти типовые секреты только в добавленных строках `left..right`."""
    diff_text = _diff_text(repo, left, right)
    matches: list[SecretMatch] = []
    for path, lines in _added_lines(diff_text):
        matches.extend(scan_lines(path, lines))
    return tuple(matches)


def find_added_crlf(repo: Path, left: str, right: str) -> tuple[tuple[str, int], ...]:
    """Найти добавленные строки с CRLF между двумя refs."""
    return tuple(find_crlf_lines(_diff_text(repo, left, right)))


def find_crlf_lines(diff_text: str) -> list[tuple[str, int]]:
    """Найти добавленные строки с CRLF по тексту unified diff."""
    result: list[tuple[str, int]] = []
    path: str | None = None
    new_line = 0
    for raw in diff_text.split('\n'):
        if raw.startswith('+++ '):
            target = raw[4:].strip()
            path = None if target == '/dev/null' else target.removeprefix('b/')
            continue
        if raw.startswith('@@ '):
            match = _HUNK.match(raw)
            new_line = int(match.group(1)) if match else 0
            continue
        if path is None or new_line == 0:
            continue
        if raw.startswith('+') and not raw.startswith('+++'):
            if raw.endswith('\r'):
                result.append((path, new_line))
            new_line += 1
        elif not raw.startswith('-') and not raw.startswith('\\'):
            new_line += 1
    return result
