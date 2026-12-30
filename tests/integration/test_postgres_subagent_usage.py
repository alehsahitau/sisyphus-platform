"""PostgreSQL: агрегат расхода дочерних запусков по `root_run_id`."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from psycopg import AsyncConnection

from src.infrastructure.persistence import PostgresGoalRepository, PostgresSubagentTaskRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

    from src.application.subagent_tasks.dto import SubagentRootUsage

_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any, user_ids: tuple[str, ...]) -> None:
    """Удалить объекты namespace и пользователей после теста."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                for user_id in user_ids:
                    await cur.execute(
                        'DELETE FROM app.goal_runs WHERE goal_id IN (SELECT goal_id FROM app.goals WHERE user_id = %s)',
                        (user_id,),
                    )
                    await cur.execute('DELETE FROM app.subagent_tasks WHERE user_id = %s', (user_id,))
                    await cur.execute('DELETE FROM app.goals WHERE user_id = %s', (user_id,))
                    await cur.execute('DELETE FROM app.runs WHERE user_id = %s', (user_id,))
                    await cur.execute('DELETE FROM app.conversations WHERE user_id = %s', (user_id,))
                    await cur.execute('DELETE FROM app.users WHERE user_id = %s', (user_id,))
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _execute(pool: AsyncConnectionPool[Any], sql: str, params: tuple[Any, ...]) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(sql, params)


def test_postgres_root_usage_aggregates_children_without_touching_parent_metrics(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Сумма по `root_run_id` включает только дочерние запуски; строка родителя неизменна."""
    ns = run_namespace
    user_a = ns.user('a')
    user_b = ns.user('b')
    parent_conv = ns.conversation('parent')
    hidden_1 = ns.conversation('hidden-1')
    hidden_2 = ns.conversation('hidden-2')
    parent_run = ns.run('parent')
    child_1 = ns.run('child-1')
    child_2 = ns.run('child-2')
    task_1 = str(uuid4())
    task_2 = str(uuid4())

    async def _scenario() -> tuple[SubagentRootUsage, SubagentRootUsage, tuple[int, int, int, float]]:
        pool = await pg_pool_factory(max_size=2)
        try:
            for user_id, login in ((user_a, 'a'), (user_b, 'b')):
                await _execute(
                    pool,
                    'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
                    "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
                    (user_id, f'{ns.token}-{login}'),
                )
            for conversation_id, kind in (
                (parent_conv, 'chat'),
                (hidden_1, 'subagent'),
                (hidden_2, 'subagent'),
            ):
                await _execute(
                    pool,
                    'INSERT INTO app.conversations '
                    '(conversation_id, user_id, thread_id, title, conversation_kind, created_at, updated_at) '
                    'VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (conversation_id) DO NOTHING',
                    (conversation_id, user_a, conversation_id, conversation_id, kind, _NOW, _NOW),
                )
            for run_id, conversation_id, execution_class in (
                (parent_run, parent_conv, 'interactive'),
                (child_1, hidden_1, 'subagent'),
                (child_2, hidden_2, 'subagent'),
            ):
                await _execute(
                    pool,
                    'INSERT INTO app.runs '
                    '(run_id, conversation_id, thread_id, user_id, agent_id, status, execution_class, '
                    'created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)',
                    (
                        run_id,
                        conversation_id,
                        conversation_id,
                        user_a,
                        'agent',
                        'completed',
                        execution_class,
                        _NOW,
                        _NOW,
                    ),
                )
            await _execute(
                pool,
                'INSERT INTO app.run_metrics '
                '(run_id, agent_id, status, input_tokens, output_tokens, total_tokens, cost_usd, wall_clock_ms) '
                "VALUES (%s, 'agent', 'completed', %s, %s, %s, %s, %s)",
                (parent_run, 6, 4, 10, 1.0, 100),
            )
            await _execute(
                pool,
                'INSERT INTO app.run_metrics '
                '(run_id, agent_id, status, input_tokens, output_tokens, total_tokens, cost_usd, wall_clock_ms) '
                "VALUES (%s, 'agent', 'completed', %s, %s, %s, %s, %s)",
                (child_1, 60, 40, 100, 2.5, 2000),
            )
            await _execute(
                pool,
                'INSERT INTO app.run_metrics '
                '(run_id, agent_id, status, input_tokens, output_tokens, total_tokens, cost_usd, wall_clock_ms) '
                "VALUES (%s, 'agent', 'completed', %s, %s, %s, NULL, %s)",
                (child_2, 30, 20, 50, 500),
            )
            for task_id, hidden, source_tool, child_run in (
                (task_1, hidden_1, 'call-1', child_1),
                (task_2, hidden_2, 'call-2', child_2),
            ):
                await _execute(
                    pool,
                    'INSERT INTO app.subagent_tasks '
                    '(task_id, user_id, parent_conversation_id, parent_run_id, root_run_id, '
                    'task_conversation_id, agent_name, title, workspace_access, status, generation, '
                    'settled_generation, delivered_generation, result_run_id, deadline_at, finished_at) '
                    "VALUES (%s, %s, %s, %s, %s, %s, 'data_analyst', 'Задача', 'artifacts', 'succeeded', "
                    '1, 1, 0, %s, %s, %s)',
                    (
                        task_id,
                        user_a,
                        parent_conv,
                        parent_run,
                        parent_run,
                        hidden,
                        child_run,
                        _NOW,
                        _NOW,
                    ),
                )
                await _execute(
                    pool,
                    'INSERT INTO app.subagent_task_inputs '
                    '(task_id, generation, instruction, source_run_id, source_tool_call_id, run_id, created_at) '
                    'VALUES (%s, 1, %s, %s, %s, %s, %s)',
                    (task_id, 'Инструкция', parent_run, source_tool, child_run, _NOW),
                )
            _register_cleanup(cleanup_registry, ns, (user_a, user_b))
            repo = PostgresSubagentTaskRepository(pool=pool)
            aggregate = await repo.summarize_root_usage(parent_run)
            foreign = await repo.summarize_root_usage(parent_run, user_id=user_b)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT input_tokens, output_tokens, total_tokens, cost_usd FROM app.run_metrics WHERE run_id = %s',
                    (parent_run,),
                )
                parent_row = await cur.fetchone()
            assert parent_row is not None
            parent_metrics = (
                int(parent_row['input_tokens']),
                int(parent_row['output_tokens']),
                int(parent_row['total_tokens']),
                float(parent_row['cost_usd']),
            )
            return aggregate, foreign, parent_metrics
        finally:
            await pool.close()

    aggregate, foreign, parent_metrics = selector_run(_scenario())

    assert aggregate.root_run_id == parent_run
    assert aggregate.run_count == 2
    assert aggregate.input_tokens == 90
    assert aggregate.output_tokens == 60
    assert aggregate.total_tokens == 150
    assert aggregate.cost_usd == 2.5
    assert aggregate.priced_runs == 1
    assert aggregate.unpriced_runs == 1
    assert aggregate.wall_ms == 2500
    assert foreign.run_count == 0
    assert foreign.total_tokens == 0
    # Расход детей не прибавлен к строке родителя: его метрики прежние.
    assert parent_metrics == (6, 4, 10, 1.0)


def test_postgres_goal_charge_of_child_run_is_idempotent(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повторное начисление расхода дочернего запуска цели не удваивает бюджет."""
    ns = run_namespace
    user_a = ns.user('goal')
    conversation_id = ns.conversation('goal')
    goal_id = ns.name('goal')
    child_run = ns.run('goal-child')

    async def _scenario() -> tuple[bool, bool, int, float, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _execute(
                pool,
                'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
                "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
                (user_a, f'{ns.token}-goal'),
            )
            await _execute(
                pool,
                'INSERT INTO app.conversations '
                '(conversation_id, user_id, thread_id, title, conversation_kind, created_at, updated_at) '
                "VALUES (%s, %s, %s, %s, 'chat', %s, %s) ON CONFLICT (conversation_id) DO NOTHING",
                (conversation_id, user_a, conversation_id, conversation_id, _NOW, _NOW),
            )
            await _execute(
                pool,
                'INSERT INTO app.goals '
                '(goal_id, user_id, conversation_id, agent_id, title, result_contract, status) '
                "VALUES (%s, %s, %s, 'assistant', 'Цель', 'Результат', 'running')",
                (goal_id, user_a, conversation_id),
            )
            await _execute(
                pool,
                'INSERT INTO app.runs '
                '(run_id, conversation_id, thread_id, user_id, agent_id, status, execution_class, '
                'created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (
                    child_run,
                    conversation_id,
                    conversation_id,
                    user_a,
                    'agent',
                    'completed',
                    'subagent',
                    _NOW,
                    _NOW,
                ),
            )
            _register_cleanup(cleanup_registry, ns, (user_a,))
            repo = PostgresGoalRepository(pool=pool)
            first = await repo.charge_run(
                goal_id=goal_id,
                run_id=child_run,
                tokens=7,
                cost_usd=0.5,
                wall_sec=3,
            )
            second = await repo.charge_run(
                goal_id=goal_id,
                run_id=child_run,
                tokens=7,
                cost_usd=0.5,
                wall_sec=3,
            )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT consumed_tokens, consumed_cost_usd, consumed_wall_sec FROM app.goals WHERE goal_id = %s',
                    (goal_id,),
                )
                row = await cur.fetchone()
            assert row is not None
            return (
                first,
                second,
                int(row['consumed_tokens']),
                float(row['consumed_cost_usd']),
                int(row['consumed_wall_sec']),
            )
        finally:
            await pool.close()

    first, second, tokens, cost, wall = selector_run(_scenario())

    assert first is True
    assert second is False
    assert tokens == 7
    assert cost == 0.5
    assert wall == 3
