"""Интеграционные тесты PostgreSQL-целей.

Проверяется уникальность открытой цели на разговор, оптимистичное сохранение,
список владельца и каскад связей. Объекты принадлежат только текущему прогону.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.application.errors import BusyError, VersionConflictError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.domain.goal import Goal, GoalStatus
from src.infrastructure.persistence import PostgresGoalRepository, PostgresRunRepository

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


async def _delete_user(dsn: str, user_id: str) -> None:
    """Удалить цели и запуски пользователя текущего прогона."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
        await connection.execute('DELETE FROM app.goals WHERE user_id = $1', user_id)
    finally:
        await connection.close()


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить цели пользователя после теста."""

    async def _cleanup() -> None:
        await _delete_user(registry.dsn, user_id)

    registry.register(_cleanup)


def _goal(goal_id: str, *, user_id: str, conversation_id: str) -> Goal:
    """Цель в драфте для проверок."""
    return Goal(
        goal_id=goal_id,
        user_id=user_id,
        conversation_id=conversation_id,
        agent_id='assistant',
        title='Вариант плана',
        result_contract='Подготовить вариант на подтверждённых фактах',
        profile_version=1,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_postgres_goals_unique_open_transition_and_owner_list(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Открытая цель одна на разговор, переход оптимистичен, список ограничен владельцем."""
    ns = run_namespace
    owner = ns.user('goals')
    stranger = ns.user('goals-other')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            repository = PostgresGoalRepository(pool=pool)
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, stranger)

            first = await repository.create(_goal(f'{owner}-1', user_id=owner, conversation_id=f'{owner}-conv'))
            with_error = await _second_open(repository, owner)
            assert with_error is True

            started = await repository.save(first.with_status(GoalStatus.RUNNING), expected_status=GoalStatus.DRAFT)
            assert started.status is GoalStatus.RUNNING
            with_stale = await _stale_save(repository, started)
            assert with_stale is True

            await repository.create(_goal(f'{stranger}-1', user_id=stranger, conversation_id=f'{stranger}-conv'))
            assert len(await repository.list_for_user(user_id=owner, limit=10)) == 1
            assert len(await repository.list_for_user(user_id=stranger, limit=10)) == 1
        finally:
            await pool.close()

    selector_run(_scenario())


async def _second_open(repository: PostgresGoalRepository, owner: str) -> bool:
    """Вторая открытая цель в том же разговоре должна упасть."""
    try:
        await repository.create(_goal(f'{owner}-2', user_id=owner, conversation_id=f'{owner}-conv'))
    except VersionConflictError:
        return True
    return False


async def _stale_save(repository: PostgresGoalRepository, goal: Goal) -> bool:
    """Сохранение с устаревшим ожидаемым статусом должно упасть."""
    try:
        await repository.save(goal.with_status(GoalStatus.PAUSED), expected_status=GoalStatus.DRAFT)
    except VersionConflictError:
        return True
    return False


def test_running_goal_blocks_other_turns_in_conversation(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Исполняющаяся цель не пускает чужой ход, но пропускает свой запуск."""
    ns = run_namespace
    owner = ns.user('goals-busy')
    conversation = ns.conversation('goals-busy')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            goals = PostgresGoalRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            _register_cleanup(cleanup_registry, owner)
            goal = await goals.create(_goal(f'{owner}-goal', user_id=owner, conversation_id=conversation))
            await goals.save(goal.with_status(GoalStatus.RUNNING), expected_status=GoalStatus.DRAFT)

            blocked = await _accept(runs, owner=owner, conversation=conversation, goal_id='')
            assert blocked is True
            allowed = await _accept(runs, owner=owner, conversation=conversation, goal_id=goal.goal_id)
            assert allowed is False
        finally:
            await pool.close()

    selector_run(_scenario())


async def _accept(runs: PostgresRunRepository, *, owner: str, conversation: str, goal_id: str) -> bool:
    """Попробовать принять ход; вернуть `True`, если цель заблокировала."""
    record = RunRecord(
        run_id=f'{owner}-run-{goal_id or "plain"}',
        conversation_id=conversation,
        thread_id=conversation,
        user_id=owner,
        agent_id='assistant',
        status=RunStatus.ACCEPTED,
        goal_id=goal_id,
        execution_class='goal' if goal_id else 'interactive',
        created_at=_NOW,
        updated_at=_NOW,
    )
    try:
        await runs.accept_with_input(run=record, prompt='ход', secret_refs=None, fingerprint=None)
    except BusyError:
        return True
    return False


def test_postgres_charge_and_stuck_selection(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Расход начисляется один раз, а зависшая цель попадает в выборку сверки."""
    ns = run_namespace
    owner = ns.user('goals-charge')
    conversation = ns.conversation('goals-charge')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            goals = PostgresGoalRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            _register_cleanup(cleanup_registry, owner)
            goal = await goals.create(_goal(f'{owner}-goal', user_id=owner, conversation_id=conversation))
            running = await goals.save(
                replace(goal, updated_at=_NOW - timedelta(minutes=30)).with_status(GoalStatus.RUNNING),
                expected_status=GoalStatus.DRAFT,
            )
            stuck = await goals.list_stuck_running(updated_before=_NOW - timedelta(minutes=10), limit=10)
            assert [item.goal_id for item in stuck] == [running.goal_id]

            record = RunRecord(
                run_id=f'{owner}-run',
                conversation_id=conversation,
                thread_id=conversation,
                user_id=owner,
                agent_id='assistant',
                status=RunStatus.ACCEPTED,
                goal_id=running.goal_id,
                execution_class='goal',
                created_at=_NOW,
                updated_at=_NOW,
            )
            await runs.accept_with_input(run=record, prompt='ход', secret_refs=None, fingerprint=None)

            assert await goals.charge_run(
                goal_id=running.goal_id,
                run_id=record.run_id,
                tokens=10,
                cost_usd=0.5,
                wall_sec=3,
            )
            assert not await goals.charge_run(
                goal_id=running.goal_id,
                run_id=record.run_id,
                tokens=10,
                cost_usd=0.5,
                wall_sec=3,
            )
            charged = await goals.get(running.goal_id)
            assert charged is not None
            assert charged.budget.consumed_tokens == 10
            assert charged.budget.consumed_cost_usd == 0.5
            assert charged.budget.consumed_wall_sec == 3
        finally:
            await pool.close()

    selector_run(_scenario())
