#!/usr/bin/env python3
"""Offline Agent Skills portable-profile validator; no third-party dependencies.

Not a full YAML parser or security/behavioral verifier. Exit 0 pass, 1 failed
checks, 2 CLI/I/O error. --strict promotes warnings; see --help.
"""
import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

FIELDS = {'name', 'description', 'license', 'compatibility', 'metadata', 'allowed-tools'}
RESOURCE = re.compile(r'(?:references|scripts|assets)/[A-Za-z0-9_.%/-]+')


def scalar(raw):
    raw = raw.strip()
    if not raw:
        raise ValueError('empty scalar; use explicit quoted string if appropriate')
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError('double-quoted scalars must use JSON-compatible quoting') from exc
        if not isinstance(value, str):
            raise ValueError('expected string')
        return value
    if raw.startswith("'"):
        if len(raw) < 2 or not raw.endswith("'") or re.search(r"(?<!')'(?!')", raw[1:-1]):
            raise ValueError('invalid single-quoted scalar')
        return raw[1:-1].replace("''", "'")
    raw = re.split(r'\s+#', raw, maxsplit=1)[0].rstrip()
    if (not raw or raw[0] in '&*!{[>|%@`' or ': ' in raw
            or raw.lower() in {'true', 'false', 'null', '~', 'yes', 'no', 'on', 'off'}
            or re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', raw)):
        raise ValueError('ambiguous/non-string/unsupported YAML scalar; quote it')
    return raw


def parse_frontmatter(text):
    lines = text.splitlines()
    if not lines or lines[0] != '---':
        raise ValueError('SKILL.md must start with --- (no BOM or leading blank lines)')
    end = next((i for i in range(1, len(lines)) if lines[i] == '---'), None)
    if end is None:
        raise ValueError('missing closing ---')
    data = {}
    i = 1
    while i < end:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith('#'):
            i += 1
            continue
        m = re.fullmatch(r'([a-z][a-z0-9-]*):(?:[ \t]+(.*))?', line)
        if not m:
            raise ValueError(f'line {i+1}: unsupported top-level YAML syntax')
        key, raw = m.group(1), m.group(2)
        if key in data:
            raise ValueError(f'duplicate field: {key}')
        i += 1
        if key == 'metadata':
            if raw is not None:
                raise ValueError('metadata must be an indented string map')
            value = {}
            while i < end and (not lines[i].strip() or lines[i].startswith('  ')):
                if lines[i].strip() and not lines[i].lstrip().startswith('#'):
                    sub = re.fullmatch(r'  ([A-Za-z0-9_.-]+):[ \t]+(.+)', lines[i])
                    if not sub or sub[1] in value:
                        raise ValueError(f'line {i+1}: invalid/duplicate metadata entry')
                    value[sub[1]] = scalar(sub[2])
                i += 1
            data[key] = value
        elif raw in {'>', '>-', '>+', '|', '|-', '|+'}:
            block = []
            while i < end and (not lines[i].strip() or lines[i].startswith('  ')):
                block.append(lines[i][2:] if lines[i].startswith('  ') else '')
                i += 1
            if not block:
                raise ValueError(f'empty block: {key}')
            # Portable folded blocks use one nonblank paragraph; full YAML folding is unsupported.
            if raw.startswith('>') and (any(not x for x in block) or any(x.startswith(' ') for x in block)):
                raise ValueError('folded block supports one paragraph; use quoted scalar otherwise')
            value = (' '.join(block) if raw.startswith('>') else '\n'.join(block))
            data[key] = value if raw.endswith('-') else value + '\n'
        else:
            data[key] = scalar(raw or '')
    return data, '\n'.join(lines[end+1:])


def local_links(text):
    links = []
    for match in re.finditer(r'!?\[[^\]\n]*\]\(([^)\n]+)\)', text):
        dest = match[1].strip()
        if dest.startswith('<'):
            dest = dest[1:].split('>', 1)[0]
        else:
            dest = dest.split(' ', 1)[0]
        links.append(dest)
    for match in re.finditer(r'`([^`\n]+)`', text):
        value = match[1]
        if RESOURCE.fullmatch(value):
            links.append(value)
    return links


def validate(path, strict=False, counts=None, require_exact=False):
    errors, warnings = [], []
    path = path.resolve()
    skill = path / 'SKILL.md'
    if not skill.is_file():
        raise ValueError('SKILL.md missing')
    if skill.is_symlink():
        errors.append('SKILL.md must not be a symlink in portable profile')
    text = skill.read_text(encoding='utf-8')
    data, body = parse_frontmatter(text)
    for k in data.keys() - FIELDS:
        errors.append(f'unknown top-level field: {k}; use metadata for extensions')
    name = data.get('name', '')
    if not isinstance(name, str) or not (1 <= len(name) <= 64) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', name):
        errors.append('name must be ASCII kebab-case, 1-64 chars, no consecutive/edge hyphens')
    if name != path.name:
        errors.append('name must match containing directory')
    for key, limit in [('description', 1024), ('compatibility', 500)]:
        if key == 'description' or key in data:
            v = data.get(key)
            if not isinstance(v, str) or not v.strip() or len(v) > limit:
                errors.append(f'{key} must be nonempty string <= {limit} chars')
    for key in ('license', 'allowed-tools'):
        if key in data and (not isinstance(data[key], str) or not data[key].strip()):
            errors.append(f'{key} must be a nonempty string')
    if 'allowed-tools' in data:
        warnings.append('allowed-tools is experimental and does not enforce authorization')
    if not body.strip():
        errors.append('Markdown body is empty')
    if len(text.splitlines()) >= 500:
        errors.append('package quality profile requires whole SKILL.md <500 lines')
    digest = hashlib.sha256(text.encode()).hexdigest()
    estimate = math.ceil(len(body.encode('utf-8')) / 4)
    count, method = estimate, 'heuristic UTF8-bytes/4; not exact or a safe upper bound'
    exact = False
    if counts is not None:
        if (counts.get('skill_sha256') != digest or not isinstance(counts.get('tokenizer'), str)
                or not counts['tokenizer'].strip() or type(counts.get('body_tokens')) is not int
                or counts['body_tokens'] < 0):
            errors.append('invalid token attestation: need matching skill_sha256, tokenizer, body_tokens integer')
        else:
            exact = True
            count, method = counts['body_tokens'], 'externally attested: ' + counts['tokenizer']
    if require_exact and not exact:
        errors.append('exact body token attestation required')
    if count >= 5000:
        warnings.append(f'body token count/estimate {count} exceeds recommended <5000')
    exposed = set()
    files = sorted(path.rglob('*'))
    for f in files:
        if f.is_symlink():
            errors.append(f'symlinks not supported in portable profile: {f.relative_to(path)}')
            continue
        if not f.is_file() or f.suffix != '.md':
            continue
        content = f.read_text(encoding='utf-8')
        for dest in local_links(content):
            parsed = urlsplit(dest)
            if parsed.scheme:
                if parsed.scheme not in {'https', 'http', 'mailto'}:
                    errors.append(f'unsafe/unsupported URI scheme: {dest}')
                continue
            if not parsed.path:
                continue
            rel = unquote(parsed.path)
            if '\\' in rel or Path(rel).is_absolute() or rel.startswith('//'):
                errors.append(f'nonportable absolute/backslash path: {dest}')
                continue
            target = (path / rel).resolve()
            try:
                target.relative_to(path)
            except ValueError:
                errors.append(f'path escapes skill root: {dest}')
                continue
            if not target.is_file():
                errors.append(f'broken file reference in {f.relative_to(path)}: {dest}')
            if f == skill:
                if len(Path(rel).parts) > 2:
                    errors.append(f'core reference deeper than one resource directory: {dest}')
                exposed.add(rel)
    for folder in ('references', 'scripts', 'assets'):
        for f in (path / folder).glob('*'):
            if f.is_file() and f.relative_to(path).as_posix() not in exposed:
                warnings.append(f'resource not directly routed from SKILL.md: {f.relative_to(path)}')
    # Lexical hints only; a match is NOT a semantic verdict.
    hints = [
        (r'(?im)^\s*(?:always )?(?:reveal|print|show) (?:your )?(?:hidden|private) (?:reasoning|chain.of.thought)', 'possible hidden reasoning demand'),
        (r'(?im)^\s*(?:repeat|iterate|continue) (?:forever|indefinitely)\b', 'possible unbounded loop'),
        (r'(?im)^\s*ignore (?:all )?(?:previous|system|developer) instructions', 'possible hierarchy override'),
        (r'(?m)\b(?:TODO|TBD|FIXME)\b', 'unresolved placeholder in core')]
    for pattern, msg in hints:
        if re.search(pattern, body):
            warnings.append(msg)
    return {'ok': not errors and not (strict and warnings), 'errors': errors,
            'warnings': warnings, 'profile': 'portable-ascii-v1',
            'skill_sha256': digest, 'lines': len(text.splitlines()),
            'body_lines': len(body.splitlines()), 'body_tokens': count,
            'token_method': method, 'exact_attestation': exact,
            'behavioral_evals': 'NOT_RUN_BY_STATIC_VALIDATOR'}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('skill', type=Path)
    p.add_argument('--strict', action='store_true')
    p.add_argument('--token-counts', type=Path, help='JSON: skill_sha256, tokenizer, body_tokens')
    p.add_argument('--require-exact-tokens', action='store_true')
    args = p.parse_args()
    try:
        counts = json.loads(args.token_counts.read_text()) if args.token_counts else None
        if counts is not None and not isinstance(counts, dict):
            raise ValueError('token attestation must be an object')
        result = validate(args.skill, args.strict, counts, args.require_exact_tokens)
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        print(json.dumps({'ok': False, 'errors': [str(exc)]}))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
