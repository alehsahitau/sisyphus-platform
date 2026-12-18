#!/usr/bin/env python3
"""Read-only проверка пакета Agent Skills и inventory инструкций.

Помощник не исполняет проверяемые scripts, не определяет semantic
duplication, не измеряет tokens и не решает, какие инструкции фактически
загрузил агент. Static pass не является behavioral proof.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

try:
    import yaml
except ImportError:
    raise SystemExit('Requires PyYAML. Install it in an approved environment.') from None

MAX_BYTES = 262_144
CORE_FIELDS = {
    'name',
    'description',
    'license',
    'compatibility',
    'metadata',
    'allowed-tools',
}
INSTRUCTION_NAMES = {
    'AGENTS.md',
    'AGENTS.override.md',
    'CLAUDE.md',
    'GEMINI.md',
    'copilot-instructions.md',
}
NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
LINK = re.compile(r'\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)')
CODE_FENCE = re.compile(r'```.*?```', re.DOTALL)
INLINE_CODE = re.compile(r'`[^`]*`')


class UniqueLoader(yaml.SafeLoader):
    """SafeLoader, который отвергает повторяющиеся YAML-ключи."""


def unique_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise ValueError('Unhashable YAML mapping key') from exc
        if duplicate:
            raise ValueError(f'Duplicate YAML key: {key!r}')
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def markdown_links(body):
    """Ссылки вне code fences и inline code: примеры не считаются ресурсами."""
    without_fences = CODE_FENCE.sub('', body)
    without_inline = INLINE_CODE.sub('', without_fences)
    return LINK.findall(without_inline)


def read_text(path):
    if path.is_symlink():
        raise ValueError(f'Symlink rejected by local policy: {path}')
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError(f'File exceeds {MAX_BYTES} bytes: {path}')
    return raw, raw.decode('utf-8')


def parse_skill(path):
    raw, text = read_text(path)
    lines = text.splitlines()
    if not lines or lines[0] != '---':
        raise ValueError('Frontmatter must start on the first line')
    end = next((i for i in range(1, len(lines)) if lines[i] == '---'), None)
    if end is None:
        raise ValueError('Unclosed frontmatter')
    meta = yaml.load('\n'.join(lines[1:end]), Loader=UniqueLoader)
    if not isinstance(meta, dict):
        raise ValueError('Frontmatter must be a mapping')
    return raw, text, meta, '\n'.join(lines[end + 1 :])


def validate(directory):
    root = directory.absolute()
    errors, warnings = [], []
    result = {
        'path': str(root),
        'profile': 'portable-ascii',
        'tokens': None,
        'errors': errors,
        'warnings': warnings,
    }

    try:
        if root.is_symlink():
            raise ValueError('Skill directory must not be a symlink')
        raw, text, meta, body = parse_skill(root / 'SKILL.md')
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
        errors.append(str(exc))
        result['valid'] = False
        return result

    result.update(
        {
            'sha256': hashlib.sha256(raw).hexdigest(),
            'bytes': len(raw),
            'lines': len(text.splitlines()),
            'name': meta.get('name'),
        }
    )

    name = meta.get('name')
    if not (isinstance(name, str) and 1 <= len(name) <= 64 and NAME.fullmatch(name)):
        errors.append('Invalid portable ASCII name')
    elif name != root.name:
        errors.append('name must match the parent directory')

    description = meta.get('description')
    if not (isinstance(description, str) and 1 <= len(description) <= 1024 and description.strip()):
        errors.append('description must be a non-empty string <=1024 chars')

    for field, limit in (('compatibility', 500),):
        if field in meta:
            value = meta[field]
            if not (isinstance(value, str) and 1 <= len(value) <= limit and value.strip()):
                errors.append(f'{field} must be a string of 1–{limit} chars')

    for field in ('license', 'allowed-tools'):
        if field in meta and not isinstance(meta[field], str):
            errors.append(f'{field} must be a string')

    if 'metadata' in meta:
        value = meta['metadata']
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in value.items()
        ):
            errors.append('metadata must map strings to strings')

    unknown = set(meta) - CORE_FIELDS
    if unknown:
        warnings.append('Host extensions require separate review: ' + ', '.join(sorted(map(str, unknown))))

    if not body.strip():
        warnings.append('Empty instruction body')

    line_count = result['lines']
    if line_count > 300:
        warnings.append('Above local 300-line review threshold')
    if line_count >= 500:
        warnings.append("Not below the specification's 500-line guidance")

    resolved_root = root.resolve()
    try:
        for item in root.rglob('*'):
            if item.is_symlink():
                errors.append(f'Symlink rejected: {item.relative_to(root)}')
    except OSError as exc:
        errors.append(f'Cannot inspect package tree: {exc}')

    for target in markdown_links(body):
        target = target.strip('<>')
        if target.startswith('#'):
            continue
        if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', target) and not re.match(r'^[A-Za-z]:[\\/]', target):
            warnings.append(f'External reference not fetched: {target}')
            continue
        target = unquote(target.split('#', 1)[0])
        if not target:
            continue
        candidate = Path(target)
        if PurePosixPath(target).is_absolute() or re.match(r'^[A-Za-z]:[\\/]', target):
            errors.append(f'Absolute resource path: {target}')
            continue
        resolved = (root / candidate).resolve()
        try:
            resolved.relative_to(resolved_root)
        except ValueError:
            errors.append(f'Resource escapes skill directory: {target}')
            continue
        if not resolved.exists():
            errors.append(f'Missing resource: {target}')

    result['valid'] = not errors
    result['scope_note'] = 'Static checks only; not security certification or behavioral proof'
    return result


def git_files(root, include_ignored=()):
    actual = subprocess.check_output(
        ['git', '-C', str(root), 'rev-parse', '--show-toplevel'],
        text=True,
    ).strip()
    if Path(actual).resolve() != root.resolve():
        raise ValueError('Pass the repository root, not a subdirectory')
    raw = subprocess.check_output(
        [
            'git',
            '-C',
            str(root),
            'ls-files',
            '--cached',
            '--others',
            '--exclude-standard',
            '-z',
        ]
    )
    files = {p.decode('utf-8') for p in raw.split(b'\0') if p}
    for prefix in include_ignored:
        base = root / prefix
        if not base.is_dir():
            continue
        for path in base.rglob('*'):
            if path.is_file():
                files.add(path.relative_to(root).as_posix())
    return sorted(files)


def audit(root, roots, include_ignored=False):
    root = root.resolve()
    prefixes = []
    for value in roots:
        candidate = Path(value)
        if candidate.is_absolute() or '..' in candidate.parts:
            raise ValueError('skills-root must be repository-relative')
        prefixes.append(candidate.as_posix().rstrip('/') + '/')

    instructions, skills, issues = [], [], []
    paths = git_files(root, tuple(prefixes) if include_ignored else ())
    for rel in paths:
        path = root / rel
        instruction = path.name in INSTRUCTION_NAMES
        skill = path.name == 'SKILL.md' and any(rel.startswith(prefix) for prefix in prefixes)
        if not instruction and not skill:
            continue

        if any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents):
            issues.append({'path': rel, 'error': 'Symlinked parent skipped'})
            continue

        try:
            if skill:
                raw, _, meta, _ = parse_skill(path)
                skills.append(
                    {
                        'path': rel,
                        'name': meta.get('name'),
                        'description': meta.get('description'),
                        'sha256': hashlib.sha256(raw).hexdigest(),
                    }
                )
            else:
                raw, _ = read_text(path)
                instructions.append(
                    {
                        'path': rel,
                        'bytes': len(raw),
                        'sha256': hashlib.sha256(raw).hexdigest(),
                    }
                )
        except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
            issues.append({'path': rel, 'error': str(exc)})

    by_name = defaultdict(list)
    for skill in skills:
        name = skill['name']
        if isinstance(name, str):
            by_name[name].append(skill['path'])

    return {
        'repository': str(root),
        'declared_skill_roots': roots,
        'include_ignored': include_ignored,
        'instructions': instructions,
        'skills': skills,
        'duplicate_names': {name: paths for name, paths in by_name.items() if len(paths) > 1},
        'issues': issues,
        'active_instruction_resolution': 'not determined',
        'semantic_duplicate_detection': 'not performed',
    }


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)

    check = sub.add_parser('validate')
    check.add_argument('directory', type=Path)

    inventory = sub.add_parser('audit')
    inventory.add_argument('repository', type=Path)
    inventory.add_argument('--skills-root', action='append', dest='roots')
    inventory.add_argument(
        '--include-ignored',
        action='store_true',
        help='Include files under declared skill roots ignored by git (local Context Files)',
    )

    args = parser.parse_args()
    try:
        if args.command == 'validate':
            report = validate(args.directory)
            emit(report)
            return 0 if report['valid'] else 1
        emit(audit(args.repository, args.roots or ['.agents/skills'], include_ignored=args.include_ignored))
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        emit({'error': str(exc)})
        return 2


if __name__ == '__main__':
    sys.exit(main())
