"""SQL-контракт PostgresSubagentTaskRepository на fake pool без живой БД."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest

from src.application.errors import IdempotencyConflictError, VersionConflictError
from src.domain.subagent_task import (
    SubagentCancelSource,
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)
from src.infrastructure.persistence.subagent_tasks.postgres import PostgresSubagentTaskRepository

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
_TASK_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
_TASK_UUID = UUID(_TASK_ID)
_INPUT_RUN_ID = 'run-child-1'


class _Txn:
    async def __aenter__(self) -> _Txn:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Cursor:
    def __init__(self, conn: _Conn, row_factory: Any = None) -> None:
        del row_factory
        self._conn = conn
        self._rows: list[Any] = []
        self._index = 0

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self._conn._pool.queries.append((' '.join(sql.split()), params))
        self._rows = self._conn._pool.next_rows()
        self._index = 0

    async def fetchone(self) -> Any:
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    async def fetchall(self) -> list[Any]:
        rows = self._rows[self._index :]
        self._index = len(self._rows)
        return rows


class _Conn:
    def __init__(self, pool: _Pool) -> None:
        self._pool = pool

    async def __aenter__(self) -> _Conn:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Txn:
        return _Txn()

    def cursor(self, row_factory: Any = None) -> _Cursor:
        return _Cursor(self, row_factory)


class _Pool:
    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.queries: list[tuple[str, Any]] = []

    def next_rows(self) -> list[Any]:
        value = self._responses.pop(0) if self._responses else []
        if value is None:
            return []
        if isinstance(value, dict):
            return [value]
        return list(value)

    @asynccontextmanager
    async def connection(self) -> AsyncGenerator[_Conn]:
        yield _Conn(self)


def _task(
    *,
    status: SubagentTaskStatus = SubagentTaskStatus.ACTIVE,
    generation: int = 1,
    settled_generation: int = 0,
    delivered_generation: int = 0,
    finished_at: datetime | None = None,
) -> SubagentTask:
    return SubagentTask(
        task_id=_TASK_ID,
        user_id='user-a',
        parent_conversation_id='conv-parent',
        parent_run_id='run-parent',
        root_run_id='run-root',
        task_conversation_id='conv-task',
        agent_name='code_worker',
        title='Проверить сборку',
        workspace_access=SubagentWorkspaceAccess.EXCLUSIVE,
        deadline_at=_NOW + timedelta(minutes=15),
        status=status,
        generation=generation,
        settled_generation=settled_generation,
        delivered_generation=delivered_generation,
        created_at=_NOW,
        updated_at=_NOW,
        finished_at=finished_at,
    )


def _task_row(task: SubagentTask, **overrides: object) -> dict[str, Any]:
    row: dict[str, Any] = {
        'task_id': task.task_id,
        'user_id': task.user_id,
        'parent_conversation_id': task.parent_conversation_id,
        'parent_run_id': task.parent_run_id,
        'root_run_id': task.root_run_id,
        'goal_id': task.goal_id,
        'task_conversation_id': task.task_conversation_id,
        'agent_name': task.agent_name,
        'title': task.title,
        'workspace_access': task.workspace_access.value,
        'status': task.status.value,
        'generation': task.generation,
        'settled_generation': task.settled_generation,
        'delivered_generation': task.delivered_generation,
        'current_run_id': task.current_run_id,
        'result_run_id': task.result_run_id,
        'error_code': task.error_code,
        'cancel_requested_at': task.cancel_requested_at,
        'cancel_source': task.cancel_source.value if task.cancel_source else None,
        'wake_run_id': task.wake_run_id,
        'wake_attempts': task.wake_attempts,
        'wake_after': task.wake_after,
        'deadline_at': task.deadline_at,
        'created_at': task.created_at,
        'updated_at': task.updated_at,
        'finished_at': task.finished_at,
    }
    row.update(overrides)
    return row


def _input(task_id: str = _TASK_ID, *, generation: int = 1, instruction: str = 'Запусти тесты.') -> SubagentTaskInput:
    return SubagentTaskInput(
        task_id=task_id,
        generation=generation,
        instruction=instruction,
        source_run_id='run-parent',
        source_tool_call_id=f'call-{generation}',
        created_at=_NOW,
    )


def _input_row(item: SubagentTaskInput, *, run_id: str | None = None) -> dict[str, Any]:
    return {
        'task_id': item.task_id,
        'generation': item.generation,
        'instruction': item.instruction,
        'source_run_id': item.source_run_id,
        'source_tool_call_id': item.source_tool_call_id,
        'run_id': run_id if run_id is not None else item.run_id,
        'created_at': item.created_at,
    }


async def test_create_with_input_inserts_atomically_and_replays_by_source_key() -> None:
    """Создание пишет задачу и вход; повтор ключа возвращает существующую задачу."""
    task = _task()
    item = _input()
    pool = _Pool(None, _task_row(task), _input_row(item), _input_row(item), _task_row(task))
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    created, is_new = await repo.create_with_input(task, item)
    repeated, repeated_new = await repo.create_with_input(task, item)

    assert is_new is True
    assert repeated_new is False
    assert created.task_id == _TASK_ID
    assert repeated.task_id == _TASK_ID
    assert 'INSERT INTO app.subagent_tasks' in pool.queries[1][0]
    assert 'INSERT INTO app.subagent_task_inputs' in pool.queries[2][0]
    assert 'WHERE source_run_id = %s AND source_tool_call_id = %s' in pool.queries[3][0]
    assert 'WHERE task_id = %s' in pool.queries[4][0]
    with pytest.raises(IdempotencyConflictError, match='другой инструкцией'):
        await PostgresSubagentTaskRepository(
            pool=_Pool(_input_row(item)),  # ty: ignore[invalid-argument-type]
        ).create_with_input(task, _input(instruction='Другая инструкция.'))


async def test_create_with_input_race_falls_back_to_existing_pair() -> None:
    """Гонка на уникальном ключе откатывает вставку и возвращает существующую задачу."""
    task = _task()
    item = _input()
    pool = _Pool(None, _task_row(task), None, _input_row(item), _task_row(task))
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    stored, created = await repo.create_with_input(task, item)

    assert created is False
    assert stored.task_id == _TASK_ID
    assert sum('INSERT INTO app.subagent_task_inputs' in sql for sql, _ in pool.queries) == 1


async def test_add_generation_updates_with_expected_generation_and_status() -> None:
    """Поколение вставляется до CAS-обновления задачи; устаревший CAS — конфликт."""
    first = _task()
    updated = first.with_new_generation(updated_at=_NOW + timedelta(minutes=1))
    item = _input(generation=2, instruction='Уточни результат.')
    pool = _Pool(None, _input_row(item), _task_row(updated, generation=2, updated_at=updated.updated_at))
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    stored, added = await repo.add_generation(
        updated,
        item,
        expected_generation=1,
        expected_status=SubagentTaskStatus.ACTIVE,
    )

    assert added is True
    assert stored.generation == 2
    update_sql, update_params = pool.queries[2]
    assert 'UPDATE app.subagent_tasks' in update_sql
    assert 'WHERE task_id = %s AND generation = %s AND status = %s' in update_sql
    assert update_params[-3:] == (_TASK_UUID, 1, 'active')
    with pytest.raises(VersionConflictError):
        await PostgresSubagentTaskRepository(
            pool=_Pool(None, _input_row(item), None),  # ty: ignore[invalid-argument-type]
        ).add_generation(
            updated,
            item,
            expected_generation=1,
            expected_status=SubagentTaskStatus.ACTIVE,
        )


async def test_add_generation_replays_existing_input_and_rejects_conflict() -> None:
    """Повтор ключа tool call идемпотентен; другая инструкция — конфликт."""
    updated = _task().with_new_generation()
    existing_item = _input(generation=2, instruction='Уточни результат.')
    replay = PostgresSubagentTaskRepository(
        pool=_Pool(_input_row(existing_item), _task_row(updated, generation=2)),  # ty: ignore[invalid-argument-type]
    )
    stored, added = await replay.add_generation(
        updated,
        existing_item,
        expected_generation=1,
        expected_status=SubagentTaskStatus.ACTIVE,
    )
    assert added is False
    assert stored.generation == 2

    conflict = PostgresSubagentTaskRepository(
        pool=_Pool(_input_row(existing_item)),  # ty: ignore[invalid-argument-type]
    )
    with pytest.raises(IdempotencyConflictError, match='другое поколение'):
        await conflict.add_generation(
            updated,
            _input(generation=2, instruction='Совсем другое.'),
            expected_generation=1,
            expected_status=SubagentTaskStatus.ACTIVE,
        )


async def test_save_and_bind_run_use_cas_and_atomic_run_binding() -> None:
    """save проверяет поколение/статус; bind_run пишет вход и current_run_id вместе."""
    active = _task()
    settled = active.with_status(
        SubagentTaskStatus.SUCCEEDED,
        finished_at=_NOW + timedelta(seconds=5),
        result_run_id=_INPUT_RUN_ID,
        updated_at=_NOW + timedelta(seconds=5),
    )
    bind_task = active.with_cancel_requested(
        source=SubagentCancelSource.USER,
        requested_at=_NOW,
    )
    pool = _Pool(
        _task_row(settled),
        {'run_id': _INPUT_RUN_ID},
        _task_row(bind_task, current_run_id=_INPUT_RUN_ID),
    )
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    saved = await repo.save(settled, expected_generation=1, expected_status=SubagentTaskStatus.ACTIVE)
    bound = await repo.bind_run(
        task_id=_TASK_ID,
        generation=1,
        run_id=_INPUT_RUN_ID,
        now=_NOW,
    )

    save_sql, save_params = pool.queries[0]
    assert saved.status is SubagentTaskStatus.SUCCEEDED
    assert 'WHERE task_id = %s AND generation = %s AND status = %s' in save_sql
    assert save_params[-3:] == (_TASK_UUID, 1, 'active')
    bind_input_sql, bind_input_params = pool.queries[1]
    assert 'UPDATE app.subagent_task_inputs' in bind_input_sql
    assert '(run_id IS NULL OR run_id = %s)' in bind_input_sql
    assert bind_input_params == (_INPUT_RUN_ID, _TASK_UUID, 1, _INPUT_RUN_ID)
    bind_task_sql, bind_task_params = pool.queries[2]
    assert 'SET current_run_id = %s, updated_at = %s' in bind_task_sql
    assert bind_task_params == (_INPUT_RUN_ID, _NOW, _TASK_UUID, 1)
    assert bound.current_run_id == _INPUT_RUN_ID

    with pytest.raises(VersionConflictError):
        await PostgresSubagentTaskRepository(pool=_Pool(None)).save(  # ty: ignore[invalid-argument-type]
            settled,
            expected_generation=1,
            expected_status=SubagentTaskStatus.ACTIVE,
        )


async def test_acknowledge_deliveries_uses_greatest_and_owner_filters() -> None:
    """ACK обновляет только своё поколение владельца разговора и не откатывает отметку."""
    pool = _Pool({'task_id': _TASK_ID})
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    updated = await repo.acknowledge_deliveries(
        user_id='user-a',
        parent_conversation_id='conv-parent',
        deliveries={'not-a-uuid': 1, _TASK_ID: 2},
        now=_NOW,
    )

    assert updated == 1
    sql, params = pool.queries[0]
    assert 'GREATEST(delivered_generation, %s)' in sql
    assert 'user_id = %s' in sql
    assert 'parent_conversation_id = %s' in sql
    assert 'settled_generation >= %s' in sql
    assert 'delivered_generation < %s' in sql
    assert params == (2, _NOW, _TASK_UUID, 'user-a', 'conv-parent', 2, 2)
    assert (
        await PostgresSubagentTaskRepository(pool=_Pool()).acknowledge_deliveries(  # ty: ignore[invalid-argument-type]
            user_id='user-a',
            parent_conversation_id='conv-parent',
            deliveries={},
            now=_NOW,
        )
        == 0
    )


async def test_reads_sweeps_and_counts_filter_scope_and_status() -> None:
    """Выборки и счётчики адресуют владельца, разговор, срок и недоставленный исход."""
    task = _task()
    pool = _Pool(
        _task_row(task),
        _task_row(task),
        _task_row(task),
        [_task_row(task)],
        [_task_row(task)],
        [_task_row(task)],
        [_task_row(task)],
        [_task_row(task)],
        {'n': 2},
        {'n': 3},
        {'n': 1},
        {'present': True},
    )
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    assert await repo.get(_TASK_ID) is not None
    assert await repo.get_for_user(user_id='user-a', task_id=_TASK_ID) is not None
    assert await repo.get_by_task_conversation_id('conv-task') is not None
    assert (
        len(
            await repo.list_for_conversation(
                user_id='user-a',
                parent_conversation_id='conv-parent',
                status=SubagentTaskStatus.ACTIVE,
                limit=5,
            )
        )
        == 1
    )
    assert len(await repo.list_active(limit=5)) == 1
    assert len(await repo.list_overdue(now=_NOW, limit=5)) == 1
    assert len(await repo.list_pending_dispatch(limit=5)) == 1
    assert len(await repo.list_undelivered(parent_conversation_id='conv-parent', limit=5)) == 1
    assert await repo.count_active_for_conversation('conv-parent') == 2
    assert await repo.count_active_for_user('user-a') == 3
    assert await repo.count_active_for_root_run('run-root') == 1
    assert await repo.has_active_exclusive_writer('conv-parent') is True

    assert 'WHERE user_id = %s AND task_id = %s' in pool.queries[1][0]
    conversation_sql, conversation_params = pool.queries[3]
    assert 'AND status = %s' in conversation_sql
    assert conversation_params == ('user-a', 'conv-parent', 'active', 5)
    assert "status = 'active' AND deadline_at <= %s" in pool.queries[5][0]
    dispatch_sql = pool.queries[6][0]
    assert 'i.generation = app.subagent_tasks.generation' in dispatch_sql
    assert 'i.run_id IS NULL' in dispatch_sql
    undelivered_sql, undelivered_params = pool.queries[7]
    assert 'delivered_generation < settled_generation' in undelivered_sql
    assert undelivered_params == ('conv-parent', 5)
    assert "workspace_access = 'exclusive'" in pool.queries[11][0]


async def test_new_reads_use_skip_locked_goal_scope_and_cleanup_contract() -> None:  # noqa: PLR0915 - линейный SQL-сценарий
    """Новые выборки sweep/wake/цели строят ожидаемый SQL и параметры."""
    task = _task()
    item = _input()
    pool = _Pool(
        _input_row(item),
        [_task_row(task)],
        {'n': 1},
        [_task_row(task)],
        [_task_row(task)],
        [_task_row(task)],
        [_task_row(task)],
        [_task_row(task)],
        {'task_id': _TASK_ID},
    )
    repo = PostgresSubagentTaskRepository(pool=pool)  # ty: ignore[invalid-argument-type]

    input_row = await repo.get_input(_TASK_ID, 1)
    by_goal = await repo.list_active_for_goal('goal-1', limit=5)
    goal_count = await repo.count_active_for_goal('goal-1')
    by_root = await repo.list_active_for_root_run('run-root', limit=5)
    for_wake = await repo.select_undelivered_for_update(
        user_id='user-a',
        parent_conversation_id='conv-parent',
        limit=5,
    )
    for_sweep = await repo.list_active_for_sweep(limit=5)
    undelivered_sweep = await repo.list_undelivered_for_sweep(limit=5)
    deleted = await repo.list_deleted_conversation_tasks(limit=5)
    removed = await repo.delete_task(_TASK_ID)
    invalid_removed = await repo.delete_task('not-a-uuid')

    assert input_row is not None
    assert input_row.instruction == 'Запусти тесты.'
    assert len(by_goal) == 1
    assert len(by_root) == 1
    assert len(for_wake) == 1
    assert len(for_sweep) == 1
    assert len(undelivered_sweep) == 1
    assert len(deleted) == 1
    assert goal_count == 1
    assert removed is True
    assert invalid_removed is False

    get_input_sql, get_input_params = pool.queries[0]
    assert 'FROM app.subagent_task_inputs' in get_input_sql
    assert 'WHERE task_id = %s AND generation = %s' in get_input_sql
    assert get_input_params == (_TASK_UUID, 1)
    goal_sql, goal_params = pool.queries[1]
    assert "WHERE goal_id = %s AND status = 'active'" in goal_sql
    assert goal_params == ('goal-1', 5)
    assert 'count(*) AS n' in pool.queries[2][0]
    root_sql, root_params = pool.queries[3]
    assert 'WHERE root_run_id = %s AND status = %s' not in root_sql
    assert "WHERE root_run_id = %s AND status = 'active'" in root_sql
    assert root_params == ('run-root', 5)
    wake_sql, wake_params = pool.queries[4]
    assert 'FOR UPDATE SKIP LOCKED' in wake_sql
    assert 'user_id = %s' in wake_sql
    assert 'parent_conversation_id = %s' in wake_sql
    assert wake_params == ('user-a', 'conv-parent', 5)
    active_sweep_sql, active_sweep_params = pool.queries[5]
    assert 'FOR UPDATE SKIP LOCKED' in active_sweep_sql
    assert active_sweep_params == (5,)
    undelivered_sweep_sql, _ = pool.queries[6]
    assert 'FOR UPDATE SKIP LOCKED' in undelivered_sweep_sql
    deleted_sql, deleted_params = pool.queries[7]
    assert 'FROM app.subagent_tasks AS t' in deleted_sql
    assert 'c.conversation_id = t.parent_conversation_id' in deleted_sql
    assert 'c.conversation_id = t.task_conversation_id' in deleted_sql
    assert deleted_sql.count('c.deleted_at IS NULL') == 2
    assert "conversation_kind = 'chat'" not in deleted_sql
    assert "conversation_kind = 'subagent'" in deleted_sql
    assert 'FOR UPDATE OF t SKIP LOCKED' in deleted_sql
    assert deleted_params == (5,)
    delete_sql, delete_params = pool.queries[8]
    assert 'DELETE FROM app.subagent_tasks WHERE task_id = %s' in delete_sql
    assert delete_params == (_TASK_UUID,)
