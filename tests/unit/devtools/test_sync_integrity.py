"""Предпуш-проверки diff: секреты в добавленных строках и CRLF."""

from __future__ import annotations

from typing import TYPE_CHECKING

from devtools.sync.integrity import (
    find_added_crlf,
    find_crlf_lines,
    scan_diff,
    scan_text,
)

from tests.unit.devtools.sync_support import commit_files, init_repo

if TYPE_CHECKING:
    from pathlib import Path


def _slack_token() -> str:
    """Собрать токен конкатенацией: литерал в тесте ловит push protection."""
    return 'xoxb-' + '123456789012-' + 'abcdefghijklmnop'


def test_scan_text_detects_tokens_but_skips_obvious_placeholders() -> None:
    token = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9'
    assert scan_text('x.py', f'TOKEN = "{token}"\n')[0].kind == 'github-token'
    slack = _slack_token()
    assert [item.kind for item in scan_text('x.py', f'TOKEN = "{slack}"\n')] == ['slack-token']
    assert scan_text('x.py', "TOKEN = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'\n") == ()
    assert scan_text('x.py', "TOKEN = 'AKIAIOSFODNN7EXAMPLE'\n") == ()
    assert scan_text('x.py', 'password=hunter2_super_secret\n') == ()


def test_scan_diff_only_checks_added_lines(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / 'platform')
    token = _slack_token()
    base = commit_files(repo, {'docs/base.md': f'old: {token}\n'}, 'base')
    clean = commit_files(repo, {'docs/base.md': f'old: {token}\nnew line\n'}, 'clean')
    assert scan_diff(repo, base, clean) == ()

    leaked = commit_files(repo, {'docs/leak.md': f'added: {token}\n'}, 'leak')
    matches = scan_diff(repo, clean, leaked)
    assert [(item.path, item.line, item.kind) for item in matches] == [('docs/leak.md', 1, 'slack-token')]


def test_find_added_crlf_detects_only_added_lines(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / 'platform')
    base = commit_files(repo, {'docs/base.md': 'ok\n'}, 'base')
    crlf = commit_files(repo, {'docs/crlf.md': b'one\r\ntwo\r\n'}, 'crlf')
    assert find_added_crlf(repo, base, crlf) == (('docs/crlf.md', 1), ('docs/crlf.md', 2))
    assert find_crlf_lines('+++ b/a.txt\n@@ -0,0 +1,1 @@\n+hello\n') == []
