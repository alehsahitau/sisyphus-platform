# ruff: noqa: S106 - тестовые ссылки не являются секретами
"""Политики PostgreSQL-адаптера: неизменяемый input, resume-бюджет и владение transition."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg import AsyncConnection

from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord
from src.application.secrets.dto import RunSecretRef
from src.domain.secrets_vault import SecretScope
from src.infrastructure.persistence import PostgresRunEventStore, PostgresRunFinalizer, PostgresRunRepository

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
            finalizer=PostgresRunFinalizer(pool=pool),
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


def test_finalize_merges_resume_budget_with_null_and_existing_payload(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Финал паузы пишет бюджет в `resume_payload` и не стирает уже сохранённые решения."""
    ns = run_namespace

    async def _scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        fixture = await _open(pg_pool_factory)
        try:
            _register_cleanup(cleanup_registry, ns)
            empty = await fixture.coordinator.accept(
                conversation_id=ns.conversation('budget-empty'),
                thread_id=ns.conversation('budget-empty'),
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=ns.run('budget-empty'),
            )
            existing = await fixture.coordinator.accept(
                conversation_id=ns.conversation('budget-existing'),
                thread_id=ns.conversation('budget-existing'),
                user_id=ns.user('a'),
                agent_id='agent',
                run_id=ns.run('budget-existing'),
            )
            claimed_empty = await fixture.coordinator.claim(empty.run_id, worker_id='worker-a')
            claimed_existing = await fixture.coordinator.claim(existing.run_id, worker_id='worker-a')
            assert claimed_empty is not None
            assert claimed_existing is not None
            async with fixture.pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'UPDATE app.runs SET resume_payload = %s::jsonb WHERE run_id = %s',
                    ('{"decisions": [{"tool": "x", "type": "approve"}]}', existing.run_id),
                )
            cases = (
                (empty, claimed_empty, {'usage': None, 'elapsed_sec': 0.0}),
                (existing, claimed_existing, {'usage': {'total_tokens': 5}, 'elapsed_sec': 1.5}),
            )
            for record, claimed, budget in cases:
                factory = EventFactory(run_id=record.run_id, conversation_id=record.conversation_id)
                event = RunEventRecord.from_envelope(
                    factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.AWAITING_DECISION.value})
                )
                await fixture.coordinator.finalize(
                    record.run_id,
                    status=RunStatus.AWAITING_DECISION,
                    event=event,
                    worker_id='worker-a',
                    attempt=claimed.attempt,
                    resume_payload={'budget': budget},
                )
            return await _resume_payload(fixture, empty.run_id), await _resume_payload(fixture, existing.run_id)
        finally:
            await fixture.pool.close()

    without_decisions, with_decisions = selector_run(_scenario())

    assert without_decisions['budget']['elapsed_sec'] == 0.0
    assert 'decisions' not in without_decisions
    assert with_decisions['decisions'] == [{'tool': 'x', 'type': 'approve'}]
    assert with_decisions['budget']['elapsed_sec'] == 1.5
    assert with_decisions['budget']['usage'] == {'total_tokens': 5}


def test_idempotent_transition_checks_lease_owner_when_lease_is_present(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повтор перехода в тот же статус отклоняется для чужого worker'а, пока lease установлен."""
    ns = run_namespace
    conversation = ns.conversation('owner')
    run_id = ns.run('owner')
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)

    async def _scenario() -> tuple[bool, bool, str | None]:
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
            claimed = await fixture.coordinator.claim(record.run_id, worker_id='worker-a')
            assert claimed is not None
            foreign = await fixture.repository.transition(
                run_id=record.run_id,
                status=RunStatus.RUNNING,
                now=now,
                worker_id='worker-b',
                attempt=claimed.attempt,
            )
            owner = await fixture.repository.transition(
                run_id=record.run_id,
                status=RunStatus.RUNNING,
                now=now,
                worker_id='worker-a',
                attempt=claimed.attempt,
            )
            stored = await fixture.repository.get(record.run_id)
            return foreign is None, owner is not None, stored.leased_by if stored is not None else 'missing'
        finally:
            await fixture.pool.close()

    foreign_rejected, owner_accepted, leased_by = selector_run(_scenario())

    assert foreign_rejected is True
    assert owner_accepted is True
    assert leased_by == 'worker-a'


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

    async def _scenario() -> tuple[str | None, tuple[RunSecretRef, ...], RunStatus]:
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
            first_ref = RunSecretRef(secret_id='secret-first', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')
            await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='первый ход',
                secret_refs=(first_ref,),
            )
            await fixture.coordinator.claim(record.run_id, worker_id='worker-1')
            second_ref = RunSecretRef(secret_id='secret-second', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')
            await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='второй ход',
                secret_refs=(second_ref,),
            )
            prompt = await fixture.coordinator.input_for(record.run_id)
            secret_refs = await fixture.coordinator.secret_refs_for(record.run_id)
            current = await fixture.coordinator.get(record.run_id)
            assert current is not None
            return prompt, secret_refs, current.status
        finally:
            await fixture.pool.close()

    prompt, secret_refs, status = selector_run(_scenario())

    assert prompt == 'первый ход'
    assert secret_refs == (RunSecretRef(secret_id='secret-first', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1'),)
    assert status is RunStatus.RUNNING


def test_refs_fill_before_claim_and_are_not_added_after(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Ссылки дозаполняются до claim и не переписываются после захвата."""
    ns = run_namespace
    conversation = ns.conversation('fill')
    run_id = ns.run('fill')
    late_ref = RunSecretRef(secret_id='secret-late', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')
    resurrected = RunSecretRef(secret_id='secret-resurrected', scope=SecretScope.USER_MCP, binding_key='mcp.srv-1')

    async def _scenario() -> tuple[bool, tuple[RunSecretRef, ...], tuple[RunSecretRef, ...]]:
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
                secret_refs=(late_ref,),
            )
            before_claim = await fixture.coordinator.secret_refs_for(record.run_id)
            assert filled is False
            await fixture.coordinator.claim(record.run_id, worker_id='worker-1')
            await fixture.coordinator.save_input(
                run_id=record.run_id,
                prompt='третий ход',
                secret_refs=(resurrected,),
            )
            after_claim = await fixture.coordinator.secret_refs_for(record.run_id)
            assert await fixture.coordinator.input_for(record.run_id) == 'ход'
            return first, before_claim, after_claim
        finally:
            await fixture.pool.close()

    first, before_claim, after_claim = selector_run(_scenario())

    assert first is True
    assert before_claim == (late_ref,)
    assert after_claim == (late_ref,)
