"""Типизированный `run_playwright` для code_worker: команда, вывод и artifact."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.bootstrap.tools.browser_tools import build_browser_tools
from src.domain.subagent_task import SubagentWorkspaceAccess
from src.infrastructure.sandbox.task_scope import task_scope


class _FakeBrowserBackend:
    """Фейковый sandbox backend: пишет команды и отдаёт заданные ответы."""

    def __init__(
        self, *, exit_code: int | None = 0, artifact_exists: bool = True, artifact_exit_code: int | None = 0
    ) -> None:
        self.exit_code = exit_code
        self.artifact_exists = artifact_exists
        self.artifact_exit_code = artifact_exit_code
        self.calls: list[tuple[str, int | None]] = []

    def execute(self, command: str, *, timeout: int | None = None) -> SimpleNamespace:
        self.calls.append((command, timeout))
        if ' && test -f ' in command:
            if self.artifact_exit_code is None:
                return SimpleNamespace(output='', exit_code=None)
            return SimpleNamespace(output='', exit_code=0 if self.artifact_exists else 1)
        return SimpleNamespace(output='PLAYWRIGHT OK\n', exit_code=self.exit_code)


def _tool(backend: _FakeBrowserBackend) -> Any:
    return build_browser_tools(backend=backend, workspace_dir='/workspace')[0]


async def test_run_playwright_python_runner_returns_output_and_artifact() -> None:
    """Скрипт запускается в sandbox, артефакт проверяется и отдаётся artifact_ref."""
    backend = _FakeBrowserBackend()
    tool = _tool(backend)

    result = await tool.ainvoke(
        {
            'script_path': 'test_form.py',
            'runner': 'python',
            'timeout_sec': 45,
            'artifact_path': 'success.png',
        }
    )

    assert tool.name == 'run_playwright'
    assert result['status'] == 'ok'
    assert result['data']['exit_code'] == 0
    assert 'PLAYWRIGHT OK' in result['data']['output']
    assert result['artifact_ref'] == '/workspace/success.png'
    assert result['provenance']['trust_level'] == 'untrusted_data'
    assert backend.calls[0][0] == 'cd /workspace && python3 /workspace/test_form.py'
    assert backend.calls[0][1] == 45
    assert backend.calls[1][0].endswith('test -f /workspace/success.png')


async def test_run_playwright_pytest_runner_and_failed_exit_are_data() -> None:
    """pytest-режим использует `python3 -m pytest`, а ненулевой exit_code — данные."""
    backend = _FakeBrowserBackend(exit_code=1, artifact_exists=False)
    tool = _tool(backend)

    result = await tool.ainvoke({'script_path': 'tests/test_e2e.py', 'runner': 'pytest', 'artifact_path': 'out.png'})

    assert result['status'] == 'ok'
    assert result['data']['exit_code'] == 1
    assert result['data']['artifact_exists'] is False
    assert result['artifact_ref'] is None
    assert 'python3 -m pytest -q /workspace/tests/test_e2e.py' in backend.calls[0][0]


async def test_run_playwright_rejects_path_outside_workspace() -> None:
    """Путь вне `/workspace` отклоняется до запуска sandbox-команды."""
    backend = _FakeBrowserBackend()
    tool = _tool(backend)

    result = await tool.ainvoke({'script_path': '../escape.py'})

    assert result['status'] == 'error'
    assert result['error_code'] == 'invalid_argument'
    assert backend.calls == []


async def test_run_playwright_treats_none_exit_code_as_timeout_not_success() -> None:
    """exit_code=None (таймаут) не считается успешной проверкой артефакта."""
    backend = _FakeBrowserBackend(artifact_exit_code=None)
    tool = _tool(backend)

    result = await tool.ainvoke({'script_path': 'check.py', 'artifact_path': 'out.png'})

    assert result['status'] == 'ok'
    assert result['artifact_ref'] is None
    assert result['data']['artifact_exists'] is False


async def test_run_playwright_artifacts_scope_uses_task_root() -> None:
    """В artifacts-scope скрипт и артефакт привязаны к tasks/{task_id}, чтение родителя доступно."""
    backend = _FakeBrowserBackend()
    tool = _tool(backend)

    with task_scope('task-1', workspace_access=SubagentWorkspaceAccess.ARTIFACTS, workspace_dir='/workspace'):
        result = await tool.ainvoke(
            {
                'script_path': '/workspace/parent_check.py',
                'runner': 'python',
                'artifact_path': 'shot.png',
            }
        )

    assert result['status'] == 'ok'
    assert result['artifact_ref'] == '/workspace/tasks/task-1/shot.png'
    prefix = 'mkdir -p /workspace/tasks/task-1 && cd /workspace/tasks/task-1 && '
    assert backend.calls[0][0] == f'{prefix}python3 /workspace/parent_check.py'
    assert backend.calls[1][0] == f'{prefix}test -f /workspace/tasks/task-1/shot.png'


async def test_run_playwright_rejects_task_scope_escape_paths() -> None:
    """Выход из task root через `..`, абсолютный путь скрипта и чужой artifact отклоняются."""
    backend = _FakeBrowserBackend()
    tool = _tool(backend)

    with task_scope('task-1', workspace_access='artifacts', workspace_dir='/workspace'):
        traversal = await tool.ainvoke({'script_path': '../escape.py'})
        absolute = await tool.ainvoke({'script_path': '/etc/passwd.py'})
        artifact_outside = await tool.ainvoke(
            {'script_path': '/workspace/parent_check.py', 'artifact_path': '/workspace/out.png'}
        )
        artifact_traversal = await tool.ainvoke(
            {'script_path': '/workspace/parent_check.py', 'artifact_path': '/workspace/tasks/task-1/../out.png'}
        )

    for result in (traversal, absolute, artifact_outside, artifact_traversal):
        assert result['status'] == 'error'
        assert result['error_code'] == 'invalid_argument'
        assert '/etc' not in result['message']
    assert backend.calls == []


async def test_run_playwright_exclusive_scope_allows_workspace_paths() -> None:
    """В exclusive-scope команда идёт из /workspace, артефакт может быть в общем workspace."""
    backend = _FakeBrowserBackend()
    tool = _tool(backend)

    with task_scope('task-ex', workspace_access=SubagentWorkspaceAccess.EXCLUSIVE, workspace_dir='/workspace'):
        result = await tool.ainvoke({'script_path': 'test_form.py', 'artifact_path': '/workspace/out.png'})

    assert result['status'] == 'ok'
    assert result['artifact_ref'] == '/workspace/out.png'
    assert backend.calls[0][0] == 'cd /workspace && python3 /workspace/test_form.py'


async def test_run_playwright_fails_closed_on_workspace_mismatch() -> None:
    """Инструмент с другим workspace не выполняет команду под scope задачи."""
    backend = _FakeBrowserBackend()
    tool = _tool(backend)

    with task_scope('task-1', workspace_access='artifacts', workspace_dir='/other'):
        result = await tool.ainvoke({'script_path': 'test_form.py'})

    assert result['status'] == 'error'
    assert result['error_code'] == 'invalid_argument'
    assert backend.calls == []
