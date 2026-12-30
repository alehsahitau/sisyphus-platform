"""In-memory хранилище фоновых задач: идемпотентность, CAS, доставка и откат."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage import InMemoryConversationRepository, InMemorySubagentTaskRepository

from src.application.conversations.dto import ConversationRecord
from src.application.errors import IdempotencyConflictError, VersionConflictError
from src.application.subagent_tasks.dto import SubagentTaskView
from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
from src.domain.subagent_task import (
    SubagentCancelSource,
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
_TASK_A = '11111111-1111-4111-8111-111111111111'
_TASK_B = '22222222-2222-4222-8222-222222222222'


def _task(
    task_id: str = _TASK_A,
    *,
    user_id: str = 'user-a',
    parent_conversation_id: str = 'conv-parent',
    workspace_access: SubagentWorkspaceAccess = SubagentWorkspaceAccess.EXCLUSIVE,
    deadline_at: datetime | None = None,
) -> SubagentTask:
    """Активная задача первого поколения."""
    return SubagentTask(
        task_id=task_id,
        user_id=user_id,
        parent_conversation_id=parent_conversation_id,
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id=f'conv-task-{task_id}',
        agent_name='code_worker',
        title='Проверить сборку',
        workspace_access=workspace_access,
        deadline_at=deadline_at or (_NOW + timedelta(minutes=15)),
        created_at=_NOW,
        updated_at=_NOW,
    )


def _input(
    task_id: str = _TASK_A,
    *,
    generation: int = 1,
    instruction: str = 'Запусти тесты.',
    tool_call_id: str = 'call-1',
    source_run_id: str = 'run-parent',
) -> SubagentTaskInput:
    """Вход поколения задачи."""
    return SubagentTaskInput(
        task_id=task_id,
        generation=generation,
        instruction=instruction,
        source_run_id=source_run_id,
        source_tool_call_id=tool_call_id,
        created_at=_NOW,
    )


async def test_store_conforms_to_port_and_creates_idempotently() -> None:
    """Повтор ключа tool call возвращает ту же задачу; другая инструкция — конфликт."""
    store = InMemorySubagentTaskRepository()
    assert isinstance(store, SubagentTaskRepositoryPort)
    task = _task()
    first_input = _input()

    created, is_new = await store.create_with_input(task, first_input)
    repeated, repeated_new = await store.create_with_input(task, first_input)
    pair = await store.get_by_source_tool_call(source_run_id='run-parent', source_tool_call_id='call-1')

    assert is_new is True
    assert created.task_id == _TASK_A
    assert repeated_new is False
    assert repeated.task_id == _TASK_A
    assert pair is not None
    assert pair[0].task_id == _TASK_A
    assert pair[1].instruction == 'Запусти тесты.'
    with pytest.raises(IdempotencyConflictError, match='другой инструкцией'):
        await store.create_with_input(task, _input(instruction='Другая инструкция.'))


async def test_store_rejects_duplicate_task_and_hidden_conversation() -> None:
    """Дубли идентификатора задачи и скрытого разговора не создают вторую строку."""
    store = InMemorySubagentTaskRepository()
    await store.create_with_input(_task(), _input())
    with pytest.raises(IdempotencyConflictError, match='идентификатором'):
        await store.create_with_input(_task(), _input(tool_call_id='call-2'))
    duplicate_conversation = replace(
        _task(_TASK_B),
        task_conversation_id=f'conv-task-{_TASK_A}',
    )
    with pytest.raises(IdempotencyConflictError, match='Скрытый разговор'):
        await store.create_with_input(duplicate_conversation, _input(_TASK_B, tool_call_id='call-3'))
    with pytest.raises(ValueError, match='Вход не соответствует'):
        await store.create_with_input(_task(_TASK_B), _input(_TASK_A, tool_call_id='call-4'))


async def test_add_generation_is_atomic_idempotent_and_cas_guarded() -> None:
    """Новое поколение добавляется с входом вместе; устаревший CAS отклоняется."""
    store = InMemorySubagentTaskRepository()
    first = _task()
    await store.create_with_input(first, _input())
    updated = first.with_new_generation(updated_at=_NOW + timedelta(minutes=1))
    second_input = _input(generation=2, instruction='Уточни результат.', tool_call_id='call-2')

    stored, added = await store.add_generation(
        updated,
        second_input,
        expected_generation=1,
        expected_status=SubagentTaskStatus.ACTIVE,
    )
    repeated, repeated_added = await store.add_generation(
        updated,
        second_input,
        expected_generation=1,
        expected_status=SubagentTaskStatus.ACTIVE,
    )

    assert added is True
    assert stored.generation == 2
    assert repeated_added is False
    assert repeated.generation == 2
    assert [item.generation for item in await store.list_inputs(_TASK_A)] == [1, 2]
    with pytest.raises(VersionConflictError, match='изменилась'):
        await store.add_generation(
            replace(updated, generation=3),
            _input(generation=3, tool_call_id='call-3'),
            expected_generation=1,
            expected_status=SubagentTaskStatus.ACTIVE,
        )
    with pytest.raises(IdempotencyConflictError, match='другое поколение'):
        await store.add_generation(
            updated,
            _input(generation=2, instruction='Совсем другое.', tool_call_id='call-2'),
            expected_generation=1,
            expected_status=SubagentTaskStatus.ACTIVE,
        )


async def test_save_uses_generation_and_status_cas_against_terminal_overwrite() -> None:
    """Второй конкурентный терминал и запись поверх терминала отклоняются."""
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input())
    succeeded = task.with_status(
        SubagentTaskStatus.SUCCEEDED,
        finished_at=_NOW + timedelta(seconds=5),
        result_run_id='run-child',
    )
    stored = await store.save(succeeded, expected_generation=1, expected_status=SubagentTaskStatus.ACTIVE)
    assert stored.status is SubagentTaskStatus.SUCCEEDED

    cancelled = task.with_status(SubagentTaskStatus.CANCELLED, finished_at=_NOW + timedelta(seconds=6))
    with pytest.raises(VersionConflictError):
        await store.save(cancelled, expected_generation=1, expected_status=SubagentTaskStatus.ACTIVE)
    stored_after_race = await store.get(_TASK_A)
    assert stored_after_race is not None
    assert stored_after_race.status is SubagentTaskStatus.SUCCEEDED


async def test_bind_run_attaches_generation_and_lists_pending_dispatch() -> None:
    """Привязка запуска заполняет вход и current_run_id; повтор идемпотентен."""
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input())

    pending = await store.list_pending_dispatch()
    bound = await store.bind_run(task_id=_TASK_A, generation=1, run_id='run-child', now=_NOW)
    repeated = await store.bind_run(task_id=_TASK_A, generation=1, run_id='run-child', now=_NOW)
    pair = await store.get_by_run_id('run-child')

    assert [item.task_id for item in pending] == [_TASK_A]
    assert bound.current_run_id == 'run-child'
    assert repeated.current_run_id == 'run-child'
    assert await store.list_pending_dispatch() == ()
    assert pair is not None
    assert pair[0].task_id == _TASK_A
    assert pair[1].generation == 1
    assert pair[1].run_id == 'run-child'
    with pytest.raises(VersionConflictError, match='другому запуску'):
        await store.bind_run(task_id=_TASK_A, generation=1, run_id='run-other', now=_NOW)


async def test_acknowledge_deliveries_is_monotonic_and_scoped() -> None:
    """ACK растёт только вверх, не выше settled и только для владельца разговора."""
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input())
    settled = task.with_status(SubagentTaskStatus.SUCCEEDED, finished_at=_NOW + timedelta(seconds=5))
    await store.save(settled, expected_generation=1, expected_status=SubagentTaskStatus.ACTIVE)

    assert [item.task_id for item in await store.list_undelivered(parent_conversation_id='conv-parent')] == [_TASK_A]
    assert (
        await store.acknowledge_deliveries(
            user_id='user-b',
            parent_conversation_id='conv-parent',
            deliveries={_TASK_A: 1},
            now=_NOW,
        )
        == 0
    )
    assert (
        await store.acknowledge_deliveries(
            user_id='user-a',
            parent_conversation_id='conv-parent',
            deliveries={_TASK_A: 2},
            now=_NOW,
        )
        == 0
    )
    assert (
        await store.acknowledge_deliveries(
            user_id='user-a',
            parent_conversation_id='conv-parent',
            deliveries={_TASK_A: 1},
            now=_NOW,
        )
        == 1
    )
    assert (
        await store.acknowledge_deliveries(
            user_id='user-a',
            parent_conversation_id='conv-parent',
            deliveries={_TASK_A: 1},
            now=_NOW,
        )
        == 0
    )
    delivered = await store.get(_TASK_A)
    assert delivered is not None
    assert delivered.delivered_generation == 1
    assert await store.list_undelivered() == ()


async def test_queries_filter_owner_status_deadline_and_counts() -> None:
    """Карточки, активные/просроченные выборки и счётчики квот учитывают владельца."""
    store = InMemorySubagentTaskRepository()
    task = _task(deadline_at=_NOW - timedelta(minutes=1))
    await store.create_with_input(task, _input())
    view = SubagentTaskView.from_task(task)

    assert await store.get_for_user(user_id='user-a', task_id=_TASK_A) is not None
    assert await store.get_for_user(user_id='user-b', task_id=_TASK_A) is None
    assert await store.get_by_task_conversation_id('conv-task-' + _TASK_A) is not None
    assert [
        item.task_id
        for item in await store.list_for_conversation(
            user_id='user-a',
            parent_conversation_id='conv-parent',
        )
    ] == [_TASK_A]
    assert (
        await store.list_for_conversation(
            user_id='user-a',
            parent_conversation_id='conv-parent',
            status=SubagentTaskStatus.SUCCEEDED,
        )
        == ()
    )
    assert [item.task_id for item in await store.list_active()] == [_TASK_A]
    assert [item.task_id for item in await store.list_overdue(now=_NOW)] == [_TASK_A]
    assert await store.count_active_for_conversation('conv-parent') == 1
    assert await store.count_active_for_user('user-a') == 1
    assert await store.count_active_for_root_run('run-root') == 1
    assert await store.has_active_exclusive_writer('conv-parent') is True
    assert view.task_id == _TASK_A
    assert 'task_conversation_id' not in SubagentTaskView.__dataclass_fields__
    assert not hasattr(view, 'task_conversation_id')


async def test_deleted_conversation_tasks_keep_live_research_parent_and_cleanup_broken_links() -> None:
    """Живой research-родитель не удаляет задачу; отсутствующий/удалённый родитель и скрытый разговор — да."""
    conversations = InMemoryConversationRepository()

    async def seed(conversation_id: str, kind: str) -> None:
        await conversations.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id='user-a',
                thread_id=conversation_id,
                conversation_kind=kind,
                created_at=_NOW,
                updated_at=_NOW,
            ),
            now=_NOW,
        )

    await seed('conv-research', 'research')
    await seed('conv-research-hidden', 'subagent')
    await seed('conv-deleted-parent', 'chat')
    await seed('conv-deleted-hidden', 'subagent')
    await seed('conv-chat-hidden', 'chat')
    store = InMemorySubagentTaskRepository()
    store.attach_conversations(conversations)
    cases = {
        'task-live-research': ('conv-research', 'conv-research-hidden'),
        'task-missing-parent': ('conv-absent-parent', 'conv-research-hidden-2'),
        'task-missing-hidden': ('conv-research', 'conv-absent-hidden'),
        'task-wrong-hidden-kind': ('conv-research', 'conv-chat-hidden'),
    }
    for task_id, (parent_id, hidden_id) in cases.items():
        task = replace(
            _task(task_id),
            parent_conversation_id=parent_id,
            task_conversation_id=hidden_id,
        )
        await store.create_with_input(task, _input(task_id, tool_call_id=f'call-{task_id}'))
    deleted_parent_task = replace(
        _task('task-deleted-parent'),
        parent_conversation_id='conv-deleted-parent',
        task_conversation_id='conv-deleted-hidden',
    )
    await store.create_with_input(
        deleted_parent_task, _input('task-deleted-parent', tool_call_id='call-deleted-parent')
    )
    await conversations.delete(conversation_id='conv-deleted-parent', user_id='user-a', now=_NOW)

    deleted = {item.task_id for item in await store.list_deleted_conversation_tasks(limit=100)}

    assert deleted == {
        'task-missing-parent',
        'task-missing-hidden',
        'task-wrong-hidden-kind',
        'task-deleted-parent',
    }


async def _create_then_fail(store: InMemorySubagentTaskRepository) -> None:
    """Создать строку и упасть внутри транзакции."""
    async with store.transaction():
        await store.create_with_input(_task(), _input())
        raise RuntimeError('boom')


async def test_transaction_rolls_back_created_rows() -> None:
    """Исключение внутри transaction() возвращает хранилище к снимку."""
    store = InMemorySubagentTaskRepository()

    with pytest.raises(RuntimeError, match='boom'):
        await _create_then_fail(store)

    assert await store.get(_TASK_A) is None
    assert await store.list_inputs(_TASK_A) == ()


async def test_cancel_and_generation_helpers_keep_store_contract() -> None:
    """Доменные методы перехода сохраняются через save с ожидаемым статусом."""
    store = InMemorySubagentTaskRepository()
    task = _task()
    await store.create_with_input(task, _input())
    cancelled = task.with_cancel_requested(
        source=SubagentCancelSource.USER,
        requested_at=_NOW + timedelta(seconds=1),
    )
    saved = await store.save(cancelled, expected_generation=1, expected_status=SubagentTaskStatus.ACTIVE)

    assert saved.cancel_source is SubagentCancelSource.USER
    assert saved.cancel_requested_at == _NOW + timedelta(seconds=1)
