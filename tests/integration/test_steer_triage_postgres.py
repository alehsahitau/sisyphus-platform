"""SmartSteerTriage на PostgreSQL: ownership, unique, CAS и активный join."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.errors import IdempotencyConflictError, InvalidCommandError
from src.application.runs.dto import QueuedRunMessage
from src.domain.steer_triage import SteerBranchProposal, SteerBranchProposalStatus, steer_content_fingerprint
from src.infrastructure.persistence import PostgresRunMessageQueue, PostgresSteerProposalRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что миграция 350 применена."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT to_regclass('app.steer_branch_proposals') IS NOT NULL AS ok")
        row = await cur.fetchone()
        return bool(row and row['ok'])


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
            "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
            (user_id, f'{user_id}-login'),
        )


async def _seed_run(
    pool: AsyncConnectionPool[Any],
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title, created_at, updated_at) '
            "VALUES (%s, %s, %s, 'assistant', 'steer', %s, %s) ON CONFLICT (conversation_id) DO NOTHING",
            (conversation_id, user_id, conversation_id, _NOW, _NOW),
        )
        await cur.execute(
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, created_at, updated_at) '
            "VALUES (%s, %s, %s, %s, 'assistant', 'running', %s, %s) ON CONFLICT (run_id) DO NOTHING",
            (run_id, conversation_id, conversation_id, user_id, _NOW, _NOW),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.steer_branch_proposals WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.run_messages WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def _proposal(
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
    key: str,
    content: str = 'Отдельная тема',
    proposal_id: str | None = None,
) -> SteerBranchProposal:
    return SteerBranchProposal(
        proposal_id=proposal_id or str(uuid4()),
        user_id=user_id,
        conversation_id=conversation_id,
        run_id=run_id,
        content=content,
        idempotency_key=key,
        content_fingerprint=steer_content_fingerprint(content),
        status=SteerBranchProposalStatus.PENDING,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_steer_proposals_postgres_ownership_idempotency_cas_and_active_join(  # noqa: PLR0915 - линейный интеграционный сценарий
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Владелец, unique-ключ, лимит, CAS-очистка, активный join и очередь."""
    user_a = run_namespace.user('a')
    user_b = run_namespace.user('b')
    conversation_id = run_namespace.conversation('steer')
    run_id = run_namespace.run('steer')

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=4)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            await _seed_run(pool, user_id=user_a, conversation_id=conversation_id, run_id=run_id)
            repo = PostgresSteerProposalRepository(pool=pool)
            first = _proposal(
                user_id=user_a,
                conversation_id=conversation_id,
                run_id=run_id,
                key='k1',
            )
            stored, created = await repo.create_pending(first, pending_limit=2)
            duplicate, duplicate_created = await repo.create_pending(first, pending_limit=2)
            conflict = None
            try:
                await repo.create_pending(
                    _proposal(
                        user_id=user_a,
                        conversation_id=conversation_id,
                        run_id=run_id,
                        key='k1',
                        content='Другой текст',
                    ),
                    pending_limit=2,
                )
            except IdempotencyConflictError as exc:
                conflict = exc.code
            limit_error = None
            second = _proposal(
                user_id=user_a,
                conversation_id=conversation_id,
                run_id=run_id,
                key='k2',
                content='Вторая тема',
            )
            await repo.create_pending(second, pending_limit=2)
            try:
                await repo.create_pending(
                    _proposal(
                        user_id=user_a,
                        conversation_id=conversation_id,
                        run_id=run_id,
                        key='k3',
                        content='Третья тема',
                    ),
                    pending_limit=2,
                )
            except InvalidCommandError as exc:
                limit_error = exc.details.get('reason')
            racing_a = _proposal(
                user_id=user_a,
                conversation_id=conversation_id,
                run_id=run_id,
                key='race',
                content='Гонка',
            )
            racing_b = _proposal(
                user_id=user_a,
                conversation_id=conversation_id,
                run_id=run_id,
                key='race',
                content='Гонка',
            )
            race_results = await asyncio.gather(
                repo.create_pending(racing_a, pending_limit=10),
                repo.create_pending(racing_b, pending_limit=10),
            )
            pending = await repo.list_pending_for_active_run(
                user_id=user_a,
                conversation_id=conversation_id,
                run_id=run_id,
            )
            foreign_list = await repo.list_pending_for_active_run(
                user_id=user_b,
                conversation_id=conversation_id,
                run_id=run_id,
            )
            foreign_get = await repo.get_for_user(user_id=user_b, proposal_id=first.proposal_id)
            foreign_transition = await repo.transition_pending(
                user_id=user_b,
                proposal_id=first.proposal_id,
                new_status=SteerBranchProposalStatus.DISMISSED,
                now=_NOW,
            )
            found = await repo.find_by_idempotency(user_id=user_a, run_id=run_id, idempotency_key='k1')
            dismissed = await repo.transition_pending(
                user_id=user_a,
                proposal_id=first.proposal_id,
                new_status=SteerBranchProposalStatus.DISMISSED,
                now=_NOW,
            )
            repeat_dismiss = await repo.transition_pending(
                user_id=user_a,
                proposal_id=first.proposal_id,
                new_status=SteerBranchProposalStatus.DISMISSED,
                now=_NOW,
            )
            queue = PostgresRunMessageQueue(pool=pool)
            queued = await queue.enqueue(
                QueuedRunMessage(
                    message_id=run_namespace.name('msg'),
                    run_id=run_id,
                    conversation_id=conversation_id,
                    user_id=user_a,
                    content='Уточнение',
                    created_at=_NOW,
                ),
                idempotency_key='k-msg',
                limit=3,
            )
            found_message = await queue.find_by_idempotency(run_id, 'k-msg')
            missing_message = await queue.find_by_idempotency(run_id, 'missing')
            await queue.cancel_pending(run_id, now=_NOW)
            redacted_error = None
            try:
                await queue.find_by_idempotency(run_id, 'k-msg')
            except InvalidCommandError as exc:
                redacted_error = exc.details.get('reason')
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("UPDATE app.runs SET status = 'completed' WHERE run_id = %s", (run_id,))
            after_terminal = await repo.list_pending_for_active_run(
                user_id=user_a,
                conversation_id=conversation_id,
                run_id=run_id,
            )
            return {
                'created': created,
                'same_id': stored.proposal_id == duplicate.proposal_id,
                'duplicate_created': duplicate_created,
                'conflict': conflict,
                'limit_error': limit_error,
                'race_created': sorted(item[1] for item in race_results),
                'race_id': len({item[0].proposal_id for item in race_results}),
                'pending_ids': {item.proposal_id for item in pending},
                'first_id': first.proposal_id,
                'second_id': second.proposal_id,
                'foreign_list': foreign_list,
                'foreign_get': foreign_get,
                'foreign_transition': foreign_transition,
                'found': found.proposal_id if found is not None else None,
                'dismissed_status': dismissed.status if dismissed is not None else None,
                'dismissed_content': dismissed.content if dismissed is not None else None,
                'dismissed_decided': dismissed.decided_at if dismissed is not None else None,
                'repeat_dismiss': repeat_dismiss,
                'queued_id': found_message.message_id if found_message is not None else None,
                'queued_matches': found_message is not None and found_message.message_id == queued.message_id,
                'missing_message': missing_message,
                'redacted_error': redacted_error,
                'after_terminal': after_terminal,
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 350_smart_steer_triage не применена')

    assert outcome['created'] is True
    assert outcome['same_id'] is True
    assert outcome['duplicate_created'] is False
    assert outcome['conflict'] == 'idempotency_conflict'
    assert outcome['limit_error'] == 'steer_proposal_limit'
    assert outcome['race_created'] == [False, True]
    assert outcome['race_id'] == 1
    assert outcome['pending_ids'] >= {outcome['first_id'], outcome['second_id']}
    assert len(outcome['pending_ids']) == 3
    assert outcome['foreign_list'] == ()
    assert outcome['foreign_get'] is None
    assert outcome['foreign_transition'] is None
    assert outcome['found'] == outcome['first_id']
    assert outcome['dismissed_status'] is SteerBranchProposalStatus.DISMISSED
    assert outcome['dismissed_content'] == ''
    assert outcome['dismissed_decided'] == _NOW
    assert outcome['repeat_dismiss'] is None
    assert outcome['queued_id'] is not None
    assert outcome['queued_matches'] is True
    assert outcome['missing_message'] is None
    assert outcome['redacted_error'] == 'message_redacted'
    assert outcome['after_terminal'] == ()
