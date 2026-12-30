"""Куратор скиллов на PostgreSQL: ownership, unique, lease и атомарная фиксация."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest
from psycopg.errors import CheckViolation

from src.application.skill_curator.dto import (
    PreparedSkillProposal,
    SkillCurationCommit,
    SkillCurationCommitKind,
)
from src.application.user_skills.dto import UserSkillFields
from src.domain.user_storage import skill_proposal_object_key
from src.infrastructure.persistence import PostgresSkillCuratorRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


async def _migration_ready(pool: AsyncConnectionPool[Any]) -> bool:
    """Проверить, что миграция 349 применена."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'SELECT '
            "to_regclass('app.skill_curator_state') IS NOT NULL AS state_ok, "
            "to_regclass('app.skill_curation_jobs') IS NOT NULL AS jobs_ok, "
            "to_regclass('app.skill_proposals') IS NOT NULL AS proposals_ok"
        )
        row = await cur.fetchone()
        return bool(row and row['state_ok'] and row['jobs_ok'] and row['proposals_ok'])


async def _seed_user(pool: AsyncConnectionPool[Any], user_id: str) -> None:
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
            "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
            (user_id, f'{user_id}-login'),
        )


def _register_cleanup(registry: Any, user_ids: Sequence[str]) -> None:
    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.skill_proposals WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.skill_curation_jobs WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.skill_curator_state WHERE user_id = $1', user_id)
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def _fields(name: str = 'План релиза') -> UserSkillFields:
    return UserSkillFields(
        name=name,
        description='Помогает собрать шаги и факты для релиза',
        when_to_use='пользователь готовится к релизу',
        when_not_to_use='нужен разбор конкретной задачи',
        steps=('Собери требования задачи', 'Сопоставь с подтверждёнными фактами'),
        boundaries='Не придумывай факты.',
        verification='Каждый вопрос опирается на факт.',
    )


def _prepared(
    *,
    user_id: str,
    title: str,
    kind: str = 'create',
    target: str | None = None,
    base_revision: str | None = None,
    base_fields: UserSkillFields | None = None,
) -> PreparedSkillProposal:
    fields = _fields(title)
    proposal_id = uuid4()
    fingerprint = f'fp-{proposal_id}'
    return PreparedSkillProposal(
        proposal_id=proposal_id,
        kind=kind,
        target_skill_id=target,
        base_revision=base_revision,
        base_fields=base_fields,
        proposed_fields=fields,
        rationale='Из разговора пользователя.',
        source_conversation_ids=('run-1',),
        proposed_fingerprint=fingerprint,
        dedupe_key=f'{kind}:{target or title}:{fingerprint}',
        object_key=skill_proposal_object_key(user_id, proposal_id),
        rationale_chars=26,
        preview_skill_id=target or 'plan-reliza',
        rendered_preview='# не используется в control plane',
    )


def test_skill_curator_repository_finalize_uniqueness_and_ownership(  # noqa: PLR0915
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Очередь, уникальная активная задача, атомарная фиксация и изоляция владельцев."""
    user_a = run_namespace.user('a')
    user_b = run_namespace.user('b')

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user_a)
            await _seed_user(pool, user_b)
            _register_cleanup(cleanup_registry, [user_a, user_b])
            repo = PostgresSkillCuratorRepository(pool=pool)
            state = await repo.ensure_state(user_id=user_a, now=_NOW)
            assert state.automode_scope == 'patches_only'
            updated = await repo.update_settings(
                user_id=user_a,
                automode_enabled=True,
                automode_scope='create_and_patch',
                automode_min_confidence=0.9,
                curation_paused=False,
                now=_NOW,
            )
            job, created = await repo.enqueue_or_get_active(
                user_id=user_a,
                trigger='manual',
                window_upper_bound=_NOW,
                now=_NOW,
            )
            duplicate_job, duplicate_created = await repo.enqueue_or_get_active(
                user_id=user_a,
                trigger='schedule',
                window_upper_bound=_NOW,
                now=_NOW,
            )
            claimed = await repo.claim_job(job_id=job.job_id, now=_NOW, lease_seconds=60)
            claim_again = await repo.claim_job(job_id=job.job_id, now=_NOW, lease_seconds=60)
            first = _prepared(user_id=user_a, title='План релиза')
            result = await repo.finalize_skill_curation(
                SkillCurationCommit(
                    user_id=user_a,
                    job_id=job.job_id,
                    attempts=claimed.attempts if claimed is not None else -1,
                    proposals=(first,),
                    watermark_created_at=_NOW,
                    watermark_run_id='run-a',
                    now=_NOW,
                )
            )
            stored = await repo.get_proposal(user_id=user_a, proposal_id=first.proposal_id)
            foreign = await repo.get_proposal(user_id=user_b, proposal_id=first.proposal_id)
            foreign_apply = await repo.begin_apply(user_id=user_b, proposal_id=first.proposal_id, now=_NOW)
            applied = await repo.begin_apply(user_id=user_a, proposal_id=first.proposal_id, now=_NOW)
            applied_done = await repo.mark_applied(
                user_id=user_a,
                proposal_id=first.proposal_id,
                applied_mode='manual',
                applied_skill_id='plan-reliza',
                applied_revision='rev-2',
                previous_revision=None,
                now=_NOW,
            )
            rejected = await repo.reject_proposal(user_id=user_a, proposal_id=first.proposal_id, now=_NOW)
            rollback = await repo.begin_rollback(user_id=user_a, proposal_id=first.proposal_id, now=_NOW)
            rolled = await repo.mark_rolled_back(user_id=user_a, proposal_id=first.proposal_id, now=_NOW)
            return {
                'created': created,
                'duplicate_created': duplicate_created,
                'same_job': duplicate_job.job_id == job.job_id,
                'claimed_attempts': claimed.attempts if claimed is not None else None,
                'claim_again': claim_again,
                'result_kind': result.kind,
                'inserted': result.inserted_proposal_ids,
                'first_id': first.proposal_id,
                'stored_status': stored.status if stored is not None else None,
                'stored_dedupe': stored.dedupe_key if stored is not None else None,
                'foreign': foreign,
                'foreign_apply': foreign_apply,
                'applied_before': applied.status if applied is not None else None,
                'applied_after': applied_done.status if applied_done is not None else None,
                'rejected': rejected,
                'rollback_status': rollback.status if rollback is not None else None,
                'rolled_status': rolled.status if rolled is not None else None,
                'state_after': await repo.get_state(user_id=user_a),
                'updated': updated,
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 349_skill_curator не применена')

    assert outcome['created'] is True
    assert outcome['duplicate_created'] is False
    assert outcome['same_job'] is True
    assert outcome['claimed_attempts'] == 1
    assert outcome['claim_again'] is None
    assert outcome['result_kind'] is SkillCurationCommitKind.COMPLETED
    assert outcome['inserted'] == (outcome['first_id'],)
    assert outcome['stored_status'] == 'pending'
    assert outcome['foreign'] is None
    assert outcome['foreign_apply'] is None
    assert outcome['applied_before'] == 'applying'
    assert outcome['applied_after'] == 'applied'
    assert outcome['rejected'] is None
    assert outcome['rollback_status'] == 'rolling_back'
    assert outcome['rolled_status'] == 'rolled_back'
    assert outcome['state_after'].last_curated_run_id == 'run-a'
    assert outcome['updated'].automode_enabled is True
    assert outcome['updated'].automode_scope == 'create_and_patch'
    assert outcome['updated'].automode_min_confidence == pytest.approx(0.9)


def test_skill_curator_finalize_rolls_back_on_insert_failure_and_pause_defers(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Сбой вставки откатывает job/watermark; пауза возвращает job в pending."""
    user = run_namespace.user('atomic')

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return None
            await _seed_user(pool, user)
            _register_cleanup(cleanup_registry, [user])
            repo = PostgresSkillCuratorRepository(pool=pool)
            await repo.ensure_state(user_id=user, now=_NOW)
            job, _created = await repo.enqueue_or_get_active(
                user_id=user,
                trigger='manual',
                window_upper_bound=_NOW,
                now=_NOW,
            )
            claimed = await repo.claim_job(job_id=job.job_id, now=_NOW, lease_seconds=60)
            assert claimed is not None
            bad = _prepared(user_id=user, title='Сломанное')
            bad = replace(bad, kind='invalid-kind')
            error_type = ''
            try:
                await repo.finalize_skill_curation(
                    SkillCurationCommit(
                        user_id=user,
                        job_id=job.job_id,
                        attempts=claimed.attempts,
                        proposals=(bad,),
                        watermark_created_at=_NOW,
                        watermark_run_id='run-bad',
                        now=_NOW,
                    )
                )
            except CheckViolation as exc:
                error_type = type(exc).__name__
            job_after_failure = await repo.get_job(job_id=job.job_id)
            state_after_failure = await repo.get_state(user_id=user)

            paused = await repo.update_settings(
                user_id=user,
                automode_enabled=None,
                automode_scope=None,
                automode_min_confidence=None,
                curation_paused=True,
                now=_NOW + timedelta(seconds=1),
            )
            await repo.claim_job(job_id=job.job_id, now=_NOW + timedelta(seconds=2), lease_seconds=60)
            good = _prepared(user_id=user, title='Пауза')
            paused_result = await repo.finalize_skill_curation(
                SkillCurationCommit(
                    user_id=user,
                    job_id=job.job_id,
                    attempts=claimed.attempts,
                    proposals=(good,),
                    watermark_created_at=_NOW,
                    watermark_run_id='run-paused',
                    now=_NOW + timedelta(seconds=3),
                )
            )
            job_after_paused = await repo.get_job(job_id=job.job_id)
            stored_good = await repo.get_proposal(user_id=user, proposal_id=good.proposal_id)
            return {
                'error_type': error_type,
                'job_status_failure': job_after_failure.status if job_after_failure else None,
                'state_at_failure': state_after_failure,
                'paused': paused.update_paused,
                'paused_result': paused_result.kind,
                'job_status_paused': job_after_paused.status if job_after_paused else None,
                'stored_good': stored_good,
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 349_skill_curator не применена')

    assert outcome['error_type'] == 'CheckViolation'
    assert outcome['job_status_failure'] == 'running'
    assert outcome['state_at_failure'] is not None
    assert outcome['state_at_failure'].last_curated_at is None
    assert outcome['paused'] is True
    assert outcome['paused_result'] is SkillCurationCommitKind.PAUSED
    assert outcome['job_status_paused'] == 'pending'
    assert outcome['stored_good'] is None


def test_skill_curator_due_users_and_window_filter(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Due-скан и окно run'ов исключают research, удалённые разговоры и паузу."""
    due_user = run_namespace.user('due')
    research_user = run_namespace.user('research')
    deleted_user = run_namespace.user('deleted')
    paused_user = run_namespace.user('paused')
    users = (due_user, research_user, deleted_user, paused_user)

    async def _scenario() -> dict[str, Any] | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            if not await _migration_ready(pool):
                return None
            for user_id in users:
                await _seed_user(pool, user_id)
            _register_cleanup(cleanup_registry, users)

            async def _seed_run(
                user_id: str, *, kind: str = 'chat', deleted: bool = False, cls: str = 'interactive'
            ) -> None:
                async with pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        'INSERT INTO app.conversations '
                        '(conversation_id, user_id, thread_id, agent_id, title, conversation_kind, deleted_at) '
                        "VALUES (%s, %s, %s, 'agent', 't', %s, %s) ON CONFLICT (conversation_id) DO NOTHING",
                        (f'{user_id}-conv', user_id, user_id, kind, _NOW if deleted else None),
                    )
                    await cur.execute(
                        'INSERT INTO app.runs '
                        '(run_id, conversation_id, thread_id, user_id, agent_id, status, execution_class, created_at) '
                        "VALUES (%s, %s, %s, %s, 'agent', 'completed', %s, %s)",
                        (f'{user_id}-run', f'{user_id}-conv', user_id, user_id, cls, _NOW - timedelta(hours=1)),
                    )

            await _seed_run(due_user)
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'INSERT INTO app.messages (conversation_id, message_id, run_id, role, content, metadata) '
                    "VALUES (%s, %s, %s, 'user', 'Хочу remote', '{}'::jsonb), "
                    "(%s, %s, %s, 'assistant', 'Принял', '{}'::jsonb), "
                    "(%s, %s, %s, 'user', 'Служебный вход продолжения', '{\"origin\": \"subagent_followup\"}'::jsonb)",
                    (
                        f'{due_user}-conv',
                        f'{due_user}-m1',
                        f'{due_user}-run',
                        f'{due_user}-conv',
                        f'{due_user}-m2',
                        f'{due_user}-run',
                        f'{due_user}-conv',
                        f'{due_user}-m3',
                        f'{due_user}-run',
                    ),
                )
            await _seed_run(research_user, cls='research')
            await _seed_run(deleted_user, deleted=True)
            await _seed_run(paused_user)
            repo = PostgresSkillCuratorRepository(pool=pool)
            await repo.ensure_state(user_id=paused_user, now=_NOW)
            await repo.update_settings(
                user_id=paused_user,
                automode_enabled=None,
                automode_scope=None,
                automode_min_confidence=None,
                curation_paused=True,
                now=_NOW,
            )
            due = await repo.list_due_users(now=_NOW, due_before=_NOW - timedelta(days=30), limit=100)
            runs = await repo.list_runs_for_curation(
                user_id=due_user,
                after_created_at=None,
                after_run_id='',
                upper_bound=_NOW,
                limit=10,
            )
            messages = await repo.list_curation_messages(user_id=due_user, run_ids=[f'{due_user}-run'])
            research_runs = await repo.list_runs_for_curation(
                user_id=research_user,
                after_created_at=None,
                after_run_id='',
                upper_bound=_NOW,
                limit=10,
            )
            deleted_runs = await repo.list_runs_for_curation(
                user_id=deleted_user,
                after_created_at=None,
                after_run_id='',
                upper_bound=_NOW,
                limit=10,
            )
            return {
                'due': due,
                'runs': runs,
                'messages': messages,
                'excluded': research_runs + deleted_runs,
            }
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        pytest.skip('миграция 349_skill_curator не применена')

    assert due_user in outcome['due']
    assert research_user not in outcome['due']
    assert deleted_user not in outcome['due']
    assert paused_user not in outcome['due']
    assert [run.run_id for run in outcome['runs']] == [f'{due_user}-run']
    assert [(message.role, message.content) for message in outcome['messages']] == [
        ('user', 'Хочу remote'),
        ('assistant', 'Принял'),
    ]
    assert outcome['excluded'] == []
