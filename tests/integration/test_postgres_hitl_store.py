"""Интеграционные тесты PostgreSQL-хранилищ журнала операций и durable HITL.

Строки удаляются каскадом через `app.runs` только для запусков текущего прогона.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.application.approvals.dto import Decision, Proposal, ProposalStatus
from src.infrastructure.persistence import PostgresProposalRepository, PostgresWriteOperationJournal

_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалить запуски текущего прогона (операции/предложения/решения уходят каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE run_id LIKE $1', ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed_run(connect: Any, *, run_id: str, conversation: str, user_id: str) -> None:
    """Создать строку запуска (нужна для FK журнала/предложений)."""
    connection = await connect()
    try:
        await connection.execute(
            """
            INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status)
            VALUES ($1, $2, $2, $3, 'agent', 'awaiting_decision')
            ON CONFLICT (run_id) DO NOTHING
            """,
            run_id,
            conversation,
            user_id,
        )
    finally:
        await connection.close()


def test_operation_journal_is_idempotent_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`begin` возвращает существующую операцию, `commit` фиксирует результат один раз."""
    ns = run_namespace
    run_id = ns.run('op')
    conversation = ns.conversation('hitl')
    user_id = ns.user('hitl')

    async def _scenario() -> tuple[bool, bool, bool]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        operation_first = ns.name('op-1')
        operation_second = ns.name('op-2')
        request_id = ns.name('operation-request')
        pool = await pg_pool_factory(max_size=2)
        try:
            journal = PostgresWriteOperationJournal(pool=pool)
            first, created_first = await journal.begin(
                operation_id=operation_first,
                run_id=run_id,
                tool_name='propose_cv_patch',
                payload_hash='hash-1',
                request={'proposal_id': request_id},
                now=_NOW,
            )
            second, created_second = await journal.begin(
                operation_id=operation_second,
                run_id=run_id,
                tool_name='propose_cv_patch',
                payload_hash='hash-1',
                request={'proposal_id': request_id},
                now=_NOW + timedelta(seconds=1),
            )
            committed = await journal.commit(operation_id=first.operation_id, result={'status': 'ok'}, now=_NOW)
            repeat = await journal.commit(operation_id=first.operation_id, result={'status': 'other'}, now=_NOW)
            assert committed is not None
            assert repeat is not None
            return (
                created_first,
                created_second,
                second.operation_id == first.operation_id and committed.result == repeat.result,
            )
        finally:
            await pool.close()

    created_first, created_second, same_result = selector_run(_scenario())

    assert created_first is True
    assert created_second is False
    assert same_result is True


def test_proposal_decision_is_unique_and_atomic_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Одно решение на предложение; повтор не меняет статус и не дублирует decision."""
    ns = run_namespace
    run_id = ns.run('prop')
    conversation = ns.conversation('hitl')
    user_id = ns.user('hitl')
    proposal_id = ns.name('prop')
    duplicate_id = ns.name('prop-duplicate')
    approve_decision = ns.name('dec-approve')
    reject_decision = ns.name('dec-reject')

    async def _scenario() -> tuple[str, str, str, str | None]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals = PostgresProposalRepository(pool=pool)
            proposal = Proposal(
                proposal_id=proposal_id,
                run_id=run_id,
                conversation_id=conversation,
                user_id=user_id,
                profile_id=user_id,
                section='summary',
                before_text='old',
                after_text='new',
                rationale='r',
                base_version=1,
                proposal_hash=ns.name('hash-prop'),
                created_at=_NOW,
                updated_at=_NOW,
            )
            created = await proposals.create(proposal)
            duplicate = await proposals.create(replace(proposal, proposal_id=duplicate_id))
            assert created.proposal_id == duplicate.proposal_id == proposal_id

            decision = Decision(
                decision_id=approve_decision,
                proposal_id=proposal_id,
                actor_id=user_id,
                decision='approve',
                comment='',
                created_at=_NOW,
            )
            approved = await proposals.decide(decision=decision, now=_NOW)
            # Повтор того же решения (UI может нажать дважды) не должен менять статус.
            repeat = await proposals.decide(
                decision=Decision(
                    decision_id=reject_decision,
                    proposal_id=proposal_id,
                    actor_id=user_id,
                    decision='reject',
                    comment='',
                    created_at=_NOW,
                ),
                now=_NOW + timedelta(seconds=1),
            )
            stored_decision = await proposals.get_decision(proposal_id)
            return (
                approved.status.value if approved else '',
                repeat.status.value if repeat else '',
                stored_decision.decision if stored_decision else '',
                stored_decision.actor_id if stored_decision else None,
            )
        finally:
            await pool.close()

    approved_status, repeat_status, decision_value, actor = selector_run(_scenario())

    assert approved_status == ProposalStatus.APPROVED.value
    assert repeat_status == ProposalStatus.APPROVED.value
    assert decision_value == 'approve'
    assert actor == user_id


def test_proposals_batch_roundtrip_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`batch_id`/`action_index` сохраняются и читаются в порядке action_requests."""
    ns = run_namespace
    run_id = ns.run('batch')
    conversation = ns.conversation('hitl')
    user_id = ns.user('hitl')
    batch_id = ns.name('batch')
    proposal_ids = [f'{ns.name("prop-batch")}-{index}' for index in range(2)]

    async def _scenario() -> tuple[list[int], list[str], int, list[str]]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals = PostgresProposalRepository(pool=pool)
            for index, section in enumerate(('summary', 'title')):
                await proposals.create(
                    Proposal(
                        proposal_id=proposal_ids[index],
                        run_id=run_id,
                        conversation_id=conversation,
                        user_id=user_id,
                        profile_id=user_id,
                        section=section,
                        before_text='old',
                        after_text=f'new-{index}',
                        rationale='r',
                        base_version=1,
                        proposal_hash=f'{ns.name("hash-batch")}-{index}',
                        batch_id=batch_id,
                        action_index=index,
                        created_at=_NOW,
                        updated_at=_NOW,
                    )
                )
            items = await proposals.list_by_batch(run_id=run_id, batch_id=batch_id)
            pending = await proposals.find_pending_by_batch(run_id=run_id, batch_id=batch_id)
            by_run = await proposals.list_by_run(run_id=run_id)
            return (
                [item.action_index for item in items],
                [item.section for item in items],
                len(pending),
                [item.proposal_id for item in by_run],
            )
        finally:
            await pool.close()

    indexes, sections, pending, by_run_ids = selector_run(_scenario())

    assert indexes == [0, 1]
    assert sections == ['summary', 'title']
    assert pending == 2
    assert by_run_ids == proposal_ids


def test_expire_pending_proposals_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """`list_pending_for_user`/`expire_pending_by_run` гасят pending своего запуска идемпотентно."""
    ns = run_namespace
    run_id = ns.run('expire')
    conversation = ns.conversation('hitl')
    user_id = ns.user('hitl')
    batch_id = ns.name('batch-expire')

    async def _scenario() -> tuple[int, int, list[str], int]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals = PostgresProposalRepository(pool=pool)
            for index in range(2):
                await proposals.create(
                    Proposal(
                        proposal_id=f'{ns.name("prop-expire")}-{index}',
                        run_id=run_id,
                        conversation_id=conversation,
                        user_id=user_id,
                        profile_id=user_id,
                        section='summary',
                        before_text='old',
                        after_text=f'new-{index}',
                        rationale='r',
                        base_version=1,
                        proposal_hash=f'{ns.name("hash-expire")}-{index}',
                        batch_id=batch_id,
                        action_index=index,
                        created_at=_NOW,
                        updated_at=_NOW,
                    )
                )
            pending = await proposals.list_pending_for_user(user_id=user_id, limit=10)
            expired = await proposals.expire_pending_by_run(run_id=run_id, now=_NOW)
            repeat = await proposals.expire_pending_by_run(run_id=run_id, now=_NOW)
            items = await proposals.list_by_batch(run_id=run_id, batch_id=batch_id)
            return len(pending), expired, [item.status.value for item in items], repeat
        finally:
            await pool.close()

    pending_count, expired, statuses, repeat = selector_run(_scenario())

    assert pending_count == 2
    assert expired == 2
    assert statuses == ['expired', 'expired']
    assert repeat == 0


def test_pending_proposals_are_scoped_by_user_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Очередь решений в PostgreSQL не отдаёт чужие pending-предложения."""
    ns = run_namespace
    run_id = ns.run('queue')
    conversation = ns.conversation('hitl')
    user_id = ns.user('hitl')
    foreign_user = ns.user('other')
    own_proposal = ns.name('prop-queue-own')
    foreign_proposal = ns.name('prop-queue-foreign')

    async def _scenario() -> list[str]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals = PostgresProposalRepository(pool=pool)
            for index, (proposal_id, owner) in enumerate(((own_proposal, user_id), (foreign_proposal, foreign_user))):
                await proposals.create(
                    Proposal(
                        proposal_id=proposal_id,
                        run_id=run_id,
                        conversation_id=conversation,
                        user_id=owner,
                        profile_id=owner,
                        section='summary',
                        before_text='old',
                        after_text='new',
                        rationale='r',
                        base_version=1,
                        proposal_hash=f'{ns.name("hash-queue")}-{index}',
                        batch_id=f'{ns.name("batch-queue")}-{index}',
                        action_index=0,
                        created_at=_NOW,
                        updated_at=_NOW,
                    )
                )
            rows = await proposals.list_pending_for_user(user_id=user_id, limit=10)
            return [row.proposal_id for row in rows]
        finally:
            await pool.close()

    proposal_ids = selector_run(_scenario())

    assert proposal_ids == [own_proposal]


def test_batch_decisions_match_single_lookups_on_postgres(
    run_namespace: Any,
    asyncpg_connect: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Пакетное чтение решений отдаёт те же записи, что одиночные, и не раскрывает чужие."""
    ns = run_namespace
    run_id = ns.run('decisions-batch')
    conversation = ns.conversation('hitl')
    user_id = ns.user('hitl')
    decided_ids = [ns.name('prop-batch-a'), ns.name('prop-batch-b')]
    pending_id = ns.name('prop-batch-pending')

    async def _scenario() -> dict[str, Any]:
        await _seed_run(asyncpg_connect, run_id=run_id, conversation=conversation, user_id=user_id)
        _register_cleanup(cleanup_registry, ns)
        pool = await pg_pool_factory(max_size=2)
        try:
            proposals = PostgresProposalRepository(pool=pool)
            for index, proposal_id in enumerate([*decided_ids, pending_id]):
                await proposals.create(
                    Proposal(
                        proposal_id=proposal_id,
                        run_id=run_id,
                        conversation_id=conversation,
                        user_id=user_id,
                        profile_id=user_id,
                        section='summary',
                        before_text='old',
                        after_text=f'new-{index}',
                        rationale='r',
                        base_version=1,
                        proposal_hash=ns.name(f'hash-batch-{index}'),
                        batch_id=ns.name('batch-decisions'),
                        action_index=index,
                        created_at=_NOW,
                        updated_at=_NOW,
                    )
                )
            for index, proposal_id in enumerate(decided_ids):
                await proposals.decide(
                    decision=Decision(
                        decision_id=ns.name(f'dec-batch-{index}'),
                        proposal_id=proposal_id,
                        actor_id=user_id,
                        decision='approve' if index == 0 else 'reject',
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            batch = await proposals.get_decisions([*decided_ids, pending_id, ns.name('missing')])
            single = {proposal_id: await proposals.get_decision(proposal_id) for proposal_id in decided_ids}
            return {
                'batch': batch,
                'single': single,
                'pending_present': pending_id in batch,
                'missing_present': ns.name('missing') in batch,
            }
        finally:
            await pool.close()

    result = selector_run(_scenario())

    assert result['batch'] == result['single']
    assert [result['batch'][proposal_id].decision for proposal_id in decided_ids] == ['approve', 'reject']
    assert result['pending_present'] is False
    assert result['missing_present'] is False
