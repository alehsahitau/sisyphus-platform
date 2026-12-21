"""Планирование, статус, снимки и verify синка Sisyphus."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

import pytest
from devtools.sync.errors import SyncConfigError
from devtools.sync.gitutil import is_git_repo
from devtools.sync.source_sync import (
    collect_plan,
    collect_status,
    render_plan_markdown,
    render_status,
    snapshot_refs,
    verify_sync,
)

from tests.unit.devtools.sync_support import commit_files, git, init_repo, load_real_rules, make_state

if TYPE_CHECKING:
    from pathlib import Path

    from devtools.sync.rules import SyncRules


def _dict(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    return cast('dict[str, Any]', value)


def _list(value: object) -> list[Any]:
    assert isinstance(value, list)
    return cast('list[Any]', value)


def _excluded_sample(rules: SyncRules) -> str:
    pattern = next(item.pattern for item in rules.exclusions if item.pattern.endswith('/**'))
    return pattern[:-3] + '/sample.py'


def _build_plan_fixture(tmp_path: Path) -> tuple[SyncRules, Path, Path, str, str, str, str]:
    rules = load_real_rules()
    source = init_repo(tmp_path / 'source', branch=rules.source_branch)
    excluded_path = _excluded_sample(rules)
    base = commit_files(
        source,
        {
            'src/app.py': 'value = 1\n',
            'docs/keep.md': 'first\nsecond\n',
            'docs/delete-me.md': 'obsolete\n',
        },
        'chore: base',
    )
    head = commit_files(
        source,
        {
            'src/app.py': 'value = 2\n',
            'docs/keep.md': b'first\r\nsecond\r\n',
            'docs/delete-me.md': None,
            'docs/new.md': 'fresh\n',
            excluded_path: 'removed domain\n',
            'src/ui_reflex/new_widget.py': 'WIDGET = 1\n',
        },
        'feat: local change',
    )
    git(source, 'checkout', '-q', '-b', 'remote-only', base)
    remote_sha = commit_files(
        source,
        {
            'db/maintenance/remote_note.sql': '-- remote\n',
            'src/remote_only.py': 'REMOTE = 1\n',
        },
        'fix: remote change',
    )
    git(source, 'checkout', '-q', rules.source_branch)
    platform = tmp_path / 'platform'
    (platform / 'src').mkdir(parents=True)
    (platform / 'src' / 'app.py').write_text('value = 0\n', encoding='utf-8')
    return rules, source, platform, base, head, remote_sha, excluded_path


def test_collect_plan_merges_local_and_remote_deltas(tmp_path: Path) -> None:
    rules, source, platform, base, head, remote_sha, excluded_path = _build_plan_fixture(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=base,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
    )

    plan = collect_plan(
        rules,
        state,
        platform_root=platform,
        source_repo=source,
        base_local=base,
        base_remote=base,
        local_ref='HEAD',
        remote_ref=remote_sha,
    )

    plan_local = _dict(plan['local'])
    plan_remote = _dict(plan['remote'])
    assert plan_local['current'] == head
    assert plan_remote['current'] == remote_sha
    assert any('feat: local change' in item for item in _list(plan_local['commits']))
    assert any('fix: remote change' in item for item in _list(plan_remote['commits']))
    assert plan['eol_noise'] == ['docs/keep.md']
    assert plan['warnings'] == []
    assert plan['blockers'] == []
    entries = {str(item['path']): _dict(item) for item in _list(plan['entries'])}
    assert 'docs/keep.md' not in entries
    assert entries['src/app.py']['category'] == 'port'
    assert entries['src/app.py']['cluster'] == 'R'
    assert entries['docs/new.md']['category'] == 'new'
    assert entries['docs/new.md']['cluster'] == 'X'
    assert entries['docs/delete-me.md']['category'] == 'delete'
    assert entries['docs/delete-me.md']['cluster'] == 'X'
    assert entries['src/ui_reflex/new_widget.py']['cluster'] == 'U'
    assert entries['src/ui_reflex/new_widget.py']['notes']
    assert entries['db/maintenance/remote_note.sql']['cluster'] == 'D'
    assert entries['src/remote_only.py']['category'] == 'new'
    assert entries[excluded_path]['category'] == 'excluded'
    assert 'прикладной домен' in entries[excluded_path]['reason']
    assert plan['counts'] == {'port': 1, 'new': 4, 'delete': 1, 'excluded': 1}
    assert plan['by_cluster'] == {'D': 1, 'R': 2, 'U': 1, 'X': 2}
    rendered = render_plan_markdown(plan)
    assert '# План синка' in rendered
    assert 'excluded=1' in rendered
    assert '`src/ui_reflex/new_widget.py` [new]' in rendered


def test_collect_plan_no_remote_and_blockers(tmp_path: Path) -> None:
    rules, source, platform, base, head, _remote_sha, _excluded_path = _build_plan_fixture(tmp_path)
    state = make_state(
        source_common_base=base,
        source_local=head,
        source_remote=base,
        platform_previous=base,
        platform_synced=base,
    )

    quiet = collect_plan(
        rules,
        state,
        platform_root=platform,
        source_repo=source,
        base_local=head,
        base_remote=base,
        no_remote=True,
    )
    assert quiet['blockers'] == []
    assert quiet['entries'] == []
    quiet_remote = _dict(quiet['remote'])
    assert quiet_remote['current'] == base
    assert quiet_remote['note']

    broken = collect_plan(
        rules,
        state,
        platform_root=platform,
        source_repo=source,
        base_local='f' * 40,
        base_remote=base,
        remote_ref='no-such-ref',
    )
    blockers = broken['blockers']
    assert isinstance(blockers, list)
    assert any('source-local' in item for item in blockers)
    assert any('remote-ref' in item for item in blockers)
    assert '## Блокеры' in render_plan_markdown(broken)
    assert not is_git_repo(platform)


def test_collect_status_sees_commits_untracked_and_crlf_noise(tmp_path: Path) -> None:
    rules = load_real_rules()
    source = init_repo(tmp_path / 'source', branch=rules.source_branch)
    head = commit_files(source, {'src/app.py': 'x = 1\n'}, 'base')
    state = make_state(
        source_local=head,
        source_remote=head,
        platform_previous=head,
        platform_synced=head,
    )
    clean = collect_status(rules, state, source_repo=source, no_remote=True)
    assert clean['needs_sync'] is False
    assert clean['blockers'] == []
    assert clean['warnings'] == []
    clean_worktree = cast('dict[str, Any]', clean['worktree'])
    assert clean_worktree['clean'] is True

    (source / 'src' / 'app.py').write_bytes(b'x = 1\r\n')
    eol_report = collect_status(rules, state, source_repo=source, no_remote=True)
    worktree = eol_report['worktree']
    assert isinstance(worktree, dict)
    assert worktree['eol_only'] == ['src/app.py']
    assert worktree['clean'] is True
    assert eol_report['needs_sync'] is False
    eol_warnings = cast('list[str]', eol_report['warnings'])
    assert any('CRLF' in item for item in eol_warnings)

    commit_files(source, {'src/app.py': 'x = 2\n'}, 'feat: next')
    (source / 'scratch.txt').write_text('new\n', encoding='utf-8')
    dirty = collect_status(rules, state, source_repo=source, no_remote=True)
    assert dirty['needs_sync'] is True
    assert dirty['blockers']
    pending = dirty['pending']
    assert isinstance(pending, dict)
    assert len(pending['local_commits']) == 1
    assert 'feat: next' in pending['local_commits'][0]
    rendered = render_status(dirty)
    assert 'Source:' in rendered
    assert '[local]' in rendered
    assert 'blocker:' in rendered


def test_snapshot_refs_extracts_tree_and_binary_diff(tmp_path: Path) -> None:
    rules = load_real_rules()
    source = init_repo(tmp_path / 'source', branch=rules.source_branch)
    base = commit_files(source, {'src/app.py': 'x = 1\n'}, 'base')
    binary = b'\x00\x01\r\n\x02\xff'
    head = commit_files(
        source,
        {'src/app.py': 'x = 2\n', 'assets/blob.bin': binary},
        'feat: binary',
    )
    state = make_state(source_local=head, source_remote=head)
    out = tmp_path / 'snap'

    returned = snapshot_refs(rules, state, out_dir=out, refs=[head], source_repo=source, base=base)

    assert returned == out.resolve()
    manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['base'] == base
    snapshot = manifest['snapshots'][0]
    assert snapshot['sha'] == head
    assert snapshot['ref'] == head
    assert any('feat: binary' in item for item in snapshot['commits'])
    short = head[:8]
    assert (out / f'src-{short}' / 'src' / 'app.py').read_text(encoding='utf-8') == 'x = 2\n'
    assert (out / f'src-{short}' / 'assets' / 'blob.bin').read_bytes() == binary
    diff_bytes = (out / f'diff-{short}.patch').read_bytes()
    assert b'diff --git' in diff_bytes
    assert 'feat: binary' in (out / f'stat-{short}.txt').read_text(encoding='utf-8')
    assert b'\r\n' not in (out / 'manifest.json').read_bytes()

    with pytest.raises(SyncConfigError, match='уже не пуст'):
        snapshot_refs(rules, state, out_dir=out, refs=[head], source_repo=source, base=base)
    inside = rules.repo_root / '.sync-snapshot-should-not-exist'
    with pytest.raises(SyncConfigError, match='внутри репозитория'):
        snapshot_refs(rules, state, out_dir=inside, refs=[head], source_repo=source, base=base)
    assert not inside.exists()


def test_verify_sync_clean_repo_and_findings(tmp_path: Path) -> None:
    rules = load_real_rules()
    platform = init_repo(tmp_path / 'platform')
    base = commit_files(
        platform,
        {
            'config/ui.toml': '[components]\nchat = true\n',
            'src/ui_reflex/app.py': 'USED = "chat"\n',
        },
        'base',
    )
    head = commit_files(platform, {'docs/new.md': 'clean\n'}, 'docs: add')
    state = make_state(platform_previous=base, platform_synced=head)

    clean = verify_sync(rules, state, platform_root=platform, base=base, rev='HEAD')
    assert clean['errors'] == 0
    assert clean['warnings'] == 0
    assert clean['changed_paths'] == 1
    assert clean['tags'] == ['docs']
    gates_payload = clean['gates']
    assert isinstance(gates_payload, dict)
    checks = gates_payload['checks']
    assert isinstance(checks, list)
    assert checks[-1]['name'] == 'full_check'

    excluded_path = _excluded_sample(rules)
    token = rules.forbidden_lexicon[0]
    bad_base = commit_files(
        platform,
        {
            'src/ui_reflex/app.py': 'USED = "chat"\n',
        },
        'chore: reset app',
    )
    bad_head = commit_files(
        platform,
        {
            'src/leak.py': f'VALUE = "{token}"   \n',
            'CHANGELOG.md': f'- provenance: {token}\n',
            excluded_path: 'removed\n',
        },
        'feat: leak',
    )
    bad_state = make_state(platform_previous=bad_base, platform_synced=bad_head)
    (platform / 'untracked.txt').write_text('dirty\n', encoding='utf-8')
    report = verify_sync(rules, bad_state, platform_root=platform, base=bad_base, rev='HEAD')
    findings = cast('list[dict[str, Any]]', report['findings'])
    pairs = [(item['rule'], item['path']) for item in findings]
    assert ('forbidden-lexicon', 'src/leak.py') in pairs
    assert ('excluded-path', excluded_path) in pairs
    assert ('diff-check', '.') in pairs
    assert ('untracked-files', '.') in pairs
    assert all(path != 'CHANGELOG.md' for rule, path in pairs if rule == 'forbidden-lexicon')
    errors_value = report['errors']
    assert isinstance(errors_value, int)
    assert errors_value > 0

    with pytest.raises(SyncConfigError, match='Нет базового коммита'):
        verify_sync(rules, bad_state, platform_root=platform, base='f' * 40, rev='HEAD')
