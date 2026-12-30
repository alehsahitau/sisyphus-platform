"""Workspace-привязка фоновых задач: parent scope, guard записи и fail-closed sandbox."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    ReadResult,
    WriteResult,
)
from deepagents.backends.sandbox import BaseSandbox
from langchain_core.messages import AIMessage, AIMessageChunk

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.registry import AgentRegistry
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.shared.dto import RunRequest
from src.application.shared.ports import ResumeRequest
from src.domain.subagent_task import (
    SubagentTask,
    SubagentTaskInput,
    SubagentWorkspaceAccess,
)
from src.infrastructure.agent_runtime import RegistryRunExecutor
from src.infrastructure.agent_runtime.task_workspace import SubagentTaskRepositoryScopeResolver
from src.infrastructure.sandbox import (
    SandboxUnavailableError,
    SandboxWorkspaceBackend,
    WorkspaceKey,
    current_workspace,
    current_workspace_write_guard,
    task_scope,
    workspace_scope,
)
from src.infrastructure.sandbox.task_scope import current_task_scope
from src.infrastructure.sandbox.workspace_guard import (
    READ_CHANGING_CAVEAT,
    InMemoryWorkspaceWriteGuard,
)
from tests.support.storage.subagent_tasks_store import InMemorySubagentTaskRepository

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.domain.subagent_task import SubagentTask as SubagentTaskType


class _MemorySandbox(BaseSandbox):
    """Мини-песочница в памяти для проверки routing и task scope."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []

    @property
    def id(self) -> str:
        return 'mem-sandbox'

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        del timeout
        self.commands.append(command)
        return ExecuteResponse(output=f'ran:{command}', exit_code=0)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        for path, content in files:
            self.files[path] = content
        return [FileUploadResponse(path=path) for path, _ in files]

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return [FileDownloadResponse(path=path, content=self.files.get(path)) for path in paths]

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        del offset, limit
        content = self.files.get(file_path)
        if content is None:
            return ReadResult(error='file_not_found')
        return ReadResult(file_data={'content': content.decode('utf-8'), 'encoding': 'utf-8'})

    def write(self, file_path: str, content: str) -> WriteResult:
        self.files[file_path] = content.encode('utf-8')
        return WriteResult(path=file_path)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        del old_string, new_string, replace_all
        return EditResult(path=file_path, occurrences=1)

    def delete(self, file_path: str) -> DeleteResult:
        self.files.pop(file_path, None)
        return DeleteResult(path=file_path)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return self.read(file_path, offset, limit)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return self.write(file_path, content)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return self.upload_files(files)


class _ProviderStub:
    name = 'stub'

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.backend = _MemorySandbox()
        self.keys: list[WorkspaceKey] = []

    def probe(self) -> None:
        if self.fail:
            raise SandboxUnavailableError('down')

    def ensure(self, key: WorkspaceKey) -> _MemorySandbox:
        self.keys.append(key)
        if self.fail:
            raise SandboxUnavailableError('down')
        return self.backend

    def remove(self, key: WorkspaceKey) -> bool:
        del key
        return True

    def remove_user(self, user_id: str) -> int:
        del user_id
        return 0


class _ProbeHandle:
    """Handle, запоминающий workspace/task scope во время исполнения графа."""

    def __init__(
        self,
        *,
        chunks: list[Any] | None = None,
        error: BaseException | None = None,
        on_stream: Callable[[], Any] | None = None,
    ) -> None:
        self._chunks = chunks or [('values', {'messages': [AIMessage(content='Готово')]})]
        self._error = error
        self._on_stream = on_stream
        self.observed: list[tuple[Any, Any]] = []
        self.astream_called = False
        self.kwargs: dict[str, Any] = {}
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.recursion_limit = 25
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None
        self.interrupt_on: dict[str, bool] = {}

    async def astream(self, prompt: str, **kwargs: Any) -> Any:
        self.astream_called = True
        self.kwargs = {'prompt': prompt, **kwargs}
        self.observed.append((current_workspace(), current_task_scope()))
        if self._on_stream is not None:
            self._on_stream()
        if self._error is not None:
            raise self._error
        for chunk in self._chunks:
            yield chunk


class _ResumeGraph:
    def __init__(self, handle: _ResumeHandle) -> None:
        self._handle = handle
        self.calls = 0

    async def astream(self, command: Any, **kwargs: Any) -> Any:
        del command, kwargs
        self._handle.resume_called = True
        self.calls += 1
        self._handle.observed.append((current_workspace(), current_task_scope()))
        if self._handle.error is not None:
            raise self._handle.error
        for chunk in self._handle.chunks:
            yield chunk


class _ResumeHandle:
    def __init__(
        self,
        *,
        error: BaseException | None = None,
        chunks: list[Any] | None = None,
    ) -> None:
        self.error = error
        self.chunks = chunks or [('values', {'messages': [AIMessage(content='Готово после паузы')]})]
        self.observed: list[tuple[Any, Any]] = []
        self.resume_called = False
        self.graph = _ResumeGraph(self)
        self.name = 'subagent.data_analyst'
        self.recursion_limit = 25
        self.base_metadata: dict[str, Any] = {}
        self.base_tags: tuple[str, ...] = ()
        self.provider = 'ollama'
        self.model_name = 'qwen3:8b'
        self.max_total_tokens: int | None = None
        self.max_wall_clock_sec: float | None = None
        self.max_cost_usd: float | None = None
        self.interrupt_on: dict[str, bool] = {}


def _executor(handle: Any, **kwargs: Any) -> RegistryRunExecutor:
    """Собрать исполнитель с подменённым резолвером handle."""

    async def _resolve(_name: str) -> Any:
        return handle

    return RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve, **kwargs)


def _task(
    *,
    task_id: str = 'task-1',
    parent_conversation_id: str = 'conv-parent',
    task_conversation_id: str = 'conv-child',
    run_id: str = 'run-child',
    user_id: str = 'user-1',
    access: SubagentWorkspaceAccess = SubagentWorkspaceAccess.ARTIFACTS,
) -> tuple[SubagentTask, SubagentTaskInput]:
    task = SubagentTask(
        task_id=task_id,
        user_id=user_id,
        parent_conversation_id=parent_conversation_id,
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id=task_conversation_id,
        agent_name='data_analyst',
        title='Посчитать выручку',
        workspace_access=access,
        deadline_at=datetime.now(UTC) + timedelta(minutes=10),
        current_run_id=run_id,
    )
    task_input = SubagentTaskInput(
        task_id=task_id,
        generation=1,
        instruction='Посчитай выручку.',
        source_run_id='run-parent',
        source_tool_call_id=f'call-{task_id}',
        run_id=run_id,
    )
    return task, task_input


async def _seed_task(
    repo: InMemorySubagentTaskRepository,
    *,
    task_id: str = 'task-1',
    parent_conversation_id: str = 'conv-parent',
    task_conversation_id: str = 'conv-child',
    run_id: str = 'run-child',
    user_id: str = 'user-1',
    access: SubagentWorkspaceAccess = SubagentWorkspaceAccess.ARTIFACTS,
) -> SubagentTaskType:
    task, task_input = _task(
        task_id=task_id,
        parent_conversation_id=parent_conversation_id,
        task_conversation_id=task_conversation_id,
        run_id=run_id,
        user_id=user_id,
        access=access,
    )
    stored, _ = await repo.create_with_input(task, task_input)
    return stored


def _subagent_request(
    *,
    task_conversation_id: str = 'conv-child',
    run_id: str = 'run-child',
    user_id: str = 'user-1',
) -> RunRequest:
    return RunRequest(
        agent_id='subagent.data_analyst',
        prompt='Посчитай выручку.',
        user_id=user_id,
        conversation_id=task_conversation_id,
        thread_id=task_conversation_id,
        run_id=run_id,
        execution_class='subagent',
    )


def _subagent_resume_request(
    *,
    task_conversation_id: str = 'conv-child',
    run_id: str = 'run-child',
    user_id: str = 'user-1',
) -> ResumeRequest:
    return ResumeRequest(
        run_id=run_id,
        agent_id='subagent.data_analyst',
        user_id=user_id,
        thread_id=task_conversation_id,
        conversation_id=task_conversation_id,
        decisions=({'type': 'approve'},),
        execution_class='subagent',
    )


def _terminal(events: list[RuntimeEvent]) -> RuntimeEvent:
    return next(event for event in events if event.kind is EventKind.RUN_TERMINAL)


async def test_stream_binds_parent_workspace_and_task_scope_for_subagent() -> None:
    """Дочерний запуск получает workspace родителя и scope задачи, а не скрытый разговор."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, access=SubagentWorkspaceAccess.ARTIFACTS)
    handle = _ProbeHandle()
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    workspace, scope = handle.observed[0]
    assert workspace is not None
    assert workspace.conversation_id == 'conv-parent'
    assert scope is not None
    assert (scope.task_id, scope.conversation_id) == ('task-1', 'conv-parent')
    assert scope.access is SubagentWorkspaceAccess.ARTIFACTS
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value
    assert current_workspace() is None
    assert current_task_scope() is None


@pytest.mark.parametrize(
    'access',
    [SubagentWorkspaceAccess.NONE, SubagentWorkspaceAccess.ARTIFACTS, SubagentWorkspaceAccess.EXCLUSIVE],
)
async def test_stream_binds_task_scope_access_modes(access: SubagentWorkspaceAccess) -> None:
    """Scope задачи отражает правило workspace_access из строки задачи."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, access=access)
    handle = _ProbeHandle()
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    _workspace, scope = handle.observed[0]
    assert scope is not None
    assert scope.access is access
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value


async def test_stream_uses_fake_scope_resolver_port_arguments() -> None:
    """Порт резолвера получает run_id, скрытый разговор и владельца."""
    task, task_input = _task()
    del task_input

    class _FakeResolver:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str]] = []

        async def resolve_task(
            self,
            *,
            run_id: str,
            task_conversation_id: str,
            user_id: str,
        ) -> SubagentTask:
            self.calls.append((run_id, task_conversation_id, user_id))
            return task

    resolver = _FakeResolver()
    handle = _ProbeHandle()
    executor = _executor(handle, task_scope_resolver=resolver)

    events = [event async for event in executor.stream(_subagent_request())]

    assert resolver.calls == [('run-child', 'conv-child', 'user-1')]
    workspace, scope = handle.observed[0]
    assert workspace is not None
    assert workspace.conversation_id == 'conv-parent'
    assert scope is not None
    assert scope.task_id == 'task-1'
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value


async def test_stream_fails_closed_without_task_for_subagent() -> None:
    """Запуск subagent без задачи не подменяет родительский scope скрытым."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    handle = _ProbeHandle()
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert terminal.payload['error']['code'] == 'sandbox_unavailable'
    assert terminal.payload['error']['details'] == {'reason': 'task_not_found'}
    assert handle.astream_called is False


async def test_stream_fails_closed_without_resolver_for_subagent() -> None:
    """Без резолвера subagent-запуск отклоняется, а не исполняется в скрытом workspace."""
    # Arrange
    handle = _ProbeHandle()
    executor = _executor(handle)

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert terminal.payload['error']['code'] == 'sandbox_unavailable'
    assert terminal.payload['error']['details'] == {'reason': 'resolver_unavailable'}
    assert handle.astream_called is False


async def test_subagent_resolver_failure_is_fail_closed() -> None:
    """Сбой резолвера для subagent не превращается в тихий запуск со своим scope."""

    class _BrokenResolver:
        async def resolve_task(self, *, run_id: str, task_conversation_id: str, user_id: str) -> None:
            del run_id, task_conversation_id, user_id
            raise RuntimeError('db down')

    handle = _ProbeHandle()
    executor = _executor(handle, task_scope_resolver=_BrokenResolver())

    events = [event async for event in executor.stream(_subagent_request())]

    assert _terminal(events).payload['error']['code'] == 'sandbox_unavailable'
    assert handle.astream_called is False


async def test_ordinary_and_non_subagent_task_runs_keep_expected_scope() -> None:
    """Обычный запуск сохраняет своё workspace, а запуск с найденной задачей — scope задачи."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, task_id='task-1', run_id='run-with-task')
    resolver = SubagentTaskRepositoryScopeResolver(tasks=repo)

    plain_handle = _ProbeHandle()
    plain_executor = _executor(plain_handle, task_scope_resolver=resolver)
    task_handle = _ProbeHandle()
    task_executor = _executor(task_handle, task_scope_resolver=resolver)
    plain_request = RunRequest(
        agent_id='assistant',
        prompt='Привет',
        user_id='user-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        execution_class='interactive',
    )
    task_request = RunRequest(
        agent_id='assistant',
        prompt='Продолжи',
        user_id='user-1',
        conversation_id='conv-child',
        thread_id='conv-child',
        run_id='run-with-task',
        execution_class='interactive',
    )

    # Act
    plain_events = [event async for event in plain_executor.stream(plain_request)]
    task_events = [event async for event in task_executor.stream(task_request)]

    # Assert
    plain_workspace, plain_scope = plain_handle.observed[0]
    assert plain_workspace is not None
    assert plain_workspace.conversation_id == 'conv-1'
    assert plain_scope is None
    task_workspace, task_binding = task_handle.observed[0]
    assert task_workspace is not None
    assert task_workspace.conversation_id == 'conv-parent'
    assert task_binding is not None
    assert task_binding.task_id == 'task-1'
    assert _terminal(plain_events).payload['status'] == RunStatus.COMPLETED.value
    assert _terminal(task_events).payload['status'] == RunStatus.COMPLETED.value


async def test_resume_binds_parent_workspace_and_task_scope() -> None:
    """Resume дочернего запуска получает те же parent workspace и task scope."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, access=SubagentWorkspaceAccess.ARTIFACTS)
    handle = _ResumeHandle()
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.resume(_subagent_resume_request())]

    # Assert
    workspace, scope = handle.observed[0]
    assert workspace is not None
    assert workspace.conversation_id == 'conv-parent'
    assert scope is not None
    assert scope.task_id == 'task-1'
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value
    assert current_task_scope() is None


async def test_resume_fails_closed_without_task_for_subagent() -> None:
    """Resume subagent без задачи отклоняется до запуска графа."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    handle = _ResumeHandle()
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.resume(_subagent_resume_request())]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert terminal.payload['error']['code'] == 'sandbox_unavailable'
    assert handle.resume_called is False


async def test_exclusive_second_writer_gets_workspace_busy_from_guard() -> None:
    """Второй эксклюзивный писатель того же разговора получает `workspace_busy`."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(
        repo,
        task_id='task-2',
        task_conversation_id='conv-child-2',
        run_id='run-child-2',
        access=SubagentWorkspaceAccess.EXCLUSIVE,
    )
    guard = InMemoryWorkspaceWriteGuard()
    assert guard.try_acquire_exclusive('conv-parent', 'task-1')
    handle = _ProbeHandle()
    executor = _executor(
        handle,
        task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo),
        workspace_write_guard=guard,
    )

    # Act
    events = [
        event
        async for event in executor.stream(_subagent_request(task_conversation_id='conv-child-2', run_id='run-child-2'))
    ]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert terminal.payload['error']['code'] == 'workspace_busy'
    assert handle.astream_called is False

    # After the holder releases, the same task acquires the write lease.
    guard.release_exclusive('conv-parent', 'task-1')
    events_after = [
        event
        async for event in executor.stream(_subagent_request(task_conversation_id='conv-child-2', run_id='run-child-2'))
    ]
    assert _terminal(events_after).payload['status'] == RunStatus.COMPLETED.value
    assert guard.active_exclusive_writer('conv-parent') is None


async def test_exclusive_second_writer_is_rejected_by_repository_port() -> None:
    """Активная эксклюзивная задача в хранилище блокирует второй запуск до графа."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(
        repo,
        task_id='task-1',
        task_conversation_id='conv-child-1',
        run_id='run-child-1',
        access=SubagentWorkspaceAccess.EXCLUSIVE,
    )
    await _seed_task(
        repo,
        task_id='task-2',
        task_conversation_id='conv-child-2',
        run_id='run-child-2',
        access=SubagentWorkspaceAccess.EXCLUSIVE,
    )
    handle = _ProbeHandle()
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [
        event
        async for event in executor.stream(_subagent_request(task_conversation_id='conv-child-2', run_id='run-child-2'))
    ]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['error']['code'] == 'workspace_busy'
    assert handle.astream_called is False


async def test_routing_parent_write_busy_and_read_caveat_with_guard() -> None:
    """Родитель не пишет при эксклюзивном воркере; чтение получает пометку."""
    # Arrange
    provider = _ProviderStub()
    provider.backend.files['/workspace/shared.txt'] = b'data'
    guard = InMemoryWorkspaceWriteGuard()
    assert guard.try_acquire_exclusive('conv-parent', 'task-1')
    routing = SandboxWorkspaceBackend(provider, write_guard=guard)

    # Act
    with workspace_scope('conv-parent', 'user-1'):
        write = routing.write('/workspace/shared.txt', 'changed')
        edit = routing.edit('/workspace/shared.txt', 'data', 'changed')
        delete = routing.delete('/workspace/shared.txt')
        upload = routing.upload_files([('/workspace/other.txt', b'x')])
        executed = routing.execute('echo bad')
        read = routing.read('/workspace/shared.txt')

    # Assert
    assert write.error is not None
    assert 'workspace_busy' in write.error
    assert edit.error is not None
    assert 'workspace_busy' in edit.error
    assert delete.error is not None
    assert 'workspace_busy' in delete.error
    assert upload == [FileUploadResponse(path='/workspace/other.txt', error='workspace_busy')]
    assert executed.exit_code == 1
    assert 'workspace_busy' in executed.output
    assert provider.backend.files == {'/workspace/shared.txt': b'data'}
    assert read.error is None
    assert read.file_data is not None
    assert 'data' in read.file_data['content']
    assert READ_CHANGING_CAVEAT in read.file_data['content']

    # Другой разговор и собственная задача писателя не блокируются.
    with workspace_scope('conv-other', 'user-1'):
        assert routing.write('/workspace/shared.txt', 'other').error is None
    with (
        workspace_scope('conv-parent', 'user-1'),
        task_scope('task-1', workspace_access='exclusive', conversation_id='conv-parent'),
    ):
        assert routing.write('/workspace/shared.txt', 'task').error is None


async def test_async_routing_parent_write_busy_and_read_caveat() -> None:
    """Асинхронные файловые операции родителя применяют тот же guard."""
    provider = _ProviderStub()
    provider.backend.files['/workspace/shared.txt'] = b'data'
    guard = InMemoryWorkspaceWriteGuard()
    assert guard.try_acquire_exclusive('conv-parent', 'task-1')
    routing = SandboxWorkspaceBackend(provider, write_guard=guard)

    with workspace_scope('conv-parent', 'user-1'):
        write = await routing.awrite('/workspace/shared.txt', 'changed')
        upload = await routing.aupload_files([('/workspace/other.txt', b'x')])
        read = await routing.aread('/workspace/shared.txt')

    assert write.error is not None
    assert 'workspace_busy' in write.error
    assert upload[0].error == 'workspace_busy'
    assert read.file_data is not None
    assert READ_CHANGING_CAVEAT in read.file_data['content']
    assert provider.backend.files == {'/workspace/shared.txt': b'data'}


async def test_parent_run_binds_write_guard_from_task_repository() -> None:
    """Родительский запуск видит активного эксклюзивного писателя из хранилища задач."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(
        repo,
        task_id='task-exclusive',
        task_conversation_id='conv-child',
        run_id='run-child',
        access=SubagentWorkspaceAccess.EXCLUSIVE,
    )
    provider = _ProviderStub()
    provider.backend.files['/workspace/shared.txt'] = b'data'
    routing = SandboxWorkspaceBackend(provider)
    results: dict[str, Any] = {}

    def _call_tools() -> None:
        results['write'] = routing.write('/workspace/shared.txt', 'changed')
        results['read'] = routing.read('/workspace/shared.txt')
        results['guard'] = current_workspace_write_guard()

    handle = _ProbeHandle(on_stream=_call_tools)
    executor = _executor(
        handle,
        task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo),
    )
    request = RunRequest(
        agent_id='assistant',
        prompt='Проверь',
        user_id='user-1',
        conversation_id='conv-parent',
        thread_id='conv-parent',
        execution_class='interactive',
    )

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    assert results['guard'] is not None
    assert results['write'].error is not None
    assert 'workspace_busy' in results['write'].error
    assert results['read'].file_data is not None
    assert READ_CHANGING_CAVEAT in results['read'].file_data['content']
    assert provider.backend.files == {'/workspace/shared.txt': b'data'}
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value


async def test_subagent_backend_scope_allows_only_task_writes_or_exclusive_workspace() -> None:
    """Backend применяет scope задачи: artifacts пишет в task root, none не пишет."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, task_id='task-1', access=SubagentWorkspaceAccess.ARTIFACTS)
    provider = _ProviderStub()
    provider.backend.files['/workspace/input.csv'] = b'1,2'
    routing = SandboxWorkspaceBackend(provider)
    results: dict[str, Any] = {}

    def _call_tools() -> None:
        results['shared'] = routing.write('/workspace/shared.txt', 'nope')
        results['task'] = routing.write('/workspace/tasks/task-1/out.txt', 'ok')
        results['read'] = routing.read('/workspace/input.csv')

    handle = _ProbeHandle(on_stream=_call_tools)
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    assert results['shared'].error is not None
    assert results['task'].error is None
    assert provider.backend.files['/workspace/tasks/task-1/out.txt'] == b'ok'
    assert results['read'].error is None
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value


async def test_task_bound_run_degraded_terminal_keeps_final_text_and_scope() -> None:
    """Degraded-статус дочернего запуска сохраняет финальный текст и привязку задачи."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, task_id='task-1', access=SubagentWorkspaceAccess.ARTIFACTS)
    handle = _ProbeHandle(
        on_stream=lambda: mark_degraded('token_budget'),
        chunks=[
            ('messages', (AIMessageChunk(content='Частичный ответ'), {})),
            ('values', {'messages': [AIMessage(content='Частичный ответ')]}),
        ],
    )
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['status'] == RunStatus.DEGRADED.value
    assert terminal.payload['degraded_reason'] == 'token_budget'
    final_event = next(event for event in events if event.kind is EventKind.MESSAGE_FINAL)
    assert final_event.payload['text'] == 'Частичный ответ'
    _workspace, scope = handle.observed[0]
    assert scope is not None
    assert scope.task_id == 'task-1'


async def test_sandbox_unavailable_fails_subagent_without_vfs_fallback() -> None:
    """Недоступный sandbox даёт failed/sandbox_unavailable, а не пустой VFS."""
    # Arrange
    repo = InMemorySubagentTaskRepository()
    await _seed_task(repo, task_id='task-1', access=SubagentWorkspaceAccess.ARTIFACTS)
    provider = _ProviderStub(fail=True)
    routing = SandboxWorkspaceBackend(provider, fallback_enabled=True)

    def _call_tools() -> None:
        routing.read('/workspace/input.csv')

    handle = _ProbeHandle(on_stream=_call_tools)
    executor = _executor(handle, task_scope_resolver=SubagentTaskRepositoryScopeResolver(tasks=repo))

    # Act
    events = [event async for event in executor.stream(_subagent_request())]

    # Assert
    terminal = _terminal(events)
    assert terminal.payload['status'] == RunStatus.FAILED.value
    assert terminal.payload['error']['code'] == 'sandbox_unavailable'
    assert [key.conversation_id for key in provider.keys] == ['conv-parent']
    assert routing._degraded == set()


async def test_ordinary_run_sandbox_failure_keeps_vfs_fallback() -> None:
    """Обычный запуск без task scope сохраняет прежний VFS fallback."""
    # Arrange
    provider = _ProviderStub(fail=True)
    routing = SandboxWorkspaceBackend(provider, fallback_enabled=True)
    results: dict[str, Any] = {}

    def _call_tools() -> None:
        results['execute'] = routing.execute('pwd')
        results['degraded'] = set(routing._degraded)

    handle = _ProbeHandle(
        on_stream=_call_tools,
        chunks=[
            ('messages', (AIMessageChunk(content='Гото'), {})),
            ('values', {'messages': [AIMessage(content='Готово')]}),
        ],
    )
    executor = _executor(handle)
    request = RunRequest(
        agent_id='assistant',
        prompt='Проверь',
        user_id='user-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        execution_class='interactive',
    )

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    assert _terminal(events).payload['status'] == RunStatus.COMPLETED.value
    assert results['degraded'] == {'conv-1'}
    assert results['execute'].exit_code == 1
    assert 'VFS' in results['execute'].output
