"""SpeculativeFork на PostgreSQL: миграция 353, ownership, CAS, скрытость и adopt."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord
from src.domain.speculative_fork import BranchStrategy, ForkAdvice, ForkGroupKind, ForkGroupStatus
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresForkGroupRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что миграция 353 применена."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT to_regclass('app.fork_groups') IS NOT NULL "
            "AND to_regclass('app.fork_group_branches') IS NOT NULL AS ok"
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
    title: str,
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title, created_at, updated_at) '
            "VALUES (%s, %s, %s, 'assistant', %s, %s, %s) ON CONFLICT (conversation_id) DO NOTHING",
            (conversation_id, user_id, conversation_id, title, _NOW, _NOW),
        )


async def _seed_run(
    pool: AsyncConnectionPool[Any],
    *,
    run_id: str,
    conversation_id: str,
    user_id: str,
    execution_class: str = 'speculative_fork',
    status: str = 'accepted',
) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, execution_class, created_at, updated_at) '
            "VALUES (%s, %s, %s, %s, 'speculative_fork_assistant', %s, %s, %s, %s) ON CONFLICT (run_id) DO NOTHING",
            (run_id, conversation_id, conversation_id, user_id, status, execution_class, _NOW, _NOW),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.fork_groups WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_fork_groups_postgres_ownership_cas_hidden_and_adopt(  # noqa: PLR0915 - линейный интеграционный сценарий
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Владелец A/B, идемпотентность, CAS-арбитраж, скрытость веток и adopt."""
    user_a = run_namespace.user('a')
    user_b = run_namespace.user('b')
    source_conv = run_namespace.conversation('source')
    source_run = run_namespace.run('source')
    proposal_run = run_namespace.run('proposal')
    branch_convs = (run_namespace.conversation('b0'), run_namespace.conversation('b1'))
    branch_runs = (run_namespace.run('b0'), run_namespace.run('b1'))
    source_title = run_namespace.name('source-title')
    branch_titles = (run_namespace.name('branch-zero'), run_namespace.name('branch-one'))

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=4)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            await _seed_conversation(pool, conversation_id=source_conv, user_id=user_a, title=source_title)
            for branch_conv, title in zip(branch_convs, branch_titles, strict=True):
                await _seed_conversation(pool, conversation_id=branch_conv, user_id=user_a, title=title)
            await _seed_run(
                pool,
                run_id=source_run,
                conversation_id=source_conv,
                user_id=user_a,
                execution_class='interactive',
                status='completed',
            )
            await _seed_run(
                pool,
                run_id=proposal_run,
                conversation_id=source_conv,
                user_id=user_a,
                execution_class='interactive',
                status='completed',
            )
            for branch_conv, branch_run in zip(branch_convs, branch_runs, strict=True):
                await _seed_run(pool, run_id=branch_run, conversation_id=branch_conv, user_id=user_a)
            repo = PostgresForkGroupRepository(pool=pool)
            group_id = str(uuid4())
            group = ForkGroupRecord(
                group_id=group_id,
                user_id=user_a,
                source_conversation_id=source_conv,
                source_run_id=source_run,
                kind=ForkGroupKind.SPECULATIVE,
                status=ForkGroupStatus.RUNNING,
                suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
                confidence=0.9,
                source_title=source_title,
                source_excerpt='краткая выдержка',
                created_at=_NOW,
                updated_at=_NOW,
            )
            created, added = await repo.create_group(group)
            duplicate, duplicate_added = await repo.create_group(group)
            branches = []
            branch_added_flags = []
            for index, (branch_conv, branch_run) in enumerate(zip(branch_convs, branch_runs, strict=True)):
                branch = ForkBranchRecord(
                    branch_id=str(uuid4()),
                    group_id=group_id,
                    branch_index=index,
                    conversation_id=branch_conv,
                    run_id=branch_run,
                    strategy=BranchStrategy.DIRECT if index == 0 else BranchStrategy.ALTERNATIVE,
                    created_at=_NOW,
                )
                stored_branch, branch_added = await repo.add_branch(branch)
                branches.append(stored_branch)
                branch_added_flags.append(branch_added)
            conversations = PostgresConversationRepository(pool=pool)
            read_model = PostgresConversationReadModel(pool=pool)
            hidden_list = {item.conversation_id for item in await conversations.list_for_user(user_id=user_a, limit=50)}
            hidden_search = {
                hit.conversation_id
                for hit in await read_model.search_conversations_by_title(
                    user_id=user_a,
                    title_pattern=f'%{run_namespace.token}%',
                    limit=50,
                )
            }
            direct_branch = await conversations.get(branch_convs[0])
            foreign_group = await repo.get_for_user(user_id=user_b, group_id=group_id)
            foreign_list = await repo.list_for_conversation(
                user_id=user_b,
                conversation_id=source_conv,
                limit=50,
            )
            foreign_adopt = await repo.adopt_branch(
                user_id=user_b,
                group_id=group_id,
                branch_id=branches[0].branch_id,
                now=_NOW,
            )
            claimed = await repo.claim_adjudication(group_id, now=_NOW)
            second_claim = await repo.claim_adjudication(group_id, now=_NOW)
            decided = await repo.complete_adjudication(
                group_id,
                status=ForkGroupStatus.DECIDED,
                winner_branch_id=branches[0].branch_id,
                adjudication={'outcome': 'winner', 'winner_index': 0, 'reason': 'reverse_consistent'},
                now=_NOW,
            )
            adopted = await repo.adopt_branch(
                user_id=user_a,
                group_id=group_id,
                branch_id=branches[0].branch_id,
                now=_NOW,
            )
            adopted_again = await repo.adopt_branch(
                user_id=user_a,
                group_id=group_id,
                branch_id=branches[0].branch_id,
                now=_NOW,
            )
            visible_list = {
                item.conversation_id for item in await conversations.list_for_user(user_id=user_a, limit=50)
            }
            visible_search = {
                hit.conversation_id
                for hit in await read_model.search_conversations_by_title(
                    user_id=user_a,
                    title_pattern=f'%{run_namespace.token}%',
                    limit=50,
                )
            }
            proposal_id = str(uuid4())
            proposal = ForkGroupRecord(
                group_id=proposal_id,
                user_id=user_a,
                source_conversation_id=source_conv,
                source_run_id=proposal_run,
                kind=ForkGroupKind.PROPOSAL,
                status=ForkGroupStatus.PROPOSED,
                suggestion=ForkAdvice.PROPOSE_FORK,
                created_at=_NOW,
                updated_at=_NOW,
            )
            proposal_created, proposal_is_new = await repo.create_group(proposal)
            dismissed = await repo.resolve_proposal(user_id=user_a, group_id=proposal_id, action='dismiss', now=_NOW)
            repeat_resolve = await repo.resolve_proposal(
                user_id=user_a, group_id=proposal_id, action='accept', now=_NOW
            )
            foreign_resolve = await repo.resolve_proposal(
                user_id=user_b, group_id=proposal_id, action='accept', now=_NOW
            )
            race_group_id = str(uuid4())
            await repo.create_group(
                ForkGroupRecord(
                    group_id=race_group_id,
                    user_id=user_a,
                    source_conversation_id=source_conv,
                    source_run_id=run_namespace.run('race'),
                    kind=ForkGroupKind.PROPOSAL,
                    status=ForkGroupStatus.PROPOSED,
                    suggestion=ForkAdvice.PROPOSE_FORK,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            race = await asyncio.gather(
                repo.resolve_proposal(user_id=user_a, group_id=race_group_id, action='accept', now=_NOW),
                repo.resolve_proposal(user_id=user_a, group_id=race_group_id, action='dismiss', now=_NOW),
            )
            return {
                'created': created.group_id == group_id,
                'added': added,
                'duplicate_same': duplicate.group_id == group_id,
                'duplicate_added': duplicate_added,
                'branch_added_flags': branch_added_flags,
                'branches': len(branches),
                'hidden_list': hidden_list,
                'hidden_search': hidden_search,
                'source_conv': source_conv,
                'branch_convs': set(branch_convs),
                'direct_branch': direct_branch is not None,
                'foreign_group': foreign_group,
                'foreign_list': foreign_list,
                'foreign_adopt': foreign_adopt,
                'claimed': claimed.status if claimed is not None else None,
                'second_claim': second_claim,
                'decided': decided.status if decided is not None else None,
                'winner': decided.winner_branch_id if decided is not None else None,
                'adopted_at': adopted[1].adopted_at if adopted is not None else None,
                'adopted_again_at': adopted_again[1].adopted_at if adopted_again is not None else None,
                'visible_list': visible_list,
                'visible_search': visible_search,
                'proposal_status': proposal_created.status,
                'proposal_is_new': proposal_is_new,
                'dismissed_status': dismissed.status if dismissed is not None else None,
                'repeat_resolve': repeat_resolve,
                'foreign_resolve': foreign_resolve,
                'race_resolved': [item.status.value if item is not None else None for item in race],
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 353_fork_groups не применена')

    assert outcome['created'] is True
    assert outcome['added'] is True
    assert outcome['duplicate_same'] is True
    assert outcome['duplicate_added'] is False
    assert outcome['branches'] == 2
    assert outcome['branch_added_flags'] == [True, True]
    assert outcome['hidden_list'] == {outcome['source_conv']}
    assert outcome['hidden_search'] == {outcome['source_conv']}
    assert outcome['direct_branch'] is True
    assert outcome['foreign_group'] is None
    assert outcome['foreign_list'] == ()
    assert outcome['foreign_adopt'] is None
    assert outcome['claimed'] is ForkGroupStatus.ADJUDICATING
    assert outcome['second_claim'] is None
    assert outcome['decided'] is ForkGroupStatus.DECIDED
    assert outcome['winner'] is not None
    assert outcome['adopted_at'] == _NOW
    assert outcome['adopted_again_at'] == _NOW
    assert outcome['visible_list'] == {outcome['source_conv'], branch_convs[0]}
    assert outcome['visible_search'] == {outcome['source_conv'], branch_convs[0]}
    assert outcome['proposal_status'] is ForkGroupStatus.PROPOSED
    assert outcome['proposal_is_new'] is True
    assert outcome['dismissed_status'] is ForkGroupStatus.DISMISSED
    assert outcome['repeat_resolve'] is None
    assert outcome['foreign_resolve'] is None
    assert outcome['race_resolved'].count(None) == 1
    assert {item for item in outcome['race_resolved'] if item is not None} <= {'accepted', 'dismissed'}
