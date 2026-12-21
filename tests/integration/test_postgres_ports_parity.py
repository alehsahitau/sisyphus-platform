"""Parity-порты: один сценарий на in-memory двойнике и на PostgreSQL.

Проверяются пользовательские порты вне базового среза: цели, уведомления,
оценки ответов, ссылки на разговор, durable HITL с UoW, каталог LLM-провайдеров
и очередь memory jobs. Ожидания записаны один раз и не ветвятся по backend:
расхождение — дефект двойника или адаптера, а не повод ослабить проверку.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from psycopg.errors import UniqueViolation

from src.application.approvals.dto import Decision, OperationStatus, Proposal, ProposalStatus
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.conversations.dto import (
    ConversationRecord,
    ConversationShareRecord,
    MessageFeedbackRecord,
)
from src.application.errors import (
    AlreadyResolvedError,
    ForbiddenError,
    InvalidCommandError,
    NotFoundError,
    VersionConflictError,
)
from src.application.events import RunStatus
from src.application.memory.dto import MEMORY_JOB_MAX_ATTEMPTS, MemoryJob
from src.application.notifications.dto import NotificationCursor
from src.application.runs.dto import RunRecord
from src.domain.goal import Goal, GoalStatus
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind
from tests.support.storage import PARITY_BACKENDS, ParityBackend, parity_storage

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.bootstrap.factories.storage import StorageBundle

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_OLD_TEXT = 'Старое значение.'
_NEW_TEXT = 'Новое значение.'


def _db_fixtures(backend: str, request: pytest.FixtureRequest) -> tuple[Any, Any]:
    """Подтянуть DB-fixtures только для postgres-параметра.

    Memory-параметр исполняется без PostgreSQL, поэтому фабрика пула не должна
    запрашиваться до ветвления по backend.
    """
    if backend == 'memory':
        return None, None
    return request.getfixturevalue('pg_pool_factory'), request.getfixturevalue('cleanup_registry')


def _register_cleanup(registry: Any, ns: Any, *statements: str) -> None:
    """Удалить строки только текущего прогона по `ns.like`."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for statement in statements:
                await connection.execute(statement, ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _ensure_users(connect: Any, *user_ids: str) -> None:
    """Создать пользователей прогона для таблиц с FK на `app.users`."""
    connection = await connect()
    try:
        for user_id in user_ids:
            await connection.execute(
                'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
                "VALUES ($1, $1, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
                user_id,
            )
    finally:
        await connection.close()


def _goal(*, ns: Any, user_id: str, conversation_id: str, suffix: str, created_at: datetime) -> Goal:
    """Собрать цель в статусе `draft` с управляемым временем."""
    return Goal(
        goal_id=ns.name(suffix),
        user_id=user_id,
        conversation_id=conversation_id,
        agent_id='assistant',
        title='Цель',
        result_contract='Подготовить результат',
        profile_version=1,
        created_at=created_at,
        updated_at=created_at,
    )


def _run_record(
    *,
    ns: Any,
    user_id: str,
    conversation_id: str,
    suffix: str,
    created_at: datetime,
    key: str | None = None,
) -> RunRecord:
    """Собрать запись запуска для FK-зависимых портов и charge_run."""
    return RunRecord(
        run_id=ns.run(suffix),
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=user_id,
        agent_id='assistant',
        idempotency_key=key,
        created_at=created_at,
        updated_at=created_at,
    )


def _notification(*, notification_id: str, user_id: str, created_at: datetime) -> Notification:
    """Собрать уведомление владельца с нужным временем."""
    return Notification(
        notification_id=notification_id,
        user_id=user_id,
        kind=NotificationKind.GOAL_READY,
        artifact_type=NotificationArtifactType.GOAL,
        artifact_id='goal-1',
        created_at=created_at,
    )


def _proposal(
    *,
    proposal_id: str,
    run_id: str,
    conversation_id: str,
    user_id: str,
    before_text: str,
    created_at: datetime,
    batch_id: str = '',
    action_index: int = 0,
) -> Proposal:
    """Собрать pending-предложение правки summary с уникальным хэшем по id."""
    return Proposal(
        proposal_id=proposal_id,
        run_id=run_id,
        conversation_id=conversation_id,
        user_id=user_id,
        profile_id=user_id,
        section='mcp_tool',
        before_text=before_text,
        after_text=_NEW_TEXT,
        rationale='уточнение',
        base_version=1,
        proposal_hash=f'hash-{proposal_id}',
        batch_id=batch_id,
        action_index=action_index,
        created_at=created_at,
        updated_at=created_at,
    )


def _provider(*, provider_id: str, user_id: str, created_at: datetime, label: str = 'OpenCode Zen') -> UserLLMProvider:
    """Собрать пользовательского LLM-провайдера без секрета."""
    return UserLLMProvider(
        provider_id=provider_id,
        user_id=user_id,
        label=label,
        base_url='https://opencode.ai/zen/v1',
        compatibility=LLMCompatibility.OPENAI_CHAT,
        default_model='glm-5.3',
        models=('glm-5.3', 'kimi-k3'),
        created_at=created_at,
        updated_at=created_at,
    )


def _job(*, job_id: UUID, user_id: str, segment: str, created_at: datetime) -> MemoryJob:
    """Собрать memory job для очереди extraction."""
    return MemoryJob(
        job_id=job_id,
        user_id=user_id,
        source_segment_id=segment,
        memory_epoch=0,
        created_at=created_at,
        updated_at=created_at,
    )


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_goal_repository_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Одна открытая цель на разговор, optimistic save, порядок списка и charge_run."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:
        goals = storage.goals
        runs = storage.runs
        owner = ns.user('ports-goals')
        stranger = ns.user('ports-goals-other')
        conv_one = ns.conversation('ports-goals-1')
        conv_two = ns.conversation('ports-goals-2')
        conv_run = ns.conversation('ports-goals-run')
        conv_stranger = ns.conversation('ports-goals-stranger')
        prefix = ns.name('')

        # Arrange: повтор по goal_id идемпотентен, вторая открытая цель разговора — конфликт.
        first = _goal(ns=ns, user_id=owner, conversation_id=conv_one, suffix='goal-1', created_at=_NOW)
        created = await goals.create(first)
        assert created.goal_id == first.goal_id
        repeated = await goals.create(replace(first, title='Другой заголовок'))
        assert repeated.goal_id == first.goal_id
        assert repeated.title == first.title
        with pytest.raises(VersionConflictError):
            await goals.create(
                _goal(ns=ns, user_id=owner, conversation_id=conv_one, suffix='goal-dup', created_at=_NOW)
            )
        open_goal = await goals.find_open_by_conversation(conv_one)
        assert open_goal is not None
        assert open_goal.goal_id == first.goal_id

        # Act: переход статуса оптимистичен, а устаревший ожидаемый статус отклоняется.
        started = await goals.save(first.with_status(GoalStatus.RUNNING), expected_status=GoalStatus.DRAFT)
        assert started.status is GoalStatus.RUNNING
        with pytest.raises(VersionConflictError):
            await goals.save(started.with_status(GoalStatus.PAUSED), expected_status=GoalStatus.DRAFT)
        stored = await goals.get(first.goal_id)
        assert stored is not None
        assert stored.status is GoalStatus.RUNNING

        # Arrange: running-цель давно не обновлялась и попадает в выборку сверки.
        old_time = _NOW - timedelta(minutes=30)
        stuck_goal = await goals.save(replace(started, updated_at=old_time), expected_status=GoalStatus.RUNNING)
        stuck = await goals.list_stuck_running(updated_before=_NOW - timedelta(minutes=10), limit=50)
        assert [item.goal_id for item in stuck if item.goal_id.startswith(prefix)] == [stuck_goal.goal_id]

        # Arrange: вторая цель владельца новее первой, у чужого пользователя своя цель.
        later = await goals.create(
            _goal(
                ns=ns,
                user_id=owner,
                conversation_id=conv_two,
                suffix='goal-2',
                created_at=_NOW + timedelta(minutes=1),
            )
        )
        foreign = await goals.create(
            _goal(
                ns=ns,
                user_id=stranger,
                conversation_id=conv_stranger,
                suffix='goal-stranger',
                created_at=_NOW,
            )
        )
        assert [item.goal_id for item in await goals.list_for_user(user_id=owner, limit=10)] == [
            later.goal_id,
            first.goal_id,
        ]
        assert [item.goal_id for item in await goals.list_for_user(user_id=owner, limit=1)] == [later.goal_id]
        assert [item.goal_id for item in await goals.list_for_user(user_id=stranger, limit=10)] == [foreign.goal_id]

        # Act: расход запуска начисляется цели ровно один раз.
        run = _run_record(
            ns=ns,
            user_id=owner,
            conversation_id=conv_run,
            suffix='goal-run',
            created_at=_NOW,
            key=ns.name('goal-key'),
        )
        await runs.accept_with_input(run=run, prompt='ход цели', fingerprint=ns.name('goal-fp'))
        assert (
            await goals.charge_run(goal_id=stuck_goal.goal_id, run_id=run.run_id, tokens=10, cost_usd=0.5, wall_sec=3)
            is True
        )
        assert (
            await goals.charge_run(goal_id=stuck_goal.goal_id, run_id=run.run_id, tokens=10, cost_usd=0.5, wall_sec=3)
            is False
        )
        charged = await goals.get(stuck_goal.goal_id)
        assert charged is not None
        assert charged.budget.consumed_tokens == 10
        assert charged.budget.consumed_cost_usd == 0.5
        assert charged.budget.consumed_wall_sec == 3

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(
                registry,
                ns,
                'DELETE FROM app.runs WHERE user_id LIKE $1',
                'DELETE FROM app.goals WHERE user_id LIKE $1',
            )
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_notification_repository_parity(
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Порядок, курсор, идемпотентное прочтение и изоляция владельца."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:
        notifications = storage.notifications
        owner = ns.user('ports-notify')
        stranger = ns.user('ports-notify-other')

        # Arrange: три записи владельца с разным временем и одна чужая.
        first = _notification(
            notification_id=ns.name('ntf-1'),
            user_id=owner,
            created_at=_NOW - timedelta(minutes=20),
        )
        second = _notification(
            notification_id=ns.name('ntf-2'),
            user_id=owner,
            created_at=_NOW - timedelta(minutes=10),
        )
        third = _notification(notification_id=ns.name('ntf-3'), user_id=owner, created_at=_NOW)
        foreign = _notification(notification_id=ns.name('ntf-foreign'), user_id=stranger, created_at=_NOW)
        for item in (first, second, third, foreign):
            assert (await notifications.create(item)).notification_id == item.notification_id
        repeated = await notifications.create(replace(first, created_at=_NOW))
        assert repeated.created_at == first.created_at

        # Act: страница идёт от новых к старым, курсор продолжает без пересечения.
        page = await notifications.list_for_user(user_id=owner, limit=2)
        assert [item.notification_id for item in page] == [third.notification_id, second.notification_id]
        cursor = NotificationCursor(created_at=page[-1].created_at, notification_id=page[-1].notification_id)
        rest = await notifications.list_for_user(user_id=owner, limit=2, cursor=cursor)
        assert [item.notification_id for item in rest] == [first.notification_id]
        assert await notifications.list_for_user(user_id=owner, limit=0) == ()

        # Assert: счётчик и прочтение ограничены владельцем и идемпотентны.
        assert await notifications.count_unread(user_id=owner) == 3
        assert await notifications.count_unread(user_id=stranger) == 1
        assert await notifications.mark_read(user_id=owner, notification_id=first.notification_id, now=_NOW) is True
        assert (
            await notifications.mark_read(
                user_id=owner,
                notification_id=first.notification_id,
                now=_NOW + timedelta(minutes=1),
            )
            is True
        )
        assert await notifications.mark_read(user_id=stranger, notification_id=first.notification_id, now=_NOW) is False
        assert await notifications.mark_read(user_id=owner, notification_id=ns.name('ntf-missing'), now=_NOW) is False
        read_items = await notifications.list_for_user(user_id=owner, limit=10)
        read_first = next(item for item in read_items if item.notification_id == first.notification_id)
        assert read_first.read_at == _NOW
        assert await notifications.count_unread(user_id=owner) == 2
        assert await notifications.count_unread(user_id=stranger) == 1
        assert await notifications.mark_all_read(user_id=owner, now=_NOW) == 2
        assert await notifications.mark_all_read(user_id=owner, now=_NOW) == 0
        assert await notifications.count_unread(user_id=owner) == 0
        assert await notifications.count_unread(user_id=stranger) == 1

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.notifications WHERE user_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_message_feedback_repository_parity(
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Upsert по паре `(conversation_id, run_id)`, снятие и фильтр владельца."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:
        feedback = storage.feedback
        conversations = storage.conversations
        owner = ns.user('ports-feedback')
        stranger = ns.user('ports-feedback-other')
        conversation = ns.conversation('ports-feedback')
        await conversations.upsert(
            ConversationRecord(conversation_id=conversation, user_id=owner, thread_id=conversation, title='Чат'),
            now=_NOW,
        )
        run_one = ns.run('ports-feedback-1')
        run_two = ns.run('ports-feedback-2')

        # Arrange: первая оценка запоминает время создания.
        record = MessageFeedbackRecord(
            conversation_id=conversation,
            run_id=run_one,
            user_id=owner,
            rating=1,
            created_at=_NOW,
        )
        stored = await feedback.upsert(record, now=_NOW)
        assert stored.rating == 1
        assert stored.created_at == _NOW

        # Act: смена оценки обновляет rating и updated_at, но сохраняет created_at.
        updated = await feedback.upsert(
            replace(record, rating=-1),
            now=_NOW + timedelta(minutes=1),
        )
        assert updated.rating == -1
        assert updated.created_at == _NOW
        assert updated.updated_at == _NOW + timedelta(minutes=1)
        await feedback.upsert(
            MessageFeedbackRecord(
                conversation_id=conversation,
                run_id=run_two,
                user_id=owner,
                rating=1,
            ),
            now=_NOW + timedelta(minutes=2),
        )
        assert await feedback.list_for_conversation(conversation_id=conversation, user_id=owner) == {
            run_one: -1,
            run_two: 1,
        }
        assert await feedback.list_for_conversation(conversation_id=conversation, user_id=stranger) == {}

        # Assert: чужая оценка не снимается, своя снимается.
        await feedback.delete(conversation_id=conversation, run_id=run_one, user_id=stranger)
        assert await feedback.list_for_conversation(conversation_id=conversation, user_id=owner) == {
            run_one: -1,
            run_two: 1,
        }
        await feedback.delete(conversation_id=conversation, run_id=run_one, user_id=owner)
        assert await feedback.list_for_conversation(conversation_id=conversation, user_id=owner) == {run_two: 1}
        await feedback.delete(conversation_id=conversation, run_id=run_one, user_id=owner)

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.conversations WHERE conversation_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_conversation_share_store_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Метаданные ссылки и ACL: хеш вместо токена, продление, отзыв и истечение."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:
        shares = storage.shares
        conversations = storage.conversations
        owner = ns.user('ports-share')
        stranger = ns.user('ports-share-other')
        conv_owner = ns.conversation('ports-share-owner')
        conv_other = ns.conversation('ports-share-other')
        for conversation_id, user_id in ((conv_owner, owner), (conv_other, owner)):
            await conversations.upsert(
                ConversationRecord(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    thread_id=conversation_id,
                    title='Чат',
                ),
                now=_NOW,
            )
        hash_one = ns.name('hash-1')
        hash_two = ns.name('hash-2')
        hash_expired = ns.name('hash-expired')
        hash_other = ns.name('hash-other')

        def _record(
            share_id: str,
            conversation_id: str,
            created_at: datetime,
            expires_at: datetime,
        ) -> ConversationShareRecord:
            return ConversationShareRecord(
                share_id=share_id,
                conversation_id=conversation_id,
                owner_user_id=owner,
                snapshot_seq=2,
                created_at=created_at,
                expires_at=expires_at,
            )

        # Arrange: активные, истёкшая и ссылка другого разговора.
        share_one = await shares.create(
            _record(ns.name('share-1'), conv_owner, _NOW, _NOW + timedelta(hours=24)),
            token_hash=hash_one,
        )
        share_two = await shares.create(
            _record(ns.name('share-2'), conv_owner, _NOW + timedelta(minutes=1), _NOW + timedelta(hours=24)),
            token_hash=hash_two,
        )
        share_expired = await shares.create(
            _record(ns.name('share-expired'), conv_owner, _NOW + timedelta(minutes=2), _NOW - timedelta(seconds=1)),
            token_hash=hash_expired,
        )
        share_other = await shares.create(
            _record(ns.name('share-other'), conv_other, _NOW, _NOW + timedelta(hours=24)),
            token_hash=hash_other,
        )
        with pytest.raises(InvalidCommandError):
            await shares.create(
                _record(ns.name('share-collision'), conv_owner, _NOW, _NOW + timedelta(hours=24)),
                token_hash=hash_one,
            )

        # Assert: чтение только по хешу, срез и порядок списка не зависят от backend.
        assert await shares.get_by_token_hash(hash_one) is not None
        assert await shares.get_by_token_hash(ns.name('hash-unknown')) is None
        listed = await shares.list_for_conversation(conv_owner)
        assert [item.share_id for item in listed] == [
            share_expired.share_id,
            share_two.share_id,
            share_one.share_id,
        ]

        # Act: продление доступно только владельцу и только неотозванной ссылке.
        new_expiry = _NOW + timedelta(hours=48)
        assert (
            await shares.extend(
                share_id=share_one.share_id,
                conversation_id=conv_owner,
                owner_user_id=stranger,
                expires_at=new_expiry,
            )
            is None
        )
        assert (
            await shares.extend(
                share_id=share_one.share_id,
                conversation_id=conv_other,
                owner_user_id=owner,
                expires_at=new_expiry,
            )
            is None
        )
        extended = await shares.extend(
            share_id=share_one.share_id,
            conversation_id=conv_owner,
            owner_user_id=owner,
            expires_at=new_expiry,
        )
        assert extended is not None
        assert extended.expires_at == new_expiry

        # Assert: отзыв активных ссылок не трогает истёкшую и чужого владельца.
        assert await shares.revoke_active(conversation_id=conv_owner, owner_user_id=stranger, now=_NOW) == 0
        assert await shares.revoke_active(conversation_id=conv_owner, owner_user_id=owner, now=_NOW) == 2
        revoked_one = await shares.get_by_token_hash(hash_one)
        assert revoked_one is not None
        assert revoked_one.revoked_at == _NOW
        expired_stored = await shares.get_by_token_hash(hash_expired)
        assert expired_stored is not None
        assert expired_stored.revoked_at is None
        assert [item.share_id for item in await shares.list_for_conversation(conv_owner)] == [share_expired.share_id]
        assert (
            await shares.extend(
                share_id=share_one.share_id,
                conversation_id=conv_owner,
                owner_user_id=owner,
                expires_at=_NOW + timedelta(hours=72),
            )
            is None
        )

        # Act: отзыв для пользователя покрывает все его разговоры, но не истёкшие.
        assert await shares.revoke_active_for_user(owner_user_id=owner, now=_NOW) == 1
        assert await shares.revoke_active_for_user(owner_user_id=owner, now=_NOW) == 0
        revoked_other = await shares.get_by_token_hash(hash_other)
        assert revoked_other is not None
        assert revoked_other.revoked_at == _NOW
        still_expired = await shares.get_by_token_hash(hash_expired)
        assert still_expired is not None
        assert still_expired.revoked_at is None
        assert share_other.share_id != share_expired.share_id

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.conversations WHERE conversation_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_hitl_proposal_store_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Идемпотентность журнала, уникальность решения, batch-порядок и фильтр владельца."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:  # noqa: PLR0915 - линейный parity-сценарий порта
        proposals = storage.proposals
        journal = storage.journal
        runs = storage.runs
        owner = ns.user('ports-hitl')
        other = ns.user('ports-hitl-other')
        conversation = ns.conversation('ports-hitl')
        run = _run_record(
            ns=ns,
            user_id=owner,
            conversation_id=conversation,
            suffix='ports-hitl-run',
            created_at=_NOW,
            key=ns.name('ports-hitl-key'),
        )
        await runs.accept_with_input(run=run, prompt='ход HITL', fingerprint=ns.name('ports-hitl-fp'))
        await runs.transition(run_id=run.run_id, status=RunStatus.AWAITING_DECISION, now=_NOW)

        done_at = _NOW + timedelta(minutes=1)
        batch = ns.name('batch-1')
        batch_later = ns.name('batch-2')
        proposal_later = _proposal(
            proposal_id=ns.name('prop-later'),
            run_id=run.run_id,
            conversation_id=conversation,
            user_id=owner,
            before_text='old',
            created_at=done_at,
            batch_id=batch,
            action_index=1,
        )
        proposal_early = _proposal(
            proposal_id=ns.name('prop-early'),
            run_id=run.run_id,
            conversation_id=conversation,
            user_id=owner,
            before_text='old',
            created_at=_NOW + timedelta(minutes=2),
            batch_id=batch,
            action_index=0,
        )
        proposal_foreign = _proposal(
            proposal_id=ns.name('prop-foreign'),
            run_id=run.run_id,
            conversation_id=conversation,
            user_id=other,
            before_text='old',
            created_at=_NOW,
            batch_id=ns.name('batch-foreign'),
        )
        proposal_batch_two = _proposal(
            proposal_id=ns.name('prop-batch-two'),
            run_id=run.run_id,
            conversation_id=conversation,
            user_id=owner,
            before_text='old',
            created_at=_NOW + timedelta(minutes=3),
            batch_id=batch_later,
        )

        # Arrange: дубль по `(run_id, batch_id, proposal_hash)` возвращает существующее.
        created_later = await proposals.create(proposal_later)
        assert created_later.proposal_id == proposal_later.proposal_id
        duplicate = await proposals.create(
            replace(proposal_later, proposal_id=ns.name('prop-duplicate')),
        )
        assert duplicate.proposal_id == proposal_later.proposal_id
        await proposals.create(proposal_early)
        await proposals.create(proposal_foreign)
        await proposals.create(proposal_batch_two)

        # Assert: batch идёт по `action_index`, а не по порядку вставки.
        by_batch = await proposals.list_by_batch(run_id=run.run_id, batch_id=batch)
        assert [item.proposal_id for item in by_batch] == [
            proposal_early.proposal_id,
            proposal_later.proposal_id,
        ]
        pending_batch = await proposals.find_pending_by_batch(run_id=run.run_id, batch_id=batch)
        assert [item.proposal_id for item in pending_batch] == [
            proposal_early.proposal_id,
            proposal_later.proposal_id,
        ]
        assert (await proposals.find_by_run(run_id=run.run_id, proposal_hash=proposal_later.proposal_hash)) is not None
        assert [item.proposal_id for item in await proposals.list_pending_for_user(user_id=owner, limit=10)] == [
            proposal_later.proposal_id,
            proposal_early.proposal_id,
            proposal_batch_two.proposal_id,
        ]
        assert [item.proposal_id for item in await proposals.list_pending_for_user(user_id=other, limit=10)] == [
            proposal_foreign.proposal_id
        ]

        # Act: первое решение фиксируется, повтор того же предложения не переписывает его.
        approved = await proposals.decide(
            decision=Decision(
                decision_id=ns.name('dec-approve'),
                proposal_id=proposal_later.proposal_id,
                actor_id=owner,
                decision='approve',
                created_at=_NOW,
            ),
            now=_NOW,
        )
        assert approved is not None
        assert approved.status is ProposalStatus.APPROVED
        repeated = await proposals.decide(
            decision=Decision(
                decision_id=ns.name('dec-reject'),
                proposal_id=proposal_later.proposal_id,
                actor_id=owner,
                decision='reject',
                created_at=_NOW,
            ),
            now=done_at,
        )
        assert repeated is not None
        assert repeated.status is ProposalStatus.APPROVED
        stored_decision = await proposals.get_decision(proposal_later.proposal_id)
        assert stored_decision is not None
        assert stored_decision.decision == 'approve'
        assert stored_decision.actor_id == owner
        assert (
            await proposals.decide(
                decision=Decision(
                    decision_id=ns.name('dec-missing'),
                    proposal_id=ns.name('prop-absent'),
                    actor_id=owner,
                    decision='approve',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            is None
        )

        # Assert: пакетное чтение совпадает с одиночным и не раскрывает чужие решения.
        decisions = await proposals.get_decisions(
            [proposal_later.proposal_id, proposal_early.proposal_id, proposal_foreign.proposal_id, ns.name('absent')]
        )
        assert set(decisions) == {proposal_later.proposal_id}
        assert decisions[proposal_later.proposal_id] == stored_decision

        # Act: персональное истечение и погашение всего run'а идемпотентны.
        expired_one = await proposals.expire(proposal_early.proposal_id, now=_NOW)
        assert expired_one is not None
        assert expired_one.status is ProposalStatus.EXPIRED
        expired_repeat = await proposals.expire(proposal_early.proposal_id, now=done_at)
        assert expired_repeat is not None
        assert expired_repeat.status is ProposalStatus.EXPIRED
        assert await proposals.expire(ns.name('prop-absent'), now=_NOW) is None
        assert await proposals.expire_pending_by_run(run_id=run.run_id, now=_NOW) == 2
        assert await proposals.expire_pending_by_run(run_id=run.run_id, now=_NOW) == 0
        stored_foreign = await proposals.get(proposal_foreign.proposal_id)
        stored_two = await proposals.get(proposal_batch_two.proposal_id)
        assert stored_foreign is not None
        assert stored_foreign.status is ProposalStatus.EXPIRED
        assert stored_two is not None
        assert stored_two.status is ProposalStatus.EXPIRED
        assert await proposals.list_pending_for_user(user_id=owner, limit=10) == ()
        assert [item.proposal_id for item in await proposals.list_recent_for_user(user_id=owner, limit=10)] == [
            proposal_batch_two.proposal_id,
            proposal_early.proposal_id,
            proposal_later.proposal_id,
        ]
        assert [
            item.proposal_id
            for item in await proposals.list_by_ids(
                [proposal_later.proposal_id, proposal_early.proposal_id, proposal_foreign.proposal_id],
                user_id=owner,
            )
        ] == [proposal_later.proposal_id, proposal_early.proposal_id]

        # Arrange: журнал идемпотентен по ключу `(run_id, tool_name, payload_hash)`.
        first_op, created_first = await journal.begin(
            operation_id=ns.name('op-1'),
            run_id=run.run_id,
            tool_name='propose_memory',
            payload_hash=ns.name('payload-1'),
            request={'proposal_id': proposal_later.proposal_id},
            now=_NOW,
        )
        assert created_first is True
        existing_op, created_second = await journal.begin(
            operation_id=ns.name('op-other'),
            run_id=run.run_id,
            tool_name='propose_memory',
            payload_hash=ns.name('payload-1'),
            request={'proposal_id': proposal_later.proposal_id},
            now=done_at,
        )
        assert created_second is False
        assert existing_op.operation_id == first_op.operation_id

        # Act: commit сохраняет первый результат, fail/mark_unknown фиксируют статус.
        committed = await journal.commit(
            operation_id=first_op.operation_id,
            result={'status': 'ok', 'data': {'version': 2}},
            now=_NOW,
        )
        assert committed is not None
        assert committed.status is OperationStatus.COMMITTED
        repeat_commit = await journal.commit(
            operation_id=first_op.operation_id,
            result={'status': 'other'},
            now=done_at,
        )
        assert repeat_commit is not None
        assert repeat_commit.result == committed.result
        second_op, created_third = await journal.begin(
            operation_id=ns.name('op-2'),
            run_id=run.run_id,
            tool_name='propose_memory',
            payload_hash=ns.name('payload-2'),
            request={},
            now=_NOW,
        )
        assert created_third is True
        failed = await journal.fail(
            operation_id=second_op.operation_id,
            error_code='invalid_argument',
            error_message='bad',
            now=_NOW,
        )
        assert failed is not None
        assert failed.status is OperationStatus.FAILED
        unknown = await journal.mark_unknown(operation_id=second_op.operation_id, now=done_at)
        assert unknown is not None
        assert unknown.status is OperationStatus.UNKNOWN
        committed_again = await journal.mark_unknown(operation_id=first_op.operation_id, now=done_at)
        assert committed_again is not None
        assert committed_again.status is OperationStatus.COMMITTED
        assert await journal.get(ns.name('op-absent')) is None
        assert await journal.commit(operation_id=ns.name('op-absent'), result={}, now=_NOW) is None
        assert (
            await journal.fail(
                operation_id=ns.name('op-absent'),
                error_code='x',
                error_message='y',
                now=_NOW,
            )
            is None
        )

        # Arrange/Act: тот же `operation_id` с другим payload — PK-конфликт, как в PostgreSQL.
        with pytest.raises(UniqueViolation):
            await journal.begin(
                operation_id=first_op.operation_id,
                run_id=run.run_id,
                tool_name='mcp__user_tools__send_message',
                payload_hash=ns.name('payload-conflict'),
                request={},
                now=done_at,
            )
        stored_first = await journal.get(first_op.operation_id)
        assert stored_first is not None
        assert stored_first.payload_hash == ns.name('payload-1')
        assert stored_first.status is OperationStatus.COMMITTED

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.runs WHERE run_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_proposal_decision_uow_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Approve фиксирует решение и статус; отказы не оставляют решения."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:  # noqa: PLR0915 - линейный parity-сценарий порта
        proposals = storage.proposals
        runs = storage.runs
        owner = ns.user('ports-uow')
        other = ns.user('ports-uow-other')
        conversation = ns.conversation('ports-uow')
        run = _run_record(
            ns=ns,
            user_id=owner,
            conversation_id=conversation,
            suffix='ports-uow-run',
            created_at=_NOW,
            key=ns.name('ports-uow-key'),
        )
        await runs.accept_with_input(run=run, prompt='ход UoW', fingerprint=ns.name('ports-uow-fp'))
        await runs.transition(run_id=run.run_id, status=RunStatus.AWAITING_DECISION, now=_NOW)
        resolve = ResolveApprovalUseCase(
            uow=storage.decision_uow,
            clock=lambda: _NOW,
            id_factory=lambda: uuid4().hex,
            approval_ttl=timedelta(hours=24),
        )

        # Arrange: pending-предложение на внешний вызов.
        approved_id = ns.name('uow-prop-ok')
        await proposals.create(
            _proposal(
                proposal_id=approved_id,
                run_id=run.run_id,
                conversation_id=conversation,
                user_id=owner,
                before_text='',
                created_at=_NOW,
            )
        )

        # Act: approve фиксирует решение и переводит предложение в approved.
        result = await resolve.execute(actor_user_id=owner, proposal_id=approved_id, decision='approve')
        stored_proposal = await proposals.get(approved_id)
        decision = await proposals.get_decision(approved_id)
        assert result.applied is True
        assert result.status_message == 'chat.approval.receipt_tool_applied'
        assert stored_proposal is not None
        assert stored_proposal.status is ProposalStatus.APPROVED
        assert decision is not None
        assert decision.decision == 'approve'
        assert decision.actor_id == owner

        # Assert: повтор с противоположным решением идемпотентен и не переписывает решение.
        repeat = await resolve.execute(actor_user_id=owner, proposal_id=approved_id, decision='reject')
        assert repeat.applied is True
        assert repeat.status_message == 'chat.approval.receipt_existing_tool_applied'
        replayed_decision = await proposals.get_decision(approved_id)
        assert replayed_decision is not None
        assert replayed_decision.decision == 'approve'

        # Arrange: чужой актор получает отказ и не оставляет решения.
        foreign_proposal = _proposal(
            proposal_id=ns.name('uow-prop-foreign'),
            run_id=run.run_id,
            conversation_id=conversation,
            user_id=owner,
            before_text='',
            created_at=_NOW + timedelta(minutes=1),
        )
        await proposals.create(foreign_proposal)
        with pytest.raises(ForbiddenError):
            await resolve.execute(
                actor_user_id=other,
                proposal_id=foreign_proposal.proposal_id,
                decision='approve',
            )
        assert await proposals.get_decision(foreign_proposal.proposal_id) is None
        foreign_stored = await proposals.get(foreign_proposal.proposal_id)
        assert foreign_stored is not None
        assert foreign_stored.status is ProposalStatus.PENDING

        # Arrange: истёкшее предложение не принимает решение и остаётся pending.
        expired_proposal = _proposal(
            proposal_id=ns.name('uow-prop-expired'),
            run_id=run.run_id,
            conversation_id=conversation,
            user_id=owner,
            before_text='',
            created_at=_NOW - timedelta(hours=25),
        )
        await proposals.create(expired_proposal)
        with pytest.raises(AlreadyResolvedError):
            await resolve.execute(
                actor_user_id=owner,
                proposal_id=expired_proposal.proposal_id,
                decision='approve',
            )
        assert await proposals.get_decision(expired_proposal.proposal_id) is None
        expired_stored = await proposals.get(expired_proposal.proposal_id)
        assert expired_stored is not None
        assert expired_stored.status is ProposalStatus.PENDING

        # Arrange: завершённый запуск не принимает HITL-решение.
        completed_run = _run_record(
            ns=ns,
            user_id=owner,
            conversation_id=ns.conversation('ports-uow-completed'),
            suffix='ports-uow-completed-run',
            created_at=_NOW,
            key=ns.name('ports-uow-completed-key'),
        )
        await runs.accept_with_input(run=completed_run, prompt='ход завершён', fingerprint=ns.name('ports-uow-done-fp'))
        await runs.transition(run_id=completed_run.run_id, status=RunStatus.COMPLETED, now=_NOW)
        closed_proposal = _proposal(
            proposal_id=ns.name('uow-prop-closed'),
            run_id=completed_run.run_id,
            conversation_id=completed_run.conversation_id,
            user_id=owner,
            before_text='',
            created_at=_NOW + timedelta(minutes=3),
        )
        await proposals.create(closed_proposal)
        with pytest.raises(AlreadyResolvedError):
            await resolve.execute(
                actor_user_id=owner,
                proposal_id=closed_proposal.proposal_id,
                decision='approve',
            )
        assert await proposals.get_decision(closed_proposal.proposal_id) is None
        closed_stored = await proposals.get(closed_proposal.proposal_id)
        assert closed_stored is not None
        assert closed_stored.status is ProposalStatus.PENDING

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.runs WHERE run_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_user_llm_provider_repository_parity(
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Каталог владельца: порядок обновления, update только существующего и delete."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:
        repository = storage.user_llm
        owner = ns.user('ports-llm')
        stranger = ns.user('ports-llm-other')
        first = _provider(provider_id=ns.name('llm-1'), user_id=owner, created_at=_NOW)
        second = _provider(
            provider_id=ns.name('llm-2'),
            user_id=owner,
            created_at=_NOW + timedelta(minutes=1),
            label='Второй провайдер',
        )

        # Arrange: создание и видимость только владельцу.
        await repository.create(first)
        await repository.create(second)
        assert (await repository.get(user_id=owner, provider_id=first.provider_id)) is not None
        assert (await repository.get(user_id=stranger, provider_id=first.provider_id)) is None
        assert [item.provider_id for item in await repository.list_for_user(user_id=owner)] == [
            second.provider_id,
            first.provider_id,
        ]
        assert await repository.list_for_user(user_id=stranger) == []

        # Act: обновление меняет поля и поднимает провайдера в порядке списка.
        updated = replace(
            first,
            label='Изменённый',
            enabled=False,
            allow_private=True,
            updated_at=_NOW + timedelta(minutes=2),
        )
        stored = await repository.update(updated)
        assert stored.label == 'Изменённый'
        assert stored.enabled is False
        assert stored.allow_private is True
        loaded = await repository.get(user_id=owner, provider_id=first.provider_id)
        assert loaded is not None
        assert loaded.label == 'Изменённый'
        assert loaded.enabled is False
        assert [item.provider_id for item in await repository.list_for_user(user_id=owner)] == [
            first.provider_id,
            second.provider_id,
        ]

        # Assert: чужой и отсутствующий провайдер не обновляются.
        with pytest.raises(NotFoundError):
            await repository.update(replace(updated, user_id=stranger))
        with pytest.raises(NotFoundError):
            await repository.update(replace(updated, provider_id=ns.name('llm-missing')))

        # Act: удаление возвращает признак существования и идемпотентно.
        assert await repository.delete(user_id=stranger, provider_id=first.provider_id) is False
        assert await repository.delete(user_id=owner, provider_id=first.provider_id) is True
        assert await repository.get(user_id=owner, provider_id=first.provider_id) is None
        assert await repository.delete(user_id=owner, provider_id=first.provider_id) is False
        assert [item.provider_id for item in await repository.list_for_user(user_id=owner)] == [
            second.provider_id,
        ]

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.user_llm_providers WHERE user_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_memory_job_repository_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Lease, stale-write guard, reopen failed и suppression-маркеры."""
    pool_factory, registry = _db_fixtures(backend, request)
    connect = request.getfixturevalue('asyncpg_connect') if backend == 'postgres' else None
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:  # noqa: PLR0915 - линейный parity-сценарий порта
        jobs = storage.memory_jobs
        memory = storage.memory
        user = ns.user('ports-jobs')
        prefix = ns.name('')

        def _owned(items: list[MemoryJob]) -> list[MemoryJob]:
            return [item for item in items if item.user_id == user and item.source_segment_id.startswith(prefix)]

        # Arrange: enqueue по сегменту идемпотентен, пока задача не завершена.
        job_one = _job(
            job_id=uuid4(),
            user_id=user,
            segment=ns.name('seg-1'),
            created_at=_NOW,
        )
        enqueued = await jobs.enqueue(job_one)
        assert enqueued is not None
        assert enqueued.job_id == job_one.job_id
        assert enqueued.status == 'pending'
        assert await jobs.enqueue(replace(job_one, job_id=uuid4())) is None
        pending_items = _owned(await jobs.list_pending(now=_NOW, limit=100))
        assert [item.job_id for item in pending_items] == [job_one.job_id]

        # Act: активный lease блокирует повторный claim, после истечения — снова доступен.
        lease = _NOW + timedelta(minutes=5)
        assert (
            await jobs.try_mark_running(
                job_id=job_one.job_id,
                now=_NOW,
                expected_updated_at=pending_items[0].updated_at,
                lease_until=lease,
            )
            is True
        )
        assert (
            await jobs.try_mark_running(
                job_id=job_one.job_id,
                now=_NOW + timedelta(seconds=1),
                expected_updated_at=pending_items[0].updated_at,
                lease_until=lease,
            )
            is False
        )
        claimed = await jobs.get(job_id=job_one.job_id)
        assert claimed is not None
        assert claimed.status == 'running'
        assert claimed.attempts == 1
        assert _owned(await jobs.list_pending(now=_NOW + timedelta(minutes=1), limit=100)) == []
        reopened_list = _owned(await jobs.list_pending(now=lease + timedelta(seconds=1), limit=100))
        assert [item.job_id for item in reopened_list] == [job_one.job_id]

        # Arrange: задача перехвачена после истечения lease; старый владелец не пишет.
        stale = reopened_list[0]
        reclaimed_at = lease + timedelta(seconds=1)
        second_lease = lease + timedelta(minutes=5)
        assert (
            await jobs.try_mark_running(
                job_id=job_one.job_id,
                now=reclaimed_at,
                expected_updated_at=stale.updated_at,
                lease_until=second_lease,
            )
            is True
        )
        assert (
            await jobs.mark_completed(
                job_id=job_one.job_id,
                now=reclaimed_at + timedelta(seconds=1),
                expected_updated_at=_NOW,
                expected_lease_until=lease,
            )
            is False
        )
        assert (
            await jobs.mark_completed(
                job_id=job_one.job_id,
                now=reclaimed_at + timedelta(seconds=2),
                expected_updated_at=reclaimed_at,
                expected_lease_until=second_lease,
            )
            is True
        )
        completed = await jobs.get(job_id=job_one.job_id)
        assert completed is not None
        assert completed.status == 'completed'
        assert completed.attempts == 2

        # Act: после лимита попыток failed-сегмент переоткрывается новым enqueue.
        job_two = _job(
            job_id=uuid4(),
            user_id=user,
            segment=ns.name('seg-2'),
            created_at=_NOW + timedelta(minutes=10),
        )
        assert await jobs.enqueue(job_two) is not None
        current = await jobs.get(job_id=job_two.job_id)
        assert current is not None
        now = _NOW + timedelta(minutes=11)
        for _ in range(MEMORY_JOB_MAX_ATTEMPTS):
            assert (
                await jobs.try_mark_running(
                    job_id=job_two.job_id,
                    now=now,
                    expected_updated_at=current.updated_at,
                    lease_until=now + timedelta(minutes=1),
                )
                is True
            )
            claimed_two = await jobs.get(job_id=job_two.job_id)
            assert claimed_two is not None
            assert (
                await jobs.mark_failed(
                    job_id=job_two.job_id,
                    error='err',
                    now=now + timedelta(seconds=1),
                    expected_updated_at=claimed_two.updated_at,
                    expected_lease_until=claimed_two.lease_until,
                )
                is True
            )
            current = await jobs.get(job_id=job_two.job_id)
            assert current is not None
            now = now + timedelta(minutes=2)
        assert current.status == 'failed'
        assert current.attempts == MEMORY_JOB_MAX_ATTEMPTS
        assert current.last_error == 'err'
        replacement_id = uuid4()
        reopened = await jobs.enqueue(
            _job(
                job_id=replacement_id,
                user_id=user,
                segment=ns.name('seg-2'),
                created_at=_NOW + timedelta(minutes=30),
            )
        )
        assert reopened is not None
        assert reopened.job_id == replacement_id
        assert reopened.status == 'pending'
        assert reopened.attempts == 0
        assert await jobs.get(job_id=job_two.job_id) is None
        stored_reopened = await jobs.get(job_id=replacement_id)
        assert stored_reopened is not None
        assert stored_reopened.status == 'pending'

        # Arrange: пользователь на паузе записи не получает claimable-задачу.
        job_three = _job(
            job_id=uuid4(),
            user_id=user,
            segment=ns.name('seg-3'),
            created_at=_NOW + timedelta(minutes=35),
        )
        assert await jobs.enqueue(job_three) is not None
        await memory.set_controls(user_id=user, read_paused=False, write_paused=True, now=_NOW)
        paused_ids = [item.job_id for item in _owned(await jobs.list_claimable(now=_NOW, limit=100))]
        assert job_three.job_id not in paused_ids
        pending_ids = [item.job_id for item in _owned(await jobs.list_pending(now=_NOW, limit=100))]
        assert job_three.job_id in pending_ids
        await memory.set_controls(user_id=user, read_paused=False, write_paused=False, now=_NOW + timedelta(minutes=1))
        resumed_ids = [item.job_id for item in _owned(await jobs.list_claimable(now=_NOW, limit=100))]
        assert job_three.job_id in resumed_ids

        # Act: suppression-маркеры действуют до срока и вычищаются истёкшие.
        expires_at = _NOW + timedelta(hours=1)
        segment = ns.name('seg-suppress')
        await jobs.suppress(
            user_id=user,
            source_segment_id=segment,
            slot_key='slot',
            now=_NOW,
            expires_at=expires_at,
        )
        assert await jobs.is_suppressed(user_id=user, source_segment_id=segment, slot_key='slot', now=_NOW) is True
        assert (
            await jobs.is_suppressed(
                user_id=user,
                source_segment_id=segment,
                slot_key='slot',
                now=expires_at + timedelta(seconds=1),
            )
            is False
        )
        markers = ((ns.name('seg-m1'), 'slot-a'), (ns.name('seg-m2'), 'slot-b'))
        await jobs.suppress_many(user_id=user, markers=markers, now=_NOW, expires_at=expires_at)
        for segment_id, slot_key in markers:
            assert (
                await jobs.is_suppressed(user_id=user, source_segment_id=segment_id, slot_key=slot_key, now=_NOW)
                is True
            )
        await jobs.purge_suppressions(now=expires_at + timedelta(seconds=1))
        assert (
            await jobs.is_suppressed(
                user_id=user,
                source_segment_id=segment,
                slot_key='slot',
                now=expires_at + timedelta(seconds=1),
            )
            is False
        )
        for segment_id, slot_key in markers:
            assert (
                await jobs.is_suppressed(
                    user_id=user,
                    source_segment_id=segment_id,
                    slot_key=slot_key,
                    now=expires_at + timedelta(seconds=1),
                )
                is False
            )

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.users WHERE user_id LIKE $1')
            await _ensure_users(connect, ns.user('ports-jobs'))
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())
