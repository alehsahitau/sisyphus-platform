"""Интеграционный контракт PostgreSQL-триггеров: ownership, due-выборка, unique."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.application.errors import VersionConflictError
from src.domain.trigger import (
    TriggerKind,
    TriggerRun,
    TriggerRunStatus,
    TriggerScheduleType,
    UserTrigger,
)
from src.infrastructure.persistence.triggers import PostgresUserTriggerRepository

_NOW = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)


async def _seed_user(pool: Any, user_id: str) -> None:
    """Создать владельца (FK `user_id`)."""
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
            VALUES (%s, %s, 'user', 'registered', 'x')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, f'{user_id}-login'),
        )


def _register_cleanup(registry: Any, *user_ids: str) -> None:
    """Удалить пользователей прогона (триггеры и срабатывания уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def _trigger(trigger_id: str, *, user_id: str, name: str = 'Morning') -> UserTrigger:
    return UserTrigger(
        trigger_id=trigger_id,
        user_id=user_id,
        name=name,
        kind=TriggerKind.AGENT_PROMPT,
        schedule_type=TriggerScheduleType.CRON,
        cron_expr='0 9 * * *',
        timezone='UTC',
        payload={
            'agent_id': 'assistant',
            'prompt_template': 'Run {trigger_name} at {date}',
            'attached_skill_slugs': [],
            'conversation_mode': 'dedicated',
        },
        enabled=True,
        max_runs_per_day=4,
        next_fire_at=_NOW,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_postgres_user_triggers_owner_due_and_unique_run(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """CRUD владельца, идемпотентное срабатывание и due-выборка только enabled."""
    owner = run_namespace.user('triggers')
    stranger = run_namespace.user('triggers-other')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, owner)
            await _seed_user(pool, stranger)
            _register_cleanup(cleanup_registry, owner, stranger)
            repository = PostgresUserTriggerRepository(pool=pool)
            created = await repository.create(_trigger(f'{owner}-trg', user_id=owner))

            duplicate_rejected = False
            try:
                await repository.create(_trigger(f'{owner}-trg2', user_id=owner))
            except VersionConflictError:
                duplicate_rejected = True
            assert duplicate_rejected is True
            assert await repository.get_for_user(user_id=stranger, trigger_id=created.trigger_id) is None
            assert await repository.get_for_user(user_id=owner, trigger_id=created.trigger_id) is not None
            assert [item.trigger_id for item in await repository.list_for_user(user_id=owner, limit=10)] == [
                created.trigger_id
            ]

            due = await repository.claim_due(now=_NOW, limit=10)
            assert [item.trigger_id for item in due] == [created.trigger_id]

            run = TriggerRun(
                trigger_run_id=f'{owner}-trun',
                trigger_id=created.trigger_id,
                user_id=owner,
                scheduled_for=_NOW,
                status=TriggerRunStatus.STARTED,
                created_at=_NOW,
                updated_at=_NOW,
            )
            first, created_run = await repository.insert_run(run)
            repeat, created_again = await repository.insert_run(run)
            assert created_run is True
            assert created_again is False
            assert repeat.trigger_run_id == first.trigger_run_id

            state = await repository.record_dispatch_result(
                trigger_run_id=first.trigger_run_id,
                trigger_id=created.trigger_id,
                status=TriggerRunStatus.FAILED,
                error_code='invalid_command',
                run_id=None,
                next_fire_at=_NOW + timedelta(days=1),
                last_fired_at=_NOW,
                last_status=TriggerRunStatus.FAILED.value,
                failure_delta=1,
                reset_failures=False,
                failure_threshold=5,
                now=_NOW,
            )
            assert state is not None
            assert state.consecutive_failures == 1
            assert state.enabled is True
            updated = await repository.get_for_user(user_id=owner, trigger_id=created.trigger_id)
            assert updated is not None
            assert updated.next_fire_at == _NOW + timedelta(days=1)
            assert updated.last_status == 'failed'
            assert await repository.claim_due(now=_NOW, limit=10) == ()

            # Выключенный триггер не забирается, даже если next_fire_at в прошлом.
            disabled = UserTrigger(
                trigger_id=f'{owner}-off',
                user_id=owner,
                name='Off',
                kind=TriggerKind.MEMORY_CURATION,
                schedule_type=TriggerScheduleType.INTERVAL,
                interval_seconds=900,
                timezone='UTC',
                payload={},
                enabled=False,
                max_runs_per_day=4,
                next_fire_at=_NOW - timedelta(hours=1),
                created_at=_NOW,
                updated_at=_NOW,
            )
            await repository.create(disabled)
            assert await repository.claim_due(now=_NOW, limit=10) == ()
        finally:
            await pool.close()

    selector_run(_scenario())


def test_postgres_user_triggers_sync_candidates_and_event_counts(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Сверка кандидатов видит только активные срабатывания с привязанным run."""
    owner = run_namespace.user('triggers-sync')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, owner)
            _register_cleanup(cleanup_registry, owner)
            async with pool.connection() as conn:
                await conn.execute(
                    """
                    INSERT INTO app.runs (
                        run_id, conversation_id, thread_id, user_id, agent_id, status,
                        execution_class, finished_at, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, 'agent', 'awaiting_decision', 'scheduled', NULL, %s, %s)
                    """,
                    (f'{owner}-run', f'{owner}-conv', f'{owner}-conv', owner, _NOW, _NOW),
                )
            repository = PostgresUserTriggerRepository(pool=pool)
            trigger = await repository.create(_trigger(f'{owner}-trg', user_id=owner))
            await repository.insert_run(
                TriggerRun(
                    trigger_run_id=f'{owner}-trun',
                    trigger_id=trigger.trigger_id,
                    user_id=owner,
                    scheduled_for=_NOW,
                    run_id=f'{owner}-run',
                    status=TriggerRunStatus.STARTED,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            candidates = await repository.list_run_sync_candidates(limit=10)
            assert [item.trigger_run_id for item in candidates] == [f'{owner}-trun']
            assert candidates[0].run_status == 'awaiting_decision'
            assert (
                await repository.count_completed_runs(
                    user_id=owner,
                    since=_NOW - timedelta(days=1),
                    until=_NOW + timedelta(days=1),
                )
                == 0
            )
        finally:
            await pool.close()

    selector_run(_scenario())
