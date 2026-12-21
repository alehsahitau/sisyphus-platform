"""Скан предметной лексики, исключённых путей и мёртвых UI-компонентов."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from devtools.sync import domain_trace
from devtools.sync.errors import SyncConfigError

from tests.unit.devtools.sync_support import commit_files, init_repo, load_real_rules

if TYPE_CHECKING:
    from pathlib import Path

    from devtools.sync.rules import SyncRules


def _excluded_sample(rules: SyncRules) -> str:
    pattern = next(item.pattern for item in rules.exclusions if item.pattern.endswith('/**'))
    return pattern[:-3] + '/sample.py'


def _clean_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = init_repo(tmp_path / 'clean-repo')
    base = commit_files(
        repo,
        {
            'config/ui.toml': '[components]\nchat = true\ngood = true\n',
            'src/ui_reflex/app.py': 'USED = "chat good"\n',
        },
        'base',
    )
    return repo, base


def test_scan_tree_and_diff_detect_lexicon_dead_ui_and_provenance(tmp_path: Path) -> None:
    rules = load_real_rules()
    token = rules.forbidden_lexicon[0]
    excluded_path = _excluded_sample(rules)
    repo, base = _clean_repo(tmp_path)
    head = commit_files(
        repo,
        {
            'config/ui.toml': '[components]\nchat = true\ngood = true\nghost_panel = true\n',
            'src/leak.py': f'VALUE = "{token}"\n',
            'CHANGELOG.md': f'- provenance: {token}\n',
            'docs/adr/0001-engine-extraction.md': f'provenance: {token}\n',
            excluded_path: 'removed domain\n',
        },
        'feat: violations',
    )

    tree_findings = domain_trace.scan_tree(repo, rules)
    lexicon = [item for item in tree_findings if item.rule == 'forbidden-lexicon']
    assert [(item.path, item.line) for item in lexicon] == [('src/leak.py', 1)]
    excluded = [item for item in tree_findings if item.rule == 'excluded-path']
    assert [item.path for item in excluded] == [excluded_path]
    dead = [item for item in tree_findings if item.rule == 'dead-ui-config']
    assert [(item.path, item.line) for item in dead] == [('config/ui.toml', 4)]
    assert dead[0].is_error

    diff_findings = domain_trace.scan_diff(repo, base, rules, rev=head)
    assert any(item.rule == 'forbidden-lexicon' and item.path == 'src/leak.py' for item in diff_findings)
    assert any(item.rule == 'excluded-path' and item.path == excluded_path for item in diff_findings)
    assert not any(item.rule == 'forbidden-lexicon' and item.path != 'src/leak.py' for item in diff_findings)
    assert domain_trace.scan(repo, rules) == domain_trace.scan_tree(repo, rules)
    assert domain_trace.scan(repo, rules, base=base, rev=head) == diff_findings


def test_scan_diff_ignores_pre_existing_lines(tmp_path: Path) -> None:
    rules = load_real_rules()
    token = rules.forbidden_lexicon[0]
    repo = init_repo(tmp_path / 'repo')
    base = commit_files(
        repo,
        {
            'config/ui.toml': '[components]\nchat = true\n',
            'src/ui_reflex/app.py': 'chat\n',
            'src/legacy.py': f'OLD = "{token}"\n',
        },
        'base',
    )
    commit_files(repo, {'src/new.py': f'NEW = "{token}"\n'}, 'add')

    diff_findings = domain_trace.scan_diff(repo, base, rules, rev='HEAD')
    tree_findings = domain_trace.scan_tree(repo, rules)

    assert [(item.path, item.line) for item in diff_findings if item.rule == 'forbidden-lexicon'] == [('src/new.py', 1)]
    tree_lexicon = sorted(item.path for item in tree_findings if item.rule == 'forbidden-lexicon')
    assert tree_lexicon == ['src/legacy.py', 'src/new.py']


def test_scan_tree_clean_repo_and_dead_ui_errors(tmp_path: Path) -> None:
    rules = load_real_rules()
    clean_repo, _base = _clean_repo(tmp_path)
    assert domain_trace.scan_tree(clean_repo, rules) == []

    absent = init_repo(tmp_path / 'absent')
    (absent / 'README.md').write_text('no ui\n', encoding='utf-8')
    with pytest.raises(SyncConfigError, match='Не найден'):
        domain_trace.dead_ui_findings(absent)

    broken = init_repo(tmp_path / 'broken')
    (broken / 'config').mkdir()
    (broken / 'config' / 'ui.toml').write_text('components = [', encoding='utf-8')
    with pytest.raises(SyncConfigError, match='Не удалось прочитать'):
        domain_trace.dead_ui_findings(broken)

    empty = init_repo(tmp_path / 'empty')
    (empty / 'config').mkdir()
    (empty / 'config' / 'ui.toml').write_text('[theme]\nname = "x"\n', encoding='utf-8')
    assert domain_trace.dead_ui_findings(empty) == []

    (empty / 'config' / 'ui.toml').write_text('[theme]\nname = "x"\n', encoding='utf-8')
    (empty / 'src' / 'ui_reflex').mkdir(parents=True)
    (empty / 'src' / 'ui_reflex' / 'app.py').write_text('x = 1\n', encoding='utf-8')
    assert domain_trace.dead_ui_findings(empty) == []


def test_main_cli_check_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rules = load_real_rules()
    token = rules.forbidden_lexicon[0]
    clean_repo, _base = _clean_repo(tmp_path)
    rules_arg = str(rules.raw_path)

    clean_code = domain_trace.main(['--check', '--rules', rules_arg], repo_root=clean_repo)
    assert clean_code == 0

    dirty_repo = init_repo(tmp_path / 'dirty')
    commit_files(
        dirty_repo,
        {
            'config/ui.toml': '[components]\nchat = true\n',
            'src/ui_reflex/app.py': 'chat\n',
            'src/leak.py': f'VALUE = "{token}"\n',
        },
        'leak',
    )
    capsys.readouterr()
    dirty_code = domain_trace.main(['--check', '--json', '--rules', rules_arg], repo_root=dirty_repo)
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert dirty_code == 1
    assert any(item['rule'] == 'forbidden-lexicon' for item in payload)

    missing_rules = domain_trace.main(['--rules', str(tmp_path / 'missing.toml')], repo_root=clean_repo)
    assert missing_rules == 2
    assert '[ERROR]' in capsys.readouterr().err
