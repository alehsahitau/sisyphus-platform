#!/usr/bin/env python3
"""Validate discovery evidence structure, not truth or actual runtime enforcement."""
import argparse
import json
import sys
from pathlib import Path

REQUIRED = ('target', 'model', 'harness', 'instruction_hierarchy', 'tools',
            'constraints', 'existing_artifacts', 'evaluation', 'permissions', 'scope')
STATUSES = {'observed', 'user-provided', 'unknown', 'unavailable', 'not-applicable'}


def validate(data):
    errors = []
    if not isinstance(data, dict):
        return ['manifest must be an object']
    if data.get('schema_version') != '1.0':
        errors.append('schema_version must be 1.0')
    if not isinstance(data.get('checked_at'), str) or not data['checked_at'].strip():
        errors.append('checked_at required')
    for key in REQUIRED:
        row = data.get(key)
        if not isinstance(row, dict):
            errors.append(f'{key}: evidence record required')
            continue
        status = row.get('status')
        if status not in STATUSES:
            errors.append(f'{key}: invalid status')
        if not isinstance(row.get('summary'), str) or not row['summary'].strip():
            errors.append(f'{key}: nonempty summary required')
        evidence = row.get('evidence')
        if not isinstance(evidence, list) or any(not isinstance(x, str) or not x.strip() for x in evidence):
            errors.append(f'{key}: evidence must be list of nonempty pointers')
        elif status in {'observed', 'user-provided'} and not evidence:
            errors.append(f'{key}: observed/user-provided needs evidence pointer')
        if type(row.get('blocking')) is not bool:
            errors.append(f'{key}: blocking boolean required')
        elif row['blocking']:
            errors.append(f'{key}: unresolved blocking dependency')
        if status in {'unknown', 'unavailable', 'not-applicable'}:
            if not isinstance(row.get('reason'), str) or not row['reason'].strip():
                errors.append(f'{key}: reason required for {status}')
        if key in {'target', 'model', 'harness', 'instruction_hierarchy', 'permissions', 'scope'} and status not in {'observed', 'user-provided'}:
            errors.append(f'{key}: core deployment fact unresolved')
    blockers = data.get('blockers')
    if not isinstance(blockers, list):
        errors.append('blockers must be an array')
    elif blockers:
        errors.append('unresolved blockers present')
    if data.get('human_review_required') is not False:
        errors.append('manifest must be reviewed before gate (human_review_required=false)')
    return errors


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('manifest', type=Path)
    args = p.parse_args()
    try:
        errors = validate(json.loads(args.manifest.read_text(encoding='utf-8')))
    except (OSError, UnicodeError, ValueError) as exc:
        print(json.dumps({'ok': False, 'errors': [str(exc)]}))
        return 2
    print(json.dumps({'ok': not errors, 'errors': errors,
                      'limitation': 'Structure only; evidence truth and phase enforcement require host/reviewer.'}, indent=2))
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
