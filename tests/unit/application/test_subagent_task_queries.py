"""Owner-scoped запросы фоновых задач: статусы, результат, файлы и границы."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tests.support.storage import InMemoryConversationRepository
from tests.support.storage.subagent_tasks_store import InMemorySubagentTaskRepository

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.errors import NotFoundError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.application.subagent_tasks.cancel import CancelSubagentTaskUseCase
from src.application.subagent_tasks.dto import CancelSubagentTaskCommand
from src.application.subagent_tasks.queries import GetSubagentTaskQuery, ListSubagentTasksQuery
from src.domain.subagent_task import (
    SubagentCancelSource,
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _task(
    *,
    task_id: str = 'task-1',
    status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE,
    current_run_id: str | None = 'run-active',
    result_run_id: str | None = None,
    delivered_generation: int = 0,
) -> SubagentTask:
    return SubagentTask(
        task_id=task_id,
        user_id='user-a',
        parent_conversation_id='conv-1',
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id=f'hidden-{task_id}',
        agent_name='data_analyst',
        title='Сводка',
        workspace_access=SubagentWorkspaceAccess.ARTIFACTS,
        deadline_at=_NOW,
        status=status,
        generation=1,
        settled_generation=0 if status is SubagentTaskStatus.ACTIVE else 1,
        delivered_generation=delivered_generation,
        current_run_id=current_run_id,
        result_run_id=result_run_id,
        created_at=_NOW,
        updated_at=_NOW,
        finished_at=None if status is SubagentTaskStatus.ACTIVE else _NOW,
    )


def _input(task: SubagentTask) -> SubagentTaskInput:
    return SubagentTaskInput(
        task_id=task.task_id,
        generation=task.generation,
        instruction='Инструкция',
        source_run_id=task.parent_run_id,
        source_tool_call_id='call-1',
        run_id=task.current_run_id,
        created_at=_NOW,
    )


class _Runs:
    """Хранилище запусков с фиксированным статусом."""

    def __init__(self, status: RunStatus = RunStatus.RUNNING) -> None:
        self._status = status

    async def get(self, run_id: str) -> RunRecord | None:
        return RunRecord(
            run_id=run_id,
            conversation_id='hidden-task-1',
            thread_id='hidden-task-1',
            user_id='user-a',
            agent_id='subagent.data_analyst',
            status=self._status,
            created_at=_NOW,
            updated_at=_NOW,
        )


async def test_get_query_reports_running_status_for_active_task() -> None:
    """Активная задача с running-запуском получает `public_status=running`."""
    # Arrange
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input(task))
    conversations = InMemoryConversationRepository()
    query = GetSubagentTaskQuery(
        subagent_tasks=store, conversations=conversations, runs=cast('Any', _Runs(RunStatus.RUNNING))
    )

    # Act
    view = await query.execute(user_id='user-a', task_id='task-1')

    # Assert
    assert view.public_status == 'running'
    assert view.result_undelivered is False


async def test_get_query_returns_safe_result_flags_excerpt_and_caveat() -> None:
    """Терминальная задача отдаёт флаги результата, выдержку и оговорку без скрытых id."""
    # Arrange
    store = InMemorySubagentTaskRepository()
    task = _task(
        status=SubagentTaskStatus.SUCCEEDED,
        current_run_id='run-result',
        result_run_id='run-result',
        delivered_generation=0,
    )
    await store.create_with_input(task, _input(task))
    conversations = InMemoryConversationRepository()
    await conversations.upsert(
        ConversationRecord(
            conversation_id='hidden-task-1',
            user_id='user-a',
            thread_id='hidden-task-1',
            conversation_kind='subagent',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await conversations.append(
        MessageRecord(
            conversation_id='hidden-task-1',
            message_id='m-result',
            run_id='run-result',
            role='assistant',
            content='Готовый результат',
            caveat='Оговорка',
            seq=1,
            created_at=_NOW,
        ),
        now=_NOW,
    )
    query = GetSubagentTaskQuery(subagent_tasks=store, conversations=conversations)

    # Act
    view = await query.execute(user_id='user-a', task_id='task-1')

    # Assert
    assert view.public_status == 'success'
    assert view.result_excerpt == 'Готовый результат'
    assert view.caveat == 'Оговорка'
    assert view.has_result is True
    assert view.result_undelivered is True
    assert not hasattr(view, 'task_conversation_id')
    assert not hasattr(view, 'result_run_id')


async def test_failed_and_expired_tasks_have_no_openable_result() -> None:
    """`failed`/`expired` не обещают результат: карточка показывает ошибку, исход доставляем."""
    # Arrange
    conversations = InMemoryConversationRepository()
    # Act / Assert по каждому терминальному отказу.
    for status, expected_public in (
        (SubagentTaskStatus.FAILED, 'error'),
        (SubagentTaskStatus.EXPIRED, 'timeout'),
    ):
        store = InMemorySubagentTaskRepository()
        task = _task(
            task_id=f'task-{status.value}',
            status=status,
            current_run_id='run-failed',
            result_run_id=None,
            delivered_generation=0,
        )
        await store.create_with_input(task, _input(task))
        view = await GetSubagentTaskQuery(subagent_tasks=store, conversations=conversations).execute(
            user_id='user-a',
            task_id=task.task_id,
        )

        assert view.public_status == expected_public
        assert view.has_result is False
        assert view.result_excerpt == ''
        assert view.caveat == ''
        assert view.result_undelivered is True


async def test_list_query_reports_owner_status_without_result_text() -> None:
    """Список owner-scoped, содержит статус запуска и не читает результат."""
    # Arrange
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input(task))
    query = ListSubagentTasksQuery(subagent_tasks=store, runs=cast('Any', _Runs(RunStatus.RUNNING)))

    # Act
    own = await query.execute(user_id='user-a', parent_conversation_id='conv-1')
    foreign = await query.execute(user_id='user-b', parent_conversation_id='conv-1')

    # Assert
    assert [item.task_id for item in own] == ['task-1']
    assert own[0].public_status == 'running'
    assert foreign == ()


async def test_cancel_command_rejects_wrong_conversation_without_mutation() -> None:
    """Отмена с чужим conversation_id не раскрывает задачу и ничего не меняет."""
    # Arrange
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input(task))
    use_case = CancelSubagentTaskUseCase(
        unit_of_work=cast('Any', None),
        subagent_tasks=store,
        cancel_run=cast('Any', None),
        settle=cast('Any', None),
    )

    # Act
    with pytest.raises(NotFoundError):
        await use_case.execute(
            CancelSubagentTaskCommand(
                actor_user_id='user-a',
                task_id='task-1',
                source=SubagentCancelSource.USER,
                parent_conversation_id='conv-other',
            )
        )

    # Assert
    stored = await store.get('task-1')
    assert stored == task
