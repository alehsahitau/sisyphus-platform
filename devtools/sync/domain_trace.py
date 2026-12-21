"""Скан удалённой предметной лексики и мёртвых UI-токенов платформы.

Проверяет tracked-дерево или добавленные строки diff по лексикону и
исключённым путям из `sync_rules.toml`; провенанс ADR-0001 и CHANGELOG
разрешён конфигом. Также ловит ключи `[components]` из `config/ui.toml`,
на которые нет ссылок в `src/ui_reflex`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

from devtools.sync.errors import SyncConfigError
from devtools.sync.gitutil import git_output
from devtools.sync.models import Finding
from devtools.sync.rules import SyncRules, load_rules

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'dead_ui_findings',
    'main',
    'scan',
    'scan_diff',
    'scan_tree',
]

_DIFF_HUNK = re.compile(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@')
_WORD_CACHE: dict[str, re.Pattern[str]] = {}


def _lexicon_pattern(lexicon: Sequence[str]) -> re.Pattern[str]:
    return re.compile('|'.join(re.escape(token) for token in lexicon), re.IGNORECASE)


def _is_allowed(path: str, rules: SyncRules) -> bool:
    return rules.is_allowed_provenance(path)


def _scan_text(
    path: str,
    lines: Sequence[str],
    rules: SyncRules,
    pattern: re.Pattern[str],
    *,
    line_offset: int = 0,
) -> list[Finding]:
    findings: list[Finding] = []
    if _is_allowed(path, rules):
        return findings
    for number, line in enumerate(lines, 1):
        matches = sorted({match.group(0).lower() for match in pattern.finditer(line)})
        if matches:
            joined = ', '.join(matches)
            findings.append(
                Finding(
                    rule='forbidden-lexicon',
                    path=path,
                    line=number + line_offset,
                    message=f'найдена лексика: {joined}',
                )
            )
    return findings


def _diff_added_lines(diff_text: str) -> list[tuple[str, int, str]]:  # noqa: C901 - парсер unified diff
    current: str | None = None
    new_line = 0
    result: list[tuple[str, int, str]] = []
    for raw in diff_text.splitlines():
        if raw.startswith('diff --git '):
            current = None
            continue
        if raw.startswith('+++ '):
            target = raw[4:].strip()
            if target == '/dev/null':
                current = None
            elif target.startswith('b/'):
                current = target[2:]
            else:
                current = target
            continue
        if raw.startswith('@@ '):
            match = _DIFF_HUNK.match(raw)
            if match:
                new_line = int(match.group(1))
            continue
        if current is None:
            continue
        if raw.startswith('+') and not raw.startswith('+++'):
            result.append((current, new_line, raw[1:]))
            new_line += 1
        elif raw.startswith(('-', '\\')):
            continue
        else:
            new_line += 1
    return result


def scan_diff(repo: Path, base: str, rules: SyncRules, *, rev: str = 'HEAD') -> list[Finding]:
    """Проверить добавленные строки и добавленные исключённые пути в diff."""
    findings: list[Finding] = []
    pattern = _lexicon_pattern(rules.forbidden_lexicon)
    diff_text = git_output(repo, ['-c', 'core.quotePath=false', 'diff', '--unified=0', '--no-color', base, rev])
    for path, line, text in _diff_added_lines(diff_text):
        findings.extend(_scan_text(path, [text], rules, pattern, line_offset=line - 1))
    status_raw = git_output(repo, ['-c', 'core.quotePath=false', 'diff', '--name-status', '-z', base, rev])
    tokens = [item for item in status_raw.split('\0') if item]
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if status.startswith(('R', 'C')):
            index += 1
        if index >= len(tokens):
            break
        path = tokens[index]
        index += 1
        if status.startswith('D') or _is_allowed(path, rules):
            continue
        excluded = rules.excluded_for(path)
        if excluded is not None:
            findings.append(
                Finding(
                    rule='excluded-path',
                    path=path,
                    message=f'путь удалённого домена в diff ({excluded.pattern}: {excluded.reason})',
                )
            )
    findings.extend(dead_ui_findings(repo))
    return _dedup(findings)


def scan_tree(repo: Path, rules: SyncRules) -> list[Finding]:
    """Проверить все tracked-файлы дерева на лексику и исключённые пути."""
    pattern = _lexicon_pattern(rules.forbidden_lexicon)
    raw = git_output(repo, ['ls-files', '-z'])
    files = sorted(item for item in raw.split('\0') if item)
    findings: list[Finding] = []
    for path in files:
        if _is_allowed(path, rules):
            continue
        excluded = rules.excluded_for(path)
        if excluded is not None:
            findings.append(
                Finding(
                    rule='excluded-path',
                    path=path,
                    message=f'путь удалённого домена в дереве ({excluded.pattern}: {excluded.reason})',
                )
            )
        file_path = repo / path
        if not file_path.is_file():
            continue
        try:
            data = file_path.read_bytes()
        except OSError:
            continue
        if b'\x00' in data or path.endswith(('.png', '.jpg', '.jpeg', '.gif', '.pdf', '.ico')):
            continue
        try:
            text = data.decode('utf-8')
        except UnicodeDecodeError:
            continue
        if not pattern.search(text):
            continue
        findings.extend(_scan_text(path, text.splitlines(), rules, pattern))
    findings.extend(dead_ui_findings(repo))
    return _dedup(findings)


def dead_ui_findings(repo: Path) -> list[Finding]:
    """Найти ключи `[components]` config/ui.toml без потребителей в UI."""
    config_path = repo / 'config' / 'ui.toml'
    if not config_path.is_file():
        raise SyncConfigError(f'Не найден {config_path}')
    try:
        data = tomllib.loads(config_path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise SyncConfigError(f'Не удалось прочитать {config_path}: {type(exc).__name__}') from exc
    components = data.get('components')
    if not isinstance(components, dict):
        return []
    ui_root = repo / 'src' / 'ui_reflex'
    ui_texts: list[str] = []
    if ui_root.is_dir():
        for py_file in sorted(ui_root.rglob('*.py')):
            if '__pycache__' in py_file.parts:
                continue
            ui_texts.append(py_file.read_text(encoding='utf-8', errors='replace'))
    ui_source = '\n'.join(ui_texts)
    config_lines = config_path.read_text(encoding='utf-8').splitlines()
    findings: list[Finding] = []
    for key in sorted(components):
        if not isinstance(key, str) or not key:
            continue
        word = _WORD_CACHE.setdefault(key, re.compile(rf'\b{re.escape(key)}\b'))
        if word.search(ui_source):
            continue
        line = next(
            (number for number, raw in enumerate(config_lines, 1) if re.match(rf'^{re.escape(key)}\s*=', raw)), None
        )
        findings.append(
            Finding(
                rule='dead-ui-config',
                path='config/ui.toml',
                line=line,
                message=f'[components].{key}: нет потребителя в src/ui_reflex',
            )
        )
    return findings


def _dedup(findings: Sequence[Finding]) -> list[Finding]:
    seen: set[tuple[str, str, int | None, str]] = set()
    result: list[Finding] = []
    for item in findings:
        key = (item.rule, item.path, item.line, item.message)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def scan(repo: Path, rules: SyncRules, *, base: str | None = None, rev: str = 'HEAD') -> list[Finding]:
    """Полный скан дерева или diff от базы."""
    if base:
        return scan_diff(repo, base, rules, rev=rev)
    return scan_tree(repo, rules)


def _resolve_rules(repo_root: Path, raw: str | None) -> SyncRules:
    if raw is None:
        return load_rules(repo_root)
    path = Path(raw)
    return load_rules(repo_root, path if path.is_absolute() else (repo_root / path))


def main(argv: Sequence[str] | None = None, *, repo_root: Path | None = None) -> int:
    """CLI сканера: `scripts/quality/domain_trace.py --check`."""
    root = (repo_root or Path(__file__).resolve().parents[2]).resolve()
    parser = argparse.ArgumentParser(description='Скан предметной лексики и мёртвых UI-токенов')
    parser.add_argument('--check', action='store_true', help='вернуть 1 при находках-ошибках')
    parser.add_argument('--base', help='проверить только добавленные строки diff от ref')
    parser.add_argument('--rev', default='HEAD', help='конечный ref для diff (по умолчанию HEAD)')
    parser.add_argument('--rules', help='путь к sync_rules.toml')
    parser.add_argument('--json', action='store_true', help='вывод в JSON')
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        rules = _resolve_rules(root, args.rules)
        findings = scan(root, rules, base=args.base, rev=args.rev)
    except SyncConfigError as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        return 2
    errors = [item for item in findings if item.is_error]
    warnings = [item for item in findings if not item.is_error]
    if args.json:
        print(json.dumps([item.as_dict() for item in findings], ensure_ascii=False, indent=2))
    else:
        for item in findings:
            print(item.render())
        print(f'находок: {len(findings)} (ошибок: {len(errors)}, предупреждений: {len(warnings)})')
    if args.check and errors:
        return 1
    return 0
