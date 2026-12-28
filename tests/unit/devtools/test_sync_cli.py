"""CLI `python -m devtools.sync`: команды, JSON-вывод и коды возврата."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from devtools.sync import cli
from devtools.sync.state import load_state, save_state

from tests.unit.devtools.sync_support import (
    commit_files,
    init_repo,
    load_real_rules,
    make_state,
)

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from devtools.sync.rules import SyncRules


def _cli_setup(tmp_path: Path) -> tuple[SyncRules, Path, Path, Path, str, str, str, str]:
    rules = load_real_rules()
    source = init_repo(tmp_path / 'source', branch=rules.source_branch)
    base = commit_files(source, {'src/app.py': 'value = 1\n'}, 'base')
    head = commit_files(source, {'src/app.py': 'value = 2\n'}, 'feat: change')
    platform = init_repo(tmp_path / 'platform')
    pbase = commit_files(
        platform,
        {
            'config/ui.toml': '[components]\nchat = true\n',
            'src/ui_reflex/app.py': 'USED = "chat"\n',
        },
        'base',
    )
    phead = commit_files(platform, {'docs/added.md': 'doc\n'}, 'docs: add')
    state_path = tmp_path / 'state.toml'
    save_state(
        state_path,
        make_state(
            source_common_base=base,
            source_local=base,
            source_remote=base,
            platform_previous=pbase,
            platform_synced=phead,
            platform_mirror='a' * 40,
        ),
    )
    return rules, source, platform, state_path, base, head, pbase, phead


def test_cli_plan_briefs_gates_and_status(tmp_path: Path) -> None:
    rules, source, platform, state_path, base, head, _pbase, _phead = _cli_setup(tmp_path)
    common = ['--rules', str(rules.raw_path), '--state', str(state_path)]
    root = rules.repo_root

    plan_out = tmp_path / 'plan.json'
    plan_code = cli.main(
        [
            'plan',
            *common,
            '--source-repo',
            str(source),
            '--platform-repo',
            str(platform),
            '--local-ref',
            head,
            '--base-local',
            base,
            '--base-remote',
            base,
            '--no-remote',
            '--json',
            '--out',
            str(plan_out),
        ],
        repo_root=root,
    )
    assert plan_code == 0
    plan_payload = json.loads(plan_out.read_text(encoding='utf-8'))
    assert plan_payload['local']['current'] == head
    assert [item['path'] for item in plan_payload['entries']] == ['src/app.py']

    briefs_out = tmp_path / 'briefs'
    briefs_code = cli.main(['briefs', *common, '--out', str(briefs_out)], repo_root=root)
    assert briefs_code == 0
    assert (briefs_out / 'index.md').is_file()
    assert len(list(briefs_out.iterdir())) == 10

    gates_out = tmp_path / 'gates.json'
    gates_code = cli.main(
        ['gates', *common, '--paths', 'src/ui_reflex/app.py', '--json', '--out', str(gates_out)],
        repo_root=root,
    )
    assert gates_code == 0
    gates_payload = json.loads(gates_out.read_text(encoding='utf-8'))
    assert 'ui_unit' in {check['name'] for check in gates_payload['checks']}
    assert gates_payload['checks'][-1]['final'] is True

    status_out = tmp_path / 'status.json'
    status_code = cli.main(
        [
            'status',
            *common,
            '--source-repo',
            str(source),
            '--no-remote',
            '--json',
            '--out',
            str(status_out),
        ],
        repo_root=root,
    )
    assert status_code == 0
    status_payload = json.loads(status_out.read_text(encoding='utf-8'))
    assert status_payload['source_head'] == head
    assert status_payload['needs_sync'] is True


def test_cli_verify_domain_trace_db_check_mirror_and_record(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rules, source, platform, state_path, base, head, pbase, phead = _cli_setup(tmp_path)
    common = ['--rules', str(rules.raw_path), '--state', str(state_path)]
    root = rules.repo_root

    verify_code = cli.main(
        [
            'verify',
            *common,
            '--platform-repo',
            str(platform),
            '--base',
            pbase,
            '--rev',
            phead,
        ],
        repo_root=root,
    )
    assert verify_code == 0

    trace_code = cli.main(
        ['domain-trace', '--rules', str(rules.raw_path), '--base', pbase, '--rev', phead, '--check'],
        repo_root=platform,
    )
    assert trace_code == 0

    db_out = tmp_path / 'db.json'
    db_code = cli.main(
        [
            'db-check',
            *common,
            '--source-repo',
            str(source),
            '--ref',
            base,
            '--platform-repo',
            str(platform),
            '--json',
            '--out',
            str(db_out),
        ],
        repo_root=root,
    )
    assert db_code == 0
    db_payload = json.loads(db_out.read_text(encoding='utf-8'))
    assert db_payload['stats']['platform_files'] == 0

    capsys.readouterr()
    mirror_code = cli.main(
        [
            'mirror',
            *common,
            '--platform-repo',
            str(platform),
            '--mirror-repo',
            str(platform),
            '--no-remote',
            '--dry-run',
        ],
        repo_root=root,
    )
    mirrored = capsys.readouterr().out
    assert mirror_code == 0
    assert 'DRY-RUN' in mirrored

    record_code = cli.main(
        [
            'record',
            *common,
            '--source-local',
            head,
            '--source-remote',
            base,
            '--platform-previous',
            pbase,
            '--platform-synced',
            phead,
            '--mirror-commit',
            'b' * 64,
            '--date',
            '2026-12-22',
        ],
        repo_root=root,
    )
    assert record_code == 0
    saved = load_state(state_path)
    assert saved.source_local_commit == head
    assert saved.platform_mirror_commit == 'b' * 64
    assert saved.updated_at == '2026-12-22'

    missing_code = cli.main(
        [
            'status',
            '--rules',
            str(rules.raw_path),
            '--state',
            str(tmp_path / 'missing.toml'),
            '--source-repo',
            str(source),
            '--no-remote',
        ],
        repo_root=root,
    )
    assert missing_code == 2
    assert '[ERROR]' in capsys.readouterr().err


def test_cli_late_commits_reports_new_commits_and_check_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rules, source, _platform, state_path, _base, head, _pbase, _phead = _cli_setup(tmp_path)
    common = ['--rules', str(rules.raw_path), '--state', str(state_path)]
    out = tmp_path / 'late.json'
    code = cli.main(
        [
            'late-commits',
            *common,
            '--source-repo',
            str(source),
            '--json',
            '--out',
            str(out),
        ],
        repo_root=rules.repo_root,
    )
    assert code == 0
    payload = json.loads(out.read_text(encoding='utf-8'))
    assert payload['commits_total'] == 1
    assert payload['late_commits'] is True
    branch_commits = [item for branch in payload['branches'] for item in branch['commits']]
    assert [item['sha'] for item in branch_commits] == [head]
    assert any('feat/chat-timeline-ui' in item for item in payload['warnings'])

    check_code = cli.main(
        [
            'late-commits',
            *common,
            '--source-repo',
            str(source),
            '--check',
        ],
        repo_root=rules.repo_root,
    )
    assert check_code == 1
    assert 'feat: change' in capsys.readouterr().out

    record_code = cli.main(
        [
            'record',
            *common,
            '--source-local',
            head,
            '--source-remote',
            head,
        ],
        repo_root=rules.repo_root,
    )
    assert record_code == 0
    clean_code = cli.main(
        [
            'late-commits',
            *common,
            '--source-repo',
            str(source),
            '--check',
        ],
        repo_root=rules.repo_root,
    )
    assert clean_code == 0


def test_cli_verify_reports_secret_and_crlf_in_added_lines(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rules, _source, platform, state_path, _base, _head, pbase, _phead = _cli_setup(tmp_path)
    token = 'xoxb-' + '123456789012-' + 'abcdefghijklmnop'
    bad = commit_files(
        platform,
        {
            'tests/test_secret.py': f'TOKEN = "{token}"\n',
            'docs/crlf.md': b'one\r\ntwo\r\n',
        },
        'bad: secret and crlf',
    )
    code = cli.main(
        [
            'verify',
            '--rules',
            str(rules.raw_path),
            '--state',
            str(state_path),
            '--platform-repo',
            str(platform),
            '--base',
            pbase,
            '--rev',
            bad,
        ],
        repo_root=rules.repo_root,
    )
    output = capsys.readouterr().out
    assert code == 1
    assert 'secret-token' in output
    assert 'crlf' in output
    assert token not in output
