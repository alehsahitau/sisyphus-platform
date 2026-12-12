"""Политики PostgreSQL-адаптера: неизменяемый input и корректный resume-бюджет."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection

from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.infrastructure.persistence import PostgresRunEventStore, PostgresRunRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски namespace после теста (события/входы уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                await cur.execute('DELETE FROM app.runs WHERE run_id LIKE %s', (ns.like,))
        finally:
            await connection.close()

    registry.register(_cleanup)


class _Fixture:
    def __init__(self, pool: AsyncConnectionPool[Any], repository: PostgresRunRepository) -> None:
        self.pool = pool
        self.repository = repository
        self.coordinator = RunCoordinator(
            runs=repository,
            events=PostgresRunEventStore(pool=pool),
            clock=lambda: datetime(2026, 11, 5, 12, 0, tzinfo=UTC),
        )


async def _open(pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]]) -> _Fixture:
    pool = await pg_pool_factory(max_size=2)
    return _Fixture(pool, PostgresRunRepository(pool=pool))


async def _resume_payload(fixture: _Fixture, run_id: str) -> dict[str, Any]:
    async with fixture.pool.connection() as conn, conn.cursor() as cur:
        await cur.execute('SELECT resume_payload FROM app.runs WHERE run_id = %s', (run_id,))
        row = await cur.fetchone()
    assert row is not None
    return dict(row['resume_payload'] or {})


def test_save_resume_budget_works_with_null_and_existing_payload(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """SQL бюджета применяется к NULL-payload и не стирает уже сохранённые решения."""
    ns = run_namespace
    conversation = ns.conversation('budget')
    run_id = ns.run('budget')

    async def _scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        fixture = await _open(pg_pool_factory)
        try:
            _register_cleanup(cleanup_registry, ns)
            record = await fixture.coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
            await fixture.repository.save_resume_budget(
                run_id=record.run_id,
                budget={'usage': None, 'elapsed_sec': 0.0},
                now=now,
            )
            without_decisions = await _resume_payload(fixture, record.run_id)

            async with fixture.pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'UPDATE app.runs SET resume_payload = %s::jsonb WHERE run_id = %s',
                    ('{"decisions": [{"tool": "x", "type": "approve"}]}', record.run_id),
                )
            await fixture.repository.save_resume_budget(
                run_id=record.run_id,
                budget={'usage': {'total_tokens': 5}, 'elapsed_sec': 1.5},
                now=now,
            )
            with_decisions = await _resume_payload(fixture, record.run_id)
            return without_decisions, with_decisions
        finally:
            await fixture.pool.close()

    without_decisions, with_decisions = selector_run(_scenario())

    assert without_decisions['budget']['elapsed_sec'] == 0.0
    assert with_decisions['decisions'] == [{'tool': 'x', 'type': 'approve'}]
    assert with_decisions['budget']['elapsed_sec'] == 1.5
    assert with_decisions['budget']['usage'] == {'total_tokens': 5}


def test_repeated_input_does_not_overwrite_prompt_or_secrets(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор с тем же run_id сохраняет первый input: worker мог уже начать исполнение."""
    ns = run_namespace
    conversation = ns.conversation('input')
    run_id = ns.run('input')

    async def _scenario() -> tuple[str | None, dict[str, str], RunStatus]:
        fixture = await _open(pg_pool_factory)
        try:
            _register_cleanup(cleanup_registry, ns)
            record = await fixture.coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='первый ход',
                secrets={'srv-1': 'token-first'},
            )
            await fixture.coordinator.claim(record.run_id, worker_id='worker-1')
            await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='второй ход',
                secrets={'srv-1': 'token-second'},
            )
            prompt = await fixture.coordinator.input_for(record.run_id)
            secrets = await fixture.coordinator.secrets_for(record.run_id)
            current = await fixture.coordinator.get(record.run_id)
            assert current is not None
            return prompt, secrets, current.status
        finally:
            await fixture.pool.close()

    prompt, secrets, status = selector_run(_scenario())

    assert prompt == 'первый ход'
    assert secrets == {'srv-1': 'token-first'}
    assert status is RunStatus.RUNNING


def test_secrets_fill_before_claim_and_are_not_restored_after(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Секреты дозаполняются до claim и не воскрешаются после очистки worker'ом."""
    ns = run_namespace
    conversation = ns.conversation('fill')
    run_id = ns.run('fill')

    async def _scenario() -> tuple[bool, dict[str, str], dict[str, str]]:
        fixture = await _open(pg_pool_factory)
        try:
            _register_cleanup(cleanup_registry, ns)
            record = await fixture.coordinator.accept(
                conversation_id=conversation,
                thread_id=conversation,
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=run_id,
            )
            first = await fixture.coordinator.save_input(run_id=record.run_id, prompt='ход')
            filled = await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='другой ход',
                secrets={'srv-1': 'token-late'},
            )
            before_claim = await fixture.coordinator.secrets_for(record.run_id)
            assert filled is False
            await fixture.coordinator.claim(record.run_id, worker_id='worker-1')
            await fixture.coordinator.drop_secrets(record.run_id)
            await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='третий ход',
                secrets={'srv-1': 'token-resurrected'},
            )
            after_claim = await fixture.coordinator.secrets_for(record.run_id)
            assert await fixture.coordinator.input_for(record.run_id) == 'ход'
            return first, before_claim, after_claim
        finally:
            await fixture.pool.close()

    first, before_claim, after_claim = selector_run(_scenario())

    assert first is True
    assert before_claim == {'srv-1': 'token-late'}
    assert after_claim == {}
