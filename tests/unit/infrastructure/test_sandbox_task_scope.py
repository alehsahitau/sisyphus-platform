"""Task-scope sandbox: изоляция путей аналитиков и fail-closed проверки."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from src.domain.subagent_task import SubagentTask, SubagentWorkspaceAccess
from src.infrastructure.sandbox.task_scope import (
    TaskScope,
    TaskScopeError,
    bind_task_scope,
    current_task_scope,
    task_scope,
)


def _task(*, workspace_access: SubagentWorkspaceAccess = SubagentWorkspaceAccess.ARTIFACTS) -> SubagentTask:
    return SubagentTask(
        task_id='task-1',
        user_id='user-1',
        parent_conversation_id='conv-parent',
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id='conv-task',
        agent_name='data_analyst',
        title='Посчитать выручку',
        workspace_access=workspace_access,
        deadline_at=datetime.now(UTC) + timedelta(minutes=10),
    )


def test_artifacts_scope_reads_workspace_and_writes_only_to_task_root() -> None:
    """Аналитик читает workspace родителя, а пишет только в tasks/{task_id}."""
    scope = TaskScope(task_id='task-1', workspace_access=SubagentWorkspaceAccess.ARTIFACTS)

    assert scope.task_root == '/workspace/tasks/task-1'
    assert scope.working_dir == '/workspace/tasks/task-1'
    assert scope.read_roots == ('/workspace',)
    assert scope.write_roots == ('/workspace/tasks/task-1',)
    assert scope.resolve('data.csv') == '/workspace/tasks/task-1/data.csv'
    assert scope.resolve('/workspace/shared/data.csv') == '/workspace/shared/data.csv'
    assert scope.resolve('chart.png', for_write=True) == '/workspace/tasks/task-1/chart.png'
    assert scope.resolve('/workspace/tasks/task-1/out.csv', for_write=True) == '/workspace/tasks/task-1/out.csv'
    assert scope.resolve('', allow_empty=True) == ''


def test_artifacts_scope_rejects_traversal_absolute_and_backslash_paths() -> None:
    """Выход за корень, абсолютный путь и `..` отклоняются без эха пути."""
    scope = TaskScope(task_id='task-1', workspace_access='artifacts')

    for raw in ('../secret.csv', 'sub/../secret.csv', '..\\secret.csv', '/etc/passwd'):
        with pytest.raises(TaskScopeError) as read_error:
            scope.resolve(raw)
        assert 'secret' not in str(read_error.value)
        assert '/etc' not in str(read_error.value)
    for raw in ('../out.csv', '/workspace/out.csv', '/workspace/tasks/task-1/../task-2/out.csv'):
        with pytest.raises(TaskScopeError):
            scope.resolve(raw, for_write=True)
    with pytest.raises(TaskScopeError):
        scope.resolve('bad\x00name.csv')
    with pytest.raises(TaskScopeError):
        scope.resolve('')


@pytest.mark.parametrize(
    'raw',
    [
        '/a/../b',
        '/workspace/../etc/passwd',
        '/workspace/tasks/task-1/../task-2/out.csv',
        'a//../b',
        'a/./../b',
        'a/..',
        'a/../b',
        'a/..\\b',
        'a\\..\\b',
        '/workspace\\..\\etc',
        '/workspace/%2e%2e/etc/passwd',
        '%2e%2e/secret.csv',
        '%2E%2E%2Fsecret.csv',
        '%252e%252e%252fsecret.csv',
        '%25252e%25252e%25252fsecret.csv',
        '%2e%2e%5csecret.csv',
        '%2fetc/passwd',
        'a%2fb',
        '//etc/passwd',
        '/etc/passwd',
        '/workspace2/file.csv',
        '/workspace/../workspace/file.csv',
        'a\x00b',
        'a\nb',
    ],
)
def test_resolve_rejects_traversal_encoded_variants_and_paths_outside_root(raw: str) -> None:
    """Любой обход корня — включая кодированные и смешанные разделители — отклоняется."""
    scope = TaskScope(task_id='task-1', workspace_access='artifacts')

    with pytest.raises(TaskScopeError) as error:
        scope.resolve(raw)

    assert '/etc' not in str(error.value)
    assert 'secret' not in str(error.value)


def test_encoded_dot_segments_are_rejected_even_though_sandbox_path_is_not_url_decoded() -> None:
    """`%2e%2e` не разделитель POSIX-пути, но отклоняется fail-closed до двойного декодирования."""
    scope = TaskScope(task_id='task-1', workspace_access='artifacts')

    with pytest.raises(TaskScopeError):
        scope.resolve('%2e%2e/out.csv', for_write=True)
    with pytest.raises(TaskScopeError):
        scope.resolve('tasks/%252e%252e/out.csv', for_write=True)
    with pytest.raises(TaskScopeError):
        scope.resolve('tasks/%25252e%25252e/out.csv', for_write=True)
    # Обычные percent-последовательности без dot/separator-обхода остаются именем файла.
    assert scope.resolve('report%20final.txt', for_write=True) == '/workspace/tasks/task-1/report%20final.txt'


def test_resolve_normalizes_safe_dot_and_repeated_separators_within_root() -> None:
    """Внутри разрешённого корня `.` и повторные `/` нормализуются, а не считаются обходом."""
    scope = TaskScope(task_id='task-1', workspace_access='artifacts')

    assert scope.resolve('/workspace/a//b/./c.csv') == '/workspace/a/b/c.csv'
    assert scope.resolve('reports/./out.csv', for_write=True) == '/workspace/tasks/task-1/reports/out.csv'
    assert scope.resolve('a/.../b.csv', for_write=True) == '/workspace/tasks/task-1/a/.../b.csv'


def test_workspace_root_rejects_encoded_and_mixed_traversal() -> None:
    """Корень песочницы проходит ту же проверку кодированных и смешанных обходов."""
    for bad_root in (
        '/workspace/../etc',
        '/workspace/%2e%2e/etc',
        '/workspace/%252e%252e/etc',
        '/workspace\\..\\etc',
        '/workspace/a//../b',
    ):
        with pytest.raises(TaskScopeError):
            TaskScope(task_id='task-1', workspace_dir=bad_root)


def test_workspace_access_modes_control_write_roots() -> None:
    """none — только чтение, exclusive — запись во весь workspace."""
    readonly = TaskScope(task_id='task-none', workspace_access=SubagentWorkspaceAccess.NONE)
    exclusive = TaskScope(task_id='task-exclusive', workspace_access=SubagentWorkspaceAccess.EXCLUSIVE)

    assert readonly.write_roots == ()
    assert readonly.working_dir == '/workspace'
    assert readonly.resolve('/workspace/input.csv') == '/workspace/input.csv'
    with pytest.raises(TaskScopeError, match='запрещена'):
        readonly.resolve('out.csv', for_write=True)

    assert exclusive.write_roots == ('/workspace',)
    assert exclusive.working_dir == '/workspace'
    assert exclusive.resolve('out.csv', for_write=True) == '/workspace/out.csv'
    assert exclusive.resolve('/workspace/any/out.csv', for_write=True) == '/workspace/any/out.csv'


def test_task_scope_fails_closed_on_empty_or_unsafe_task_id_and_root() -> None:
    """Пустой/небезопасный task_id и невалидный корень не создают scope."""
    for bad_id in ('', '   ', 'task/../../x', '../task', 'task id', '.', '..', 'a\\b'):
        with pytest.raises(TaskScopeError):
            TaskScope(task_id=bad_id, workspace_access='artifacts')
        with pytest.raises(TaskScopeError):
            task_scope(bad_id, workspace_access='artifacts')
    for bad_root in ('relative', '/', '/workspace/../etc', '//'):
        with pytest.raises(TaskScopeError):
            TaskScope(task_id='task-1', workspace_dir=bad_root)


async def test_task_scope_context_is_restored_and_propagates_across_await() -> None:
    """Вложенный scope восстанавливает внешний, а после выхода контекста нет."""
    assert current_task_scope() is None
    outer = TaskScope(task_id='outer', workspace_access='artifacts')
    inner = TaskScope(task_id='inner', workspace_access='none')
    with bind_task_scope(outer):
        assert current_task_scope() is outer
        with task_scope(inner):
            assert current_task_scope() is inner
        assert current_task_scope() is outer
        await asyncio.sleep(0)
        assert current_task_scope() is outer
    assert current_task_scope() is None


def test_task_scope_from_task_uses_parent_conversation_and_forbids_fallback() -> None:
    """Scope из строки задачи привязан к разговору родителя и не разрешает VFS."""
    task = _task(workspace_access=SubagentWorkspaceAccess.ARTIFACTS)

    scope = TaskScope.from_task(task, workspace_dir='/workspace')

    assert scope.task_id == 'task-1'
    assert scope.conversation_id == 'conv-parent'
    assert scope.workspace_access is SubagentWorkspaceAccess.ARTIFACTS
    assert scope.allow_vfs_fallback is False
    assert scope.resolve('report.png', for_write=True) == '/workspace/tasks/task-1/report.png'
