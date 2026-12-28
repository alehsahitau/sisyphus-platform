#!/usr/bin/env python3
"""Lock версий skills: SHA-256, версия и размер.

Lock — часть поставки репозитория: он фиксирует точный байтовый состав
`.skills/` для любого клона. Запуск:
    uv.exe run python .skills/tools/skill_lock.py --check
    uv.exe run python .skills/tools/skill_lock.py --write
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / 'skills.lock.json'
SCHEMA = 1


def parse_frontmatter(text: str) -> dict:
    lines = text.splitlines()
    if not lines or lines[0] != '---':
        raise ValueError('SKILL.md must start with frontmatter')
    end = next((index for index in range(1, len(lines)) if lines[index] == '---'), None)
    if end is None:
        raise ValueError('Unclosed frontmatter')
    meta = yaml.safe_load('\n'.join(lines[1:end])) or {}
    if not isinstance(meta, dict):
        raise ValueError('Frontmatter must be a mapping')
    return meta


def build_lock() -> dict:
    skills = {}
    for path in sorted(ROOT.glob('*/SKILL.md')):
        raw = path.read_bytes()
        text = raw.decode('utf-8')
        meta = parse_frontmatter(text)
        name = meta.get('name') or path.parent.name
        metadata = meta.get('metadata')
        version = metadata.get('version') if isinstance(metadata, dict) else None
        skills[str(name)] = {
            'path': path.relative_to(ROOT).as_posix(),
            'version': str(version) if version else 'unversioned',
            'sha256': hashlib.sha256(raw).hexdigest(),
            'bytes': len(raw),
            'lines': len(text.splitlines()),
        }
    return {
        'schema': SCHEMA,
        'root': '.skills',
        'generated_at': date.today().isoformat(),
        'policy': 'published with the repository; bump version on behavior change',
        'skills': skills,
    }


def check_lock(current: dict) -> int:
    if not LOCK.is_file():
        print(f'lock не найден: {LOCK}')
        return 1
    try:
        existing = json.loads(LOCK.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        print(f'lock не читается: {type(exc).__name__}: {exc}')
        return 1
    old_skills = existing.get('skills') or {}
    new_skills = current['skills']
    drift = []
    for name in sorted(set(old_skills) | set(new_skills)):
        old = old_skills.get(name)
        new = new_skills.get(name)
        if old is None:
            drift.append(f'новый skill: {name}')
        elif new is None:
            drift.append(f'удалён skill: {name}')
        elif old.get('sha256') != new['sha256'] or old.get('version') != new['version']:
            drift.append(f'изменён: {name} ({old.get("version")} -> {new["version"]})')
    if drift:
        print('lock расходится с файлами:')
        for item in drift:
            print(f'  - {item}')
        return 1
    print(f'ok: {len(new_skills)} skills совпадают с lock')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--write', action='store_true', help='перезаписать lock текущими файлами')
    group.add_argument('--check', action='store_true', help='проверить lock без записи (по умолчанию)')
    args = parser.parse_args()
    current = build_lock()
    if args.write:
        # Явный LF: Windows-текстовый режим иначе пишет CRLF и ломает diff-check/verify.
        LOCK.write_text(json.dumps(current, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        print(f'lock записан: {LOCK} ({len(current["skills"])} skills)')
        return 0
    return check_lock(current)


if __name__ == '__main__':
    sys.exit(main())
