"""Unit-тесты read-only помощника `skillcheck.py`.

Запуск:
    uv.exe run pytest .skills/tools/tests -q
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip('yaml')

SKILL_ROOT = Path(__file__).resolve().parents[2] / 'context-map'
SCRIPT = Path(__file__).resolve().parents[2] / 'tools' / 'skillcheck.py'
_SPEC = importlib.util.spec_from_file_location('sisyphus_skillcheck', SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
skillcheck = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(skillcheck)


def make_skill(root: Path, name: str = 'demo', extra: str = '', body: str = 'Тело skill.\n') -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: Тестовый skill.\n{extra}---\n\n{body}',
        encoding='utf-8',
        newline='\n',
    )
    return skill


def write_raw(skill: Path, text: str) -> None:
    skill.mkdir(parents=True, exist_ok=True)
    (skill / 'SKILL.md').write_text(text, encoding='utf-8', newline='\n')


def test_installed_skill_passes_validation() -> None:
    report = skillcheck.validate(SKILL_ROOT)

    assert report['valid'] is True
    assert report['name'] == 'context-map'
    assert report['tokens'] is None
    assert report['profile'] == 'portable-ascii'
    assert report['errors'] == []
    assert report['warnings'] == []


def test_valid_skill_reports_identity(tmp_path: Path) -> None:
    skill = make_skill(tmp_path)

    report = skillcheck.validate(skill)

    assert report['valid'] is True
    assert report['name'] == 'demo'
    assert report['bytes'] > 0
    assert report['lines'] > 0
    assert len(report['sha256']) == 64


def test_duplicate_yaml_keys_are_rejected(tmp_path: Path) -> None:
    skill = tmp_path / 'demo'
    write_raw(skill, '---\nname: demo\nname: demo\ndescription: x\n---\n\nbody\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('Duplicate YAML key' in error for error in report['errors'])


def test_metadata_must_map_strings_to_strings(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, extra='metadata:\n  version: 1.0\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('metadata must map strings to strings' in error for error in report['errors'])


def test_description_must_be_non_empty(tmp_path: Path) -> None:
    skill = tmp_path / 'demo'
    write_raw(skill, '---\nname: demo\ndescription: "   "\n---\n\nbody\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('description must be a non-empty string' in error for error in report['errors'])


def test_compatibility_limit_is_enforced(tmp_path: Path) -> None:
    compatibility = 'x' * 501
    skill = make_skill(tmp_path, extra=f'compatibility: "{compatibility}"\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('compatibility must be a string of 1' in error for error in report['errors'])


def test_license_and_allowed_tools_must_be_strings(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, extra='license: 1\nallowed-tools: [read, write]\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any(error == 'license must be a string' for error in report['errors'])
    assert any(error == 'allowed-tools must be a string' for error in report['errors'])


def test_empty_body_is_warning_not_error(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, body='   \n')

    report = skillcheck.validate(skill)

    assert report['valid'] is True
    assert 'Empty instruction body' in report['warnings']


def test_long_body_crosses_line_thresholds(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, body=''.join(f'line {index}\n' for index in range(500)))

    report = skillcheck.validate(skill)

    assert report['valid'] is True
    assert report['lines'] >= 500
    assert 'Above local 300-line review threshold' in report['warnings']
    assert "Not below the specification's 500-line guidance" in report['warnings']


def test_unicode_name_is_rejected_for_portable_profile(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, name='скилл')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('Invalid portable ASCII name' in error for error in report['errors'])


def test_name_must_match_directory(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, name='demo')
    renamed = tmp_path / 'other'
    skill.rename(renamed)

    report = skillcheck.validate(renamed)

    assert report['valid'] is False
    assert any('name must match the parent directory' in error for error in report['errors'])


def test_absolute_resource_link_is_rejected(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, body='[x](/etc/passwd)\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('Absolute resource path' in error for error in report['errors'])


def test_resource_escaping_skill_directory_is_rejected(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, body='[x](../../outside.md)\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('Resource escapes skill directory' in error for error in report['errors'])


def test_missing_resource_is_rejected(tmp_path: Path) -> None:
    skill = make_skill(tmp_path, body='[x](references/missing.md)\n')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('Missing resource' in error for error in report['errors'])


def test_links_inside_code_are_not_resources(tmp_path: Path) -> None:
    body = '```markdown\n[x](missing.md)\n```\n\nПример: `![alt](./missing.png)`\n'
    skill = make_skill(tmp_path, body=body)

    report = skillcheck.validate(skill)

    assert report['valid'] is True
    assert report['errors'] == []


@pytest.mark.parametrize(
    ('content', 'expected'),
    [
        ('name: demo\n', 'Frontmatter must start on the first line'),
        ('---\nname: demo\n', 'Unclosed frontmatter'),
    ],
)
def test_broken_frontmatter_is_rejected(tmp_path: Path, content: str, expected: str) -> None:
    skill = tmp_path / 'demo'
    write_raw(skill, content)

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any(expected in error for error in report['errors'])


def test_symlink_in_package_is_rejected(tmp_path: Path) -> None:
    skill = make_skill(tmp_path)
    target = tmp_path / 'outside.txt'
    target.write_text('x', encoding='utf-8')
    try:
        (skill / 'link.txt').symlink_to(target)
    except OSError:
        pytest.skip('Windows без привилегии на создание symlink')

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('Symlink rejected' in error for error in report['errors'])


def test_oversized_file_is_rejected(tmp_path: Path) -> None:
    skill = tmp_path / 'demo'
    skill.mkdir()
    head = b'---\nname: demo\ndescription: x\n---\n\n'
    (skill / 'SKILL.md').write_bytes(head + b'x' * skillcheck.MAX_BYTES)

    report = skillcheck.validate(skill)

    assert report['valid'] is False
    assert any('exceeds' in error for error in report['errors'])


def test_audit_reports_instructions_and_duplicate_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'AGENTS.md').write_text('# contract\n', encoding='utf-8')
    for rel, name in (
        ('.agents/skills/a/SKILL.md', 'dup'),
        ('.agents/skills/b/SKILL.md', 'dup'),
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: {name}\ndescription: x\n---\n\nbody\n', encoding='utf-8')
    listed = ['AGENTS.md', '.agents/skills/a/SKILL.md', '.agents/skills/b/SKILL.md', 'other/skill/SKILL.md']
    monkeypatch.setattr(skillcheck, 'git_files', lambda root, include_ignored=(): listed)

    report = skillcheck.audit(tmp_path, ['.agents/skills'])

    assert [item['path'] for item in report['instructions']] == ['AGENTS.md']
    assert len(report['skills']) == 2
    assert report['duplicate_names'] == {
        'dup': ['.agents/skills/a/SKILL.md', '.agents/skills/b/SKILL.md'],
    }
    assert report['active_instruction_resolution'] == 'not determined'
    assert report['semantic_duplicate_detection'] == 'not performed'


def test_audit_rejects_escaping_skills_root(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match='repository-relative'):
        skillcheck.audit(tmp_path, ['../outside'])


def test_audit_records_unparseable_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / '.agents' / 'skills' / 'bad' / 'SKILL.md'
    path.parent.mkdir(parents=True)
    path.write_text('---\nname: [\n---\n\nbody\n', encoding='utf-8')
    monkeypatch.setattr(
        skillcheck,
        'git_files',
        lambda root, include_ignored=(): ['.agents/skills/bad/SKILL.md'],
    )

    report = skillcheck.audit(tmp_path, ['.agents/skills'])

    assert report['skills'] == []
    assert len(report['issues']) == 1
    assert report['issues'][0]['path'] == '.agents/skills/bad/SKILL.md'


def test_audit_propagates_include_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, tuple[str, ...]] = {}

    def fake_git_files(root: Path, include_ignored: tuple[str, ...] = ()) -> list[str]:
        seen['include_ignored'] = include_ignored
        return []

    monkeypatch.setattr(skillcheck, 'git_files', fake_git_files)

    report = skillcheck.audit(tmp_path, ['.skills'], include_ignored=True)

    assert seen['include_ignored'] == ('.skills/',)
    assert report['include_ignored'] is True


def test_git_files_can_include_ignored_local_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = tmp_path / '.skills' / 'local'
    local.mkdir(parents=True)
    (local / 'SKILL.md').write_text('---\nname: local\ndescription: x\n---\n\nbody\n', encoding='utf-8')

    def fake_check_output(args: list[str], **kwargs: object) -> str | bytes:
        if 'rev-parse' in args:
            return str(tmp_path)
        return b'AGENTS.md\0'

    monkeypatch.setattr(skillcheck.subprocess, 'check_output', fake_check_output)

    files = skillcheck.git_files(tmp_path, ('.skills',))

    assert 'AGENTS.md' in files
    assert '.skills/local/SKILL.md' in files
