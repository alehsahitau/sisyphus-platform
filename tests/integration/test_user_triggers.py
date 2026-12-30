"""Интеграционный контракт PostgreSQL-триггеров: ownership, due-выборка, unique."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.application.errors import VersionConflictError
from src.application.triggers import RETRYABLE_WEBHOOK_FAILURE_CODES, webhook_trigger_run_id
from src.domain.trigger import (
    TriggerKind,
    TriggerRun,
    TriggerRunStatus,
    TriggerScheduleType,
    UserTrigger,
    WebhookReservation,
    WebhookReservationKind,
    webhook_budget_skip_run_id,
)
from src.infrastructure.persistence import PostgresUserTriggerRepository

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


def _webhook_trigger(
    trigger_id: str,
    *,
    user_id: str,
    name: str = 'Webhook Watch',
    max_runs_per_day: int = 1,
    next_fire_at: datetime | None = None,
    last_fired_at: datetime | None = None,
) -> UserTrigger:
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
            'prompt_template': 'Webhook {trigger_name} at {date}',
            'attached_skill_slugs': [],
            'conversation_mode': 'new',
            'webhook_enabled': True,
        },
        enabled=True,
        max_runs_per_day=max_runs_per_day,
        next_fire_at=next_fire_at,
        last_fired_at=last_fired_at,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _seed_run(pool: Any, *, run_id: str, user_id: str) -> None:
    """Создать строку `app.runs` для проверки FK `trigger_runs.run_id`."""
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO app.runs (
                run_id, conversation_id, thread_id, user_id, agent_id, status,
                execution_class, finished_at, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, 'agent', 'accepted', 'scheduled', NULL, %s, %s)
            """,
            (run_id, f'{run_id}-conv', f'{run_id}-conv', user_id, _NOW, _NOW),
        )


def test_postgres_webhook_parallel_budget_duplicate_and_schedule_preservation(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Параллельные webhook-события атомарно держат квоту, дубликат и не трогают расписание."""
    owner = run_namespace.user('triggers-wh-par')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=8)
        try:
            await _seed_user(pool, owner)
            _register_cleanup(cleanup_registry, owner)
            repository = PostgresUserTriggerRepository(pool=pool)
            scheduled_next = _NOW + timedelta(hours=6)
            previous_fired = _NOW - timedelta(hours=2)
            trigger = await repository.create(
                _webhook_trigger(
                    f'{owner}-trg',
                    user_id=owner,
                    max_runs_per_day=1,
                    next_fire_at=scheduled_next,
                    last_fired_at=previous_fired,
                )
            )

            # 6 параллельных разных event_id при max_runs_per_day=1: ровно 1 DISPATCH и 5 BUDGET_EXHAUSTED.
            parallel = await asyncio.gather(
                *(
                    repository.reserve_webhook_run(
                        user_id=owner,
                        trigger_id=trigger.trigger_id,
                        trigger_run_id=webhook_trigger_run_id(trigger.trigger_id, f'evt-par-{idx}'),
                        scheduled_for=_NOW + timedelta(microseconds=idx * 10),
                        retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                        lease_timeout_seconds=30.0,
                        now=_NOW,
                    )
                    for idx in range(6)
                )
            )
            dispatched = [item for item in parallel if item.kind is WebhookReservationKind.DISPATCH]
            exhausted = [item for item in parallel if item.kind is WebhookReservationKind.BUDGET_EXHAUSTED]
            assert len(dispatched) == 1
            assert len(exhausted) == 5
            winner = dispatched[0].run
            assert winner is not None
            assert winner.updated_at is not None

            # В таблице ровно одна детерминированная строка skipped_budget за этот локальный день.
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT trigger_run_id
                      FROM app.trigger_runs
                     WHERE trigger_id = %s AND status = 'skipped_budget'
                    """,
                    (trigger.trigger_id,),
                )
                skip_rows = await cur.fetchall()
            assert [str(row['trigger_run_id']) for row in skip_rows] == [
                webhook_budget_skip_run_id(trigger.trigger_id, '2026-01-01')
            ]

            # Пока победитель в аренде, параллельные повторы того же event_id дают IN_PROGRESS (не 429).
            in_flight = await asyncio.gather(
                *(
                    repository.reserve_webhook_run(
                        user_id=owner,
                        trigger_id=trigger.trigger_id,
                        trigger_run_id=winner.trigger_run_id,
                        scheduled_for=_NOW,
                        retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                        lease_timeout_seconds=30.0,
                        now=_NOW + timedelta(seconds=5),
                    )
                    for _ in range(4)
                )
            )
            assert all(item.kind is WebhookReservationKind.IN_PROGRESS for item in in_flight)

            # Привязываем реальный run_id через CAS без перезаписи next_fire_at и last_fired_at.
            run_id = f'{owner}-run-1'
            await _seed_run(pool, run_id=run_id, user_id=owner)
            state = await repository.record_webhook_dispatch_result(
                trigger_run_id=winner.trigger_run_id,
                trigger_id=trigger.trigger_id,
                expected_updated_at=winner.updated_at,
                status=TriggerRunStatus.STARTED,
                error_code=None,
                run_id=run_id,
                last_status=TriggerRunStatus.STARTED.value,
                failure_delta=0,
                reset_failures=False,
                failure_threshold=5,
                now=_NOW + timedelta(seconds=6),
            )
            assert state is not None

            # Повторы того же event_id на границе квоты дают DUPLICATE с тем же run_id.
            duplicates = await asyncio.gather(
                *(
                    repository.reserve_webhook_run(
                        user_id=owner,
                        trigger_id=trigger.trigger_id,
                        trigger_run_id=winner.trigger_run_id,
                        scheduled_for=_NOW,
                        retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                        lease_timeout_seconds=30.0,
                        now=_NOW + timedelta(seconds=7),
                    )
                    for _ in range(4)
                )
            )
            assert all(
                item.kind is WebhookReservationKind.DUPLICATE and item.run is not None and item.run.run_id == run_id
                for item in duplicates
            )

            fresh = await repository.get_for_user(user_id=owner, trigger_id=trigger.trigger_id)
            assert fresh is not None
            assert fresh.next_fire_at == scheduled_next
            assert fresh.last_fired_at == previous_fired
        finally:
            await pool.close()

    selector_run(_scenario())


def test_postgres_webhook_crash_lease_cas_deferred_retry_and_schedule_collision(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Коллизия `scheduled_for`, восстановление после сбоя по аренде/CAS и повтор `deferred` в PG."""
    owner = run_namespace.user('triggers-wh-rec')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=4)
        try:
            await _seed_user(pool, owner)
            _register_cleanup(cleanup_registry, owner)
            repository = PostgresUserTriggerRepository(pool=pool)
            trigger = await repository.create(
                _webhook_trigger(
                    f'{owner}-trg',
                    user_id=owner,
                    max_runs_per_day=3,
                    next_fire_at=_NOW + timedelta(hours=3),
                )
            )

            # 1. Два разных event_id с одинаковым scheduled_for разводятся savepoint-повтором (+1us).
            res_a = await repository.reserve_webhook_run(
                user_id=owner,
                trigger_id=trigger.trigger_id,
                trigger_run_id=webhook_trigger_run_id(trigger.trigger_id, 'evt-a'),
                scheduled_for=_NOW,
                retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                lease_timeout_seconds=30.0,
                now=_NOW,
            )
            res_b = await repository.reserve_webhook_run(
                user_id=owner,
                trigger_id=trigger.trigger_id,
                trigger_run_id=webhook_trigger_run_id(trigger.trigger_id, 'evt-b'),
                scheduled_for=_NOW,
                retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                lease_timeout_seconds=30.0,
                now=_NOW,
            )
            assert res_a.kind is WebhookReservationKind.DISPATCH
            assert res_a.run is not None
            assert res_b.kind is WebhookReservationKind.DISPATCH
            assert res_b.run is not None
            assert res_a.run.scheduled_for == _NOW
            assert res_b.run.scheduled_for == _NOW + timedelta(microseconds=1)
            assert res_a.run.updated_at is not None
            assert res_b.run.updated_at is not None

            # 2. Истечение аренды для evt-a -> перехват аренды и CAS-блокировка устаревшего воркера.
            reclaimed = await repository.reserve_webhook_run(
                user_id=owner,
                trigger_id=trigger.trigger_id,
                trigger_run_id=res_a.run.trigger_run_id,
                scheduled_for=_NOW + timedelta(seconds=31),
                retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                lease_timeout_seconds=30.0,
                now=_NOW + timedelta(seconds=31),
            )
            assert reclaimed.kind is WebhookReservationKind.DISPATCH
            assert reclaimed.run is not None
            assert reclaimed.run.updated_at is not None
            assert reclaimed.run.updated_at > res_a.run.updated_at

            stale_attempt = await repository.record_webhook_dispatch_result(
                trigger_run_id=res_a.run.trigger_run_id,
                trigger_id=trigger.trigger_id,
                expected_updated_at=res_a.run.updated_at,
                status=TriggerRunStatus.FAILED,
                error_code='dispatch_failed',
                run_id=None,
                last_status='failed',
                failure_delta=1,
                reset_failures=False,
                failure_threshold=5,
                now=_NOW + timedelta(seconds=32),
            )
            assert stale_attempt is None

            run_a_id = f'{owner}-run-a'
            await _seed_run(pool, run_id=run_a_id, user_id=owner)
            won = await repository.record_webhook_dispatch_result(
                trigger_run_id=reclaimed.run.trigger_run_id,
                trigger_id=trigger.trigger_id,
                expected_updated_at=reclaimed.run.updated_at,
                status=TriggerRunStatus.STARTED,
                error_code=None,
                run_id=run_a_id,
                last_status=TriggerRunStatus.STARTED.value,
                failure_delta=0,
                reset_failures=False,
                failure_threshold=5,
                now=_NOW + timedelta(seconds=32),
            )
            assert won is not None
            stored_a = await repository.get_run(trigger_id=trigger.trigger_id, trigger_run_id=res_a.run.trigger_run_id)
            assert stored_a is not None
            assert stored_a.run_id == run_a_id

            # 3. DEFERRED на evt-b допускает повтор без расхода нового суточного слота.
            deferred_state = await repository.record_webhook_dispatch_result(
                trigger_run_id=res_b.run.trigger_run_id,
                trigger_id=trigger.trigger_id,
                expected_updated_at=res_b.run.updated_at,
                status=TriggerRunStatus.DEFERRED,
                error_code='conversation_busy',
                run_id=None,
                last_status=TriggerRunStatus.DEFERRED.value,
                failure_delta=0,
                reset_failures=False,
                failure_threshold=5,
                now=_NOW + timedelta(seconds=2),
            )
            assert deferred_state is not None
            retry_b = await repository.reserve_webhook_run(
                user_id=owner,
                trigger_id=trigger.trigger_id,
                trigger_run_id=res_b.run.trigger_run_id,
                scheduled_for=_NOW + timedelta(seconds=10),
                retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                lease_timeout_seconds=30.0,
                now=_NOW + timedelta(seconds=10),
            )
            assert retry_b.kind is WebhookReservationKind.DISPATCH
            assert retry_b.run is not None
            assert retry_b.run.scheduled_for == res_b.run.scheduled_for
        finally:
            await pool.close()

    selector_run(_scenario())


def test_postgres_webhook_reserve_concurrent_with_record_and_sync_no_deadlock(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Конкурентный `reserve_webhook_run` с `record_webhook_dispatch_result` и `complete_run_sync` без ABBA-deadlock."""
    owner = run_namespace.user('triggers-wh-lock')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=10)
        try:
            await _seed_user(pool, owner)
            _register_cleanup(cleanup_registry, owner)
            repository = PostgresUserTriggerRepository(pool=pool)
            trigger = await repository.create(_webhook_trigger(f'{owner}-trg', user_id=owner, max_runs_per_day=5))
            trigger_run_id = webhook_trigger_run_id(trigger.trigger_id, 'evt-lock-order')
            reserved = await repository.reserve_webhook_run(
                user_id=owner,
                trigger_id=trigger.trigger_id,
                trigger_run_id=trigger_run_id,
                scheduled_for=_NOW,
                retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                lease_timeout_seconds=30.0,
                now=_NOW,
            )
            assert reserved.kind is WebhookReservationKind.DISPATCH
            assert reserved.run is not None
            assert reserved.run.updated_at is not None

            run_id = f'{owner}-run-lock'
            await _seed_run(pool, run_id=run_id, user_id=owner)
            race_results = await asyncio.gather(
                repository.record_webhook_dispatch_result(
                    trigger_run_id=trigger_run_id,
                    trigger_id=trigger.trigger_id,
                    expected_updated_at=reserved.run.updated_at,
                    status=TriggerRunStatus.STARTED,
                    error_code=None,
                    run_id=run_id,
                    last_status=TriggerRunStatus.STARTED.value,
                    failure_delta=0,
                    reset_failures=False,
                    failure_threshold=5,
                    now=_NOW + timedelta(seconds=1),
                ),
                *(
                    repository.reserve_webhook_run(
                        user_id=owner,
                        trigger_id=trigger.trigger_id,
                        trigger_run_id=trigger_run_id,
                        scheduled_for=_NOW + timedelta(seconds=1),
                        retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                        lease_timeout_seconds=30.0,
                        now=_NOW + timedelta(seconds=1),
                    )
                    for _ in range(5)
                ),
            )
            assert race_results[0] is not None

            sync_race = await asyncio.gather(
                repository.complete_run_sync(
                    trigger_run_id=trigger_run_id,
                    trigger_id=trigger.trigger_id,
                    status=TriggerRunStatus.COMPLETED,
                    error_code=None,
                    failure_delta=0,
                    reset_failures=True,
                    failure_threshold=5,
                    now=_NOW + timedelta(seconds=2),
                ),
                *(
                    repository.reserve_webhook_run(
                        user_id=owner,
                        trigger_id=trigger.trigger_id,
                        trigger_run_id=trigger_run_id,
                        scheduled_for=_NOW + timedelta(seconds=2),
                        retryable_failure_codes=RETRYABLE_WEBHOOK_FAILURE_CODES,
                        lease_timeout_seconds=30.0,
                        now=_NOW + timedelta(seconds=2),
                    )
                    for _ in range(4)
                ),
            )
            assert sync_race[0] is not None
            for res in sync_race[1:]:
                assert isinstance(res, WebhookReservation)
                assert res.kind is WebhookReservationKind.DUPLICATE
                assert res.run is not None
                assert res.run.run_id == run_id
        finally:
            await pool.close()

    selector_run(_scenario())
