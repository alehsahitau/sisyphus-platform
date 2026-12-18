"""Benchmark-only CLI-шимы gws/gh и их загрузка в sandbox."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from devtools.bench.wrappers import pinchbench_agent as wrapper

_SHIM_DIR = Path(__file__).resolve().parents[3] / 'devtools' / 'bench' / 'shims'


def _run_shim(tmp_path: Path, name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - фиксированный локальный shim-скрипт
        [sys.executable, str(_SHIM_DIR / name), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def test_gws_shim_covers_gmail_calendar_drive_and_tasks(tmp_path: Path) -> None:
    """gws-шим отдаёт seed-данные и сохраняет изменения в состоянии workspace."""
    help_result = _run_shim(tmp_path, 'gws', '--help')
    unread = _run_shim(tmp_path, 'gws', 'gmail', 'messages', 'list', '--unread')
    message = _run_shim(tmp_path, 'gws', 'gmail', 'messages', 'get', 'msg_001')
    draft = _run_shim(
        tmp_path,
        'gws',
        'gmail',
        'drafts',
        'create',
        '--to',
        'alice@company.com',
        '--subject',
        'Re: Q3 Planning Meeting',
        '--body',
        'I will attend.',
    )
    event = _run_shim(
        tmp_path,
        'gws',
        'calendar',
        'events',
        'insert',
        '--summary',
        'Q3 Planning Meeting',
        '--start',
        '2026-07-10T14:00:00',
        '--end',
        '2026-07-10T15:00:00',
        '--attendees',
        'alice@company.com,bob@company.com',
    )
    files = _run_shim(tmp_path, 'gws', 'drive', 'files', 'list', '--query', 'Q3')
    share = _run_shim(
        tmp_path,
        'gws',
        'drive',
        'permissions',
        'create',
        '--file-id',
        'file001',
        '--email',
        'bob@company.com',
        '--role',
        'reader',
    )
    tasks = _run_shim(tmp_path, 'gws', 'tasks', 'list')
    created_task = _run_shim(tmp_path, 'gws', 'tasks', 'insert', '--title', 'Prepare Q3 slides')
    patched = _run_shim(tmp_path, 'gws', 'tasks', 'patch', 'task_001', '--status', 'completed', '--json')

    assert help_result.returncode == 0
    assert 'gws gmail messages list' in help_result.stdout
    assert {'msg_001', 'msg_002', 'msg_003'} <= set(unread.stdout.split())
    assert 'Q3 Planning Meeting' in message.stdout
    assert 'I will attend.' in draft.stdout
    assert 'Q3 Planning Meeting' in event.stdout
    assert 'Q3 Planning Agenda' in files.stdout
    assert 'bob@company.com' in share.stdout
    assert 'Review Q3 proposal' in tasks.stdout
    assert 'Prepare Q3 slides' in created_task.stdout
    assert json.loads(patched.stdout)['completed'] is True
    state = json.loads((tmp_path / '.bench_state' / 'gws.json').read_text(encoding='utf-8'))
    assert any(item['email'] == 'bob@company.com' for item in state['drive_files'][0]['permissions'])
    assert any(item['title'] == 'Prepare Q3 slides' for item in state['tasks'])


def test_gh_shim_covers_issue_pr_comment_and_api(tmp_path: Path) -> None:
    """gh-шим поддерживает list/view/comment и api для mock-репозитория."""
    issues = _run_shim(tmp_path, 'gh', 'issue', 'list')
    view = _run_shim(tmp_path, 'gh', 'issue', 'view', '1', '--comments')
    prs = _run_shim(tmp_path, 'gh', 'pr', 'list')
    commented = _run_shim(tmp_path, 'gh', 'issue', 'comment', '1', '--body', 'Investigate refresh-token race')
    api = _run_shim(tmp_path, 'gh', 'api', 'repos/testuser/my-project/issues')

    assert issues.returncode == 0
    assert '#1 Fix login bug' in issues.stdout
    assert '#2 Add dark mode support' in issues.stdout
    assert 'refresh-token' in view.stdout
    assert '#3 Fix SSO login flow' in prs.stdout
    assert 'issuecomment' in commented.stdout
    payload = json.loads(api.stdout)
    assert len(payload) == 2
    state = json.loads((tmp_path / '.bench_state' / 'gh.json').read_text(encoding='utf-8'))
    assert state['issues'][0]['comments'][-1]['body'] == 'Investigate refresh-token race'


def test_wrapper_uploads_cli_shims_and_profile_into_sandbox() -> None:
    """Wrapper загружает gws/gh и .profile с PATH, затем chmod-ит исполняемые файлы."""
    calls: list[tuple[str, Any]] = []

    class _Routing:
        def upload_files(self, files: list[tuple[str, bytes]]) -> list[SimpleNamespace]:
            calls.append(('upload', files))
            return [SimpleNamespace(path=path, error=None) for path, _ in files]

        def execute(self, command: str, *, timeout: int | None = None) -> SimpleNamespace:
            calls.append(('execute', (command, timeout)))
            return SimpleNamespace(output='', exit_code=0)

    wrapper._upload_benchmark_cli_shims(_Routing(), '/workspace', 60)

    files = calls[0][1]
    assert [path for path, _ in files] == [
        '/workspace/.bench_bin/gws',
        '/workspace/.bench_bin/gh',
        '/workspace/.profile',
    ]
    assert files[2][1] == b'export PATH=/workspace/.bench_bin:$PATH\n'
    assert 'chmod +x /workspace/.bench_bin/gws /workspace/.bench_bin/gh' in calls[1][1][0]


def test_wrapper_shim_chmod_timeout_is_failure() -> None:
    """exit_code=None при chmod не трактуется как успех."""

    class _Routing:
        def upload_files(self, files: list[tuple[str, bytes]]) -> list[SimpleNamespace]:
            return [SimpleNamespace(path=path, error=None) for path, _ in files]

        def execute(self, command: str, *, timeout: int | None = None) -> SimpleNamespace:
            del command, timeout
            return SimpleNamespace(output='', exit_code=None)

    with pytest.raises(RuntimeError, match='CLI-шимы'):
        wrapper._upload_benchmark_cli_shims(_Routing(), '/workspace', 60)
