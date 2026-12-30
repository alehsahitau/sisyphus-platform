"""Sandbox-инструменты data_analyst: task-scope, path guard и runner."""

from __future__ import annotations

import base64
import json
import os
import shlex
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.bootstrap.tools.data_tools import _RUNNER_SCRIPT, build_data_analyst_tools
from src.domain.subagent_task import SubagentWorkspaceAccess
from src.infrastructure.sandbox.task_scope import TaskScopeError, task_scope

if TYPE_CHECKING:
    from pathlib import Path

_RESULT_MARKER = '__SISYPHUS_DATA_RESULT__'


class _FakeDataBackend:
    """Фейковый sandbox backend с markdown-ответом data-runner-а."""

    def __init__(self, payload: dict[str, Any] | None = None, *, exit_code: int = 0) -> None:
        self.payload = payload or {
            'ok': True,
            'data': {'path': '/workspace/iris.csv', 'rows': 150, 'columns': []},
            'error_code': '',
            'message': '',
        }
        self.exit_code = exit_code
        self.calls: list[tuple[str, int | None]] = []

    def execute(self, command: str, *, timeout: int | None = None) -> SimpleNamespace:
        self.calls.append((command, timeout))
        if self.exit_code != 0:
            return SimpleNamespace(output='VFS fallback: execute disabled', exit_code=self.exit_code)
        return SimpleNamespace(
            output='pandas noise\n' + _RESULT_MARKER + json.dumps(self.payload),
            exit_code=0,
        )


def _tools(backend: _FakeDataBackend, *, workspace_dir: str = '/workspace') -> dict[str, Any]:
    return {
        tool.name: tool
        for tool in build_data_analyst_tools(
            backend=backend,
            workspace_dir=workspace_dir,
            timeout_sec=17,
        )
    }


def _command_parts(command: str) -> tuple[str, dict[str, Any]]:
    tokens = shlex.split(command)
    if tokens[0] == 'mkdir':
        assert tokens[1] == '-p'
        assert tokens[3] == '&&'
        assert tokens[4] == 'cd'
        assert tokens[6] == '&&'
        cwd = tokens[5]
    else:
        assert tokens[0] == 'cd'
        assert tokens[2] == '&&'
        cwd = tokens[1]
    payload = json.loads(base64.b64decode(tokens[-1]).decode('utf-8'))
    return cwd, payload


async def test_data_tools_outside_scope_keep_workspace_contract() -> None:
    """Вне task-scope пути идут в общий /workspace как раньше."""
    backend = _FakeDataBackend()
    tools = _tools(backend)

    result = await tools['inspect_dataset'].ainvoke({'path': 'iris.csv', 'sample_rows': 3})

    assert result['status'] == 'ok'
    assert result['provenance']['trust_level'] == 'untrusted_data'
    command, payload = _command_parts(backend.calls[0][0])
    assert command == '/workspace'
    assert payload['workspace'] == '/workspace'
    assert payload['write_root'] == '/workspace'
    assert payload['args']['path'] == '/workspace/iris.csv'


async def test_data_tools_artifacts_scope_runs_in_task_root_and_isolates_output() -> None:
    """Аналитик читает /workspace родителя, а результат пишет в tasks/{task_id}."""
    backend = _FakeDataBackend({'ok': True, 'data': {'rows_plotted': 3}, 'error_code': '', 'message': ''})
    tools = _tools(backend)

    with task_scope(
        'task-1',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        workspace_dir='/workspace',
    ):
        result = await tools['render_chart'].ainvoke(
            {
                'path': '/workspace/shared/iris.csv',
                'output': 'chart.png',
                'chart_type': 'bar',
                'x': 'Name',
                'y': 'PetalLength',
            }
        )

    assert result['status'] == 'ok'
    assert result['artifact_ref'] == '/workspace/tasks/task-1/chart.png'
    command, payload = _command_parts(backend.calls[0][0])
    assert command == '/workspace/tasks/task-1'
    assert payload['workspace'] == '/workspace'
    assert payload['write_root'] == '/workspace/tasks/task-1'
    assert payload['args']['path'] == '/workspace/shared/iris.csv'
    assert payload['args']['output'] == '/workspace/tasks/task-1/chart.png'


async def test_data_tools_artifacts_scope_rejects_writes_outside_task_root_and_traversal() -> None:
    """Запись в общий workspace, `..` и абсолютный путь вне корня отклоняются до sandbox."""
    backend = _FakeDataBackend()
    tools = _tools(backend)

    with task_scope('task-1', workspace_access='artifacts', workspace_dir='/workspace'):
        outside_write = await tools['export_table'].ainvoke(
            {'path': '/workspace/data.csv', 'output': '/workspace/out.csv'}
        )
        traversal = await tools['inspect_dataset'].ainvoke({'path': '../secret.csv'})
        absolute = await tools['query_dataset'].ainvoke({'path': '/etc/passwd', 'sql': 'SELECT * FROM dataset'})
        nested_traversal = await tools['export_table'].ainvoke(
            {
                'path': '/workspace/data.csv',
                'output': '/workspace/tasks/task-1/../task-2/out.csv',
            }
        )

    for result in (outside_write, traversal, absolute, nested_traversal):
        assert result['status'] == 'error'
        assert result['error_code'] == 'invalid_argument'
        assert '/workspace' not in result['message']
    assert backend.calls == []


async def test_data_tools_none_and_exclusive_workspace_access_modes() -> None:
    """none запрещает запись, exclusive разрешает запись в общий /workspace."""
    readonly_backend = _FakeDataBackend()
    readonly_tools = _tools(readonly_backend)
    exclusive_backend = _FakeDataBackend()
    exclusive_tools = _tools(exclusive_backend)

    with task_scope('task-none', workspace_access=SubagentWorkspaceAccess.NONE, workspace_dir='/workspace'):
        denied = await readonly_tools['render_chart'].ainvoke(
            {'path': '/workspace/data.csv', 'output': 'chart.png', 'chart_type': 'bar', 'x': 'a', 'y': 'b'}
        )
    with task_scope('task-exclusive', workspace_access=SubagentWorkspaceAccess.EXCLUSIVE, workspace_dir='/workspace'):
        allowed = await exclusive_tools['export_table'].ainvoke(
            {'path': '/workspace/data.csv', 'output': '/workspace/shared/out.csv'}
        )

    assert denied['status'] == 'error'
    assert denied['error_code'] == 'invalid_argument'
    assert readonly_backend.calls == []
    assert allowed['status'] == 'ok'
    command, payload = _command_parts(exclusive_backend.calls[0][0])
    assert command == '/workspace'
    assert payload['write_root'] == '/workspace'
    assert payload['args']['output'] == '/workspace/shared/out.csv'


async def test_data_tools_fail_closed_on_workspace_mismatch_and_empty_task_id() -> None:
    """Несовпадающий workspace инструмента и пустой task_id не запускают runner."""
    backend = _FakeDataBackend()
    tools = _tools(backend, workspace_dir='/workspace')

    with task_scope('task-1', workspace_access='artifacts', workspace_dir='/other'):
        mismatch = await tools['inspect_dataset'].ainvoke({'path': 'data.csv'})

    assert mismatch['status'] == 'error'
    assert mismatch['error_code'] == 'invalid_argument'
    assert backend.calls == []
    with pytest.raises(TaskScopeError):
        task_scope('', workspace_access='artifacts')


def _run_runner(tmp_path: Path, op: str, args: dict[str, Any], *, write_root: str) -> dict[str, Any]:
    workspace = tmp_path / 'workspace'
    payload = {
        'op': op,
        'args': args,
        'workspace': str(workspace),
        'write_root': write_root,
    }
    encoded = base64.b64encode(json.dumps(payload).encode('utf-8')).decode('ascii')
    completed = subprocess.run(  # noqa: S603 - фиксированный runner-скрипт в тесте
        [sys.executable, '-c', _RUNNER_SCRIPT, encoded],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=True,
    )
    marker_at = completed.stdout.rfind(_RESULT_MARKER)
    assert marker_at >= 0, completed.stdout + completed.stderr
    decoded: dict[str, Any] = json.loads(completed.stdout[marker_at + len(_RESULT_MARKER) :].splitlines()[0])
    return decoded


def _make_directory_link(link: Path, target: Path) -> None:
    if os.name == 'nt':
        import _winapi  # noqa: PLC0415 - Windows-специфичный junction

        _winapi.CreateJunction(str(target), str(link))
        return
    link.symlink_to(target, target_is_directory=True)


def test_data_runner_blocks_symlink_escape_for_reads_and_writes(tmp_path: Path) -> None:
    """Runner проверяет реальный путь: symlink/junction за корень отклоняется."""
    workspace = tmp_path / 'workspace'
    task_root = workspace / 'tasks' / 'task-1'
    task_root.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.csv').write_text('secret', encoding='utf-8')
    (task_root / 'input.csv').write_text('a,b\n1,2\n', encoding='utf-8')
    _make_directory_link(task_root / 'linkdir', outside)

    read_escape = _run_runner(
        tmp_path,
        'query',
        {'path': 'tasks/task-1/linkdir/secret.csv', 'sql': 'SELECT * FROM dataset'},
        write_root=str(task_root),
    )
    write_escape = _run_runner(
        tmp_path,
        'export',
        {
            'path': 'tasks/task-1/input.csv',
            'output': 'linkdir/out.csv',
        },
        write_root=str(task_root),
    )
    traversal = _run_runner(
        tmp_path,
        'inspect',
        {'path': '../outside/secret.csv'},
        write_root=str(task_root),
    )

    for result in (read_escape, write_escape, traversal):
        assert result['ok'] is False
        assert result['error_code'] == 'invalid_argument'
        assert 'secret.csv' not in str(result)
    assert 'разрешённого каталога' in read_escape['message']
    assert 'разрешённого каталога' in write_escape['message']
    assert not (outside / 'out.csv').exists()
