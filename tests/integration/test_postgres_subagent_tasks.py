"""PostgreSQL: миграция 357, хранилище задач саб-агентов и новый вид уведомления."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.errors import IdempotencyConflictError, VersionConflictError
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind
from src.domain.subagent_task import (
    SubagentTask,
    SubagentTaskInput,
    SubagentTaskStatus,
    SubagentWorkspaceAccess,
)
from src.infrastructure.persistence import (
    PostgresNotificationRepository,
    PostgresSubagentTaskRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что миграция 357 применена."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT to_regclass('app.subagent_tasks') IS NOT NULL "
            "AND to_regclass('app.subagent_task_inputs') IS NOT NULL AS ok"
        )
        row = await cur.fetchone()
        return bool(row and row['ok'])


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
            "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
            (user_id, f'{user_id}-login'),
        )


async def _seed_conversation(
    pool: AsyncConnectionPool[Any],
    *,
    conversation_id: str,
    user_id: str,
    conversation_kind: str,
    deleted_at: datetime | None = None,
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.conversations '
            '(conversation_id, user_id, thread_id, title, conversation_kind, created_at, updated_at, deleted_at) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (conversation_id) DO NOTHING',
            (conversation_id, user_id, conversation_id, conversation_id, conversation_kind, _NOW, _NOW, deleted_at),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.notifications WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.subagent_tasks WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def _task(
    task_id: str,
    *,
    user_id: str,
    parent_conversation_id: str,
    task_conversation_id: str,
    parent_run_id: str,
    root_run_id: str,
) -> SubagentTask:
    return SubagentTask(
        task_id=task_id,
        user_id=user_id,
        parent_conversation_id=parent_conversation_id,
        parent_run_id=parent_run_id,
        root_run_id=root_run_id,
        task_conversation_id=task_conversation_id,
        agent_name='code_worker',
        title='Проверить сборку',
        workspace_access=SubagentWorkspaceAccess.EXCLUSIVE,
        deadline_at=_NOW + timedelta(minutes=15),
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_postgres_subagent_task_lifecycle_and_notification(  # noqa: PLR0915 - линейный интеграционный сценарий
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Создание, поколения, CAS, доставка, owner-scope и CHECK уведомления работают на БД."""
    user_a = run_namespace.user('a')
    user_b = run_namespace.user('b')
    parent_conv = run_namespace.conversation('parent')
    hidden_conv = run_namespace.conversation('hidden')
    foreign_parent = run_namespace.conversation('foreign-parent')
    foreign_hidden = run_namespace.conversation('foreign-hidden')
    task_id = str(uuid4())
    parent_run = run_namespace.run('parent')
    root_run = run_namespace.run('root')
    run_child_1 = run_namespace.run('child-1')
    run_child_2 = run_namespace.run('child-2')
    notification_id = run_namespace.name('subagent-notification')

    async def _scenario() -> dict[str, Any] | None:  # noqa: PLR0915 - линейный сценарий порта
        pool = await pg_pool_factory(max_size=4)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            await _seed_conversation(pool, conversation_id=parent_conv, user_id=user_a, conversation_kind='chat')
            await _seed_conversation(pool, conversation_id=hidden_conv, user_id=user_a, conversation_kind='subagent')
            await _seed_conversation(
                pool,
                conversation_id=foreign_parent,
                user_id=user_b,
                conversation_kind='chat',
            )
            await _seed_conversation(
                pool,
                conversation_id=foreign_hidden,
                user_id=user_b,
                conversation_kind='subagent',
            )
            repo = PostgresSubagentTaskRepository(pool=pool)
            task = _task(
                task_id,
                user_id=user_a,
                parent_conversation_id=parent_conv,
                task_conversation_id=hidden_conv,
                parent_run_id=parent_run,
                root_run_id=root_run,
            )
            first_input = SubagentTaskInput(
                task_id=task_id,
                generation=1,
                instruction='Запусти тесты.',
                source_run_id=parent_run,
                source_tool_call_id='call-1',
                created_at=_NOW,
            )
            created, is_new = await repo.create_with_input(task, first_input)
            repeated, repeated_new = await repo.create_with_input(task, first_input)
            conflict = False
            try:
                await repo.create_with_input(
                    task,
                    replace(first_input, instruction='Другая инструкция.'),
                )
            except IdempotencyConflictError:
                conflict = True
            owner = await repo.get_for_user(user_id=user_a, task_id=task_id)
            foreign = await repo.get_for_user(user_id=user_b, task_id=task_id)
            by_hidden_conversation = await repo.get_by_task_conversation_id(hidden_conv)
            by_source = await repo.get_by_source_tool_call(source_run_id=parent_run, source_tool_call_id='call-1')
            pending_before_bind = {item.task_id for item in await repo.list_pending_dispatch(limit=100)}
            bound = await repo.bind_run(
                task_id=task_id,
                generation=1,
                run_id=run_child_1,
                now=_NOW,
            )
            by_run = await repo.get_by_run_id(run_child_1)
            next_task = created.with_new_generation(updated_at=_NOW + timedelta(minutes=1))
            second_input = SubagentTaskInput(
                task_id=task_id,
                generation=2,
                instruction='Уточни результат.',
                source_run_id=parent_run,
                source_tool_call_id='call-2',
                created_at=_NOW + timedelta(minutes=1),
            )
            gen2, added = await repo.add_generation(
                next_task,
                second_input,
                expected_generation=1,
                expected_status=SubagentTaskStatus.ACTIVE,
            )
            stale_settle = False
            try:
                await repo.save(
                    created.with_status(
                        SubagentTaskStatus.SUCCEEDED,
                        finished_at=_NOW + timedelta(seconds=1),
                        result_run_id=run_child_1,
                    ),
                    expected_generation=1,
                    expected_status=SubagentTaskStatus.ACTIVE,
                )
            except VersionConflictError:
                stale_settle = True
            bound_gen2 = await repo.bind_run(
                task_id=task_id,
                generation=2,
                run_id=run_child_2,
                now=_NOW + timedelta(minutes=1),
            )
            active_conversation_count = await repo.count_active_for_conversation(parent_conv)
            active_user_count = await repo.count_active_for_user(user_a)
            active_root_count = await repo.count_active_for_root_run(root_run)
            exclusive_writer = await repo.has_active_exclusive_writer(parent_conv)
            overdue_ids = {item.task_id for item in await repo.list_overdue(now=_NOW + timedelta(hours=1))}
            settled_task = gen2.with_status(
                SubagentTaskStatus.SUCCEEDED,
                finished_at=_NOW + timedelta(minutes=2),
                result_run_id=run_child_2,
                updated_at=_NOW + timedelta(minutes=2),
            )
            settled = await repo.save(
                settled_task,
                expected_generation=2,
                expected_status=SubagentTaskStatus.ACTIVE,
            )
            terminal_overwrite = False
            try:
                await repo.save(
                    gen2.with_status(
                        SubagentTaskStatus.CANCELLED,
                        finished_at=_NOW + timedelta(minutes=3),
                    ),
                    expected_generation=2,
                    expected_status=SubagentTaskStatus.ACTIVE,
                )
            except VersionConflictError:
                terminal_overwrite = True
            inputs = await repo.list_inputs(task_id)
            listed_a = {
                item.task_id
                for item in await repo.list_for_conversation(
                    user_id=user_a,
                    parent_conversation_id=parent_conv,
                    limit=20,
                )
            }
            listed_b = await repo.list_for_conversation(
                user_id=user_b,
                parent_conversation_id=parent_conv,
                limit=20,
            )
            undelivered_before = {
                item.task_id for item in await repo.list_undelivered(parent_conversation_id=parent_conv)
            }
            wrong_user_ack = await repo.acknowledge_deliveries(
                user_id=user_b,
                parent_conversation_id=parent_conv,
                deliveries={task_id: 2},
                now=_NOW + timedelta(minutes=3),
            )
            ack = await repo.acknowledge_deliveries(
                user_id=user_a,
                parent_conversation_id=parent_conv,
                deliveries={task_id: 2},
                now=_NOW + timedelta(minutes=3),
            )
            repeat_ack = await repo.acknowledge_deliveries(
                user_id=user_a,
                parent_conversation_id=parent_conv,
                deliveries={task_id: 2},
                now=_NOW + timedelta(minutes=4),
            )
            delivered = await repo.get(task_id)
            undelivered_after = {
                item.task_id for item in await repo.list_undelivered(parent_conversation_id=parent_conv)
            }
            notifications = PostgresNotificationRepository(pool=pool)
            notification = await notifications.create(
                Notification(
                    notification_id=notification_id,
                    user_id=user_a,
                    kind=NotificationKind.SUBAGENT_TASK_READY,
                    artifact_type=NotificationArtifactType.SUBAGENT_TASK,
                    artifact_id=task_id,
                    created_at=_NOW,
                )
            )
            notification_ids = {
                item.notification_id for item in await notifications.list_for_user(user_id=user_a, limit=20)
            }
            return {
                'created': created.task_id,
                'is_new': is_new,
                'repeated_new': repeated_new,
                'repeated': repeated.task_id,
                'conflict': conflict,
                'owner': owner is not None,
                'foreign': foreign,
                'by_hidden': by_hidden_conversation.task_id if by_hidden_conversation else None,
                'by_source': by_source[1].task_id if by_source else None,
                'pending_before_bind': task_id in pending_before_bind,
                'bound': bound.current_run_id,
                'by_run': (by_run[0].task_id, by_run[1].generation) if by_run else None,
                'gen2': (gen2.generation, added),
                'stale_settle': stale_settle,
                'bound_gen2': bound_gen2.current_run_id,
                'counts_active': (active_conversation_count, active_user_count, active_root_count),
                'exclusive': exclusive_writer,
                'overdue': task_id in overdue_ids,
                'settled': (settled.status.value, settled.settled_generation),
                'terminal_overwrite': terminal_overwrite,
                'inputs': [item.generation for item in inputs],
                'listed_a': task_id in listed_a,
                'listed_b': listed_b,
                'undelivered_before': task_id in undelivered_before,
                'wrong_user_ack': wrong_user_ack,
                'ack': ack,
                'repeat_ack': repeat_ack,
                'delivered': delivered.delivered_generation if delivered else None,
                'undelivered_after': task_id in undelivered_after,
                'notification': notification.kind.value,
                'notification_ids': notification_id in notification_ids,
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 357_subagent_tasks не применена')

    assert outcome['created'] == task_id
    assert outcome['is_new'] is True
    assert outcome['repeated_new'] is False
    assert outcome['repeated'] == task_id
    assert outcome['conflict'] is True
    assert outcome['owner'] is True
    assert outcome['foreign'] is None
    assert outcome['by_hidden'] == task_id
    assert outcome['by_source'] == task_id
    assert outcome['pending_before_bind'] is True
    assert outcome['bound'] == run_child_1
    assert outcome['by_run'] == (task_id, 1)
    assert outcome['gen2'] == (2, True)
    assert outcome['stale_settle'] is True
    assert outcome['bound_gen2'] == run_child_2
    assert outcome['counts_active'] == (1, 1, 1)
    assert outcome['exclusive'] is True
    assert outcome['overdue'] is True
    assert outcome['settled'] == ('succeeded', 2)
    assert outcome['terminal_overwrite'] is True
    assert outcome['inputs'] == [1, 2]
    assert outcome['listed_a'] is True
    assert outcome['listed_b'] == ()
    assert outcome['undelivered_before'] is True
    assert outcome['wrong_user_ack'] == 0
    assert outcome['ack'] == 1
    assert outcome['repeat_ack'] == 0
    assert outcome['delivered'] == 2
    assert outcome['undelivered_after'] is False
    assert outcome['notification'] == 'subagent_task_ready'
    assert outcome['notification_ids'] is True


def test_postgres_deleted_conversation_tasks_keep_live_research_parent(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Очистка задач не трогает живой research-родитель, но удаляет задачи удалённых/чужих связок."""
    user = run_namespace.user('a')
    research_parent = run_namespace.conversation('research-parent')
    research_hidden = run_namespace.conversation('research-hidden')
    deleted_parent = run_namespace.conversation('deleted-parent')
    deleted_parent_hidden = run_namespace.conversation('deleted-parent-hidden')
    deleted_hidden_parent = run_namespace.conversation('deleted-hidden-parent')
    deleted_hidden = run_namespace.conversation('deleted-hidden')
    wrong_hidden_parent = run_namespace.conversation('wrong-hidden-parent')
    wrong_hidden = run_namespace.conversation('wrong-hidden')
    task_ids = {name: str(uuid4()) for name in ('live', 'deleted-parent', 'deleted-hidden', 'wrong-hidden')}

    async def _scenario() -> set[str] | None:
        pool = await pg_pool_factory(max_size=4)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            await _seed_conversation(pool, conversation_id=research_parent, user_id=user, conversation_kind='research')
            await _seed_conversation(pool, conversation_id=research_hidden, user_id=user, conversation_kind='subagent')
            await _seed_conversation(pool, conversation_id=deleted_parent, user_id=user, conversation_kind='chat')
            await _seed_conversation(
                pool,
                conversation_id=deleted_parent_hidden,
                user_id=user,
                conversation_kind='subagent',
            )
            await _seed_conversation(
                pool,
                conversation_id=deleted_hidden_parent,
                user_id=user,
                conversation_kind='research',
            )
            await _seed_conversation(
                pool,
                conversation_id=deleted_hidden,
                user_id=user,
                conversation_kind='subagent',
                deleted_at=_NOW,
            )
            await _seed_conversation(
                pool,
                conversation_id=wrong_hidden_parent,
                user_id=user,
                conversation_kind='research',
            )
            await _seed_conversation(pool, conversation_id=wrong_hidden, user_id=user, conversation_kind='chat')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'UPDATE app.conversations SET deleted_at = %s WHERE conversation_id = %s',
                    (_NOW, deleted_parent),
                )
            repo = PostgresSubagentTaskRepository(pool=pool)
            for name, (parent_id, hidden_id) in {
                'live': (research_parent, research_hidden),
                'deleted-parent': (deleted_parent, deleted_parent_hidden),
                'deleted-hidden': (deleted_hidden_parent, deleted_hidden),
                'wrong-hidden': (wrong_hidden_parent, wrong_hidden),
            }.items():
                task = _task(
                    task_ids[name],
                    user_id=user,
                    parent_conversation_id=parent_id,
                    task_conversation_id=hidden_id,
                    parent_run_id=run_namespace.run(f'parent-{name}'),
                    root_run_id=run_namespace.run(f'root-{name}'),
                )
                input_row = SubagentTaskInput(
                    task_id=task_ids[name],
                    generation=1,
                    instruction='Проверить очистку.',
                    source_run_id=run_namespace.run(f'source-{name}'),
                    source_tool_call_id=f'call-{name}',
                    created_at=_NOW,
                )
                await repo.create_with_input(task, input_row)
            listed = await repo.list_deleted_conversation_tasks(limit=1000)
            return {item.task_id for item in listed if item.task_id in set(task_ids.values())}
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 357_subagent_tasks не применена')

    assert outcome == {task_ids['deleted-parent'], task_ids['deleted-hidden'], task_ids['wrong-hidden']}
