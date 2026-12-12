"""Parity-контур портов: один сценарий исполняется на фейке и на PostgreSQL.

Контракт среза — **равенство наблюдаемого поведения**, а не «двойник
приблизительно похож на адаптер». Ожидания записаны один раз и не ветвятся по
`backend`: расхождение считается дефектом фейка (или адаптера) и исправляется
по порту, а не ослаблением проверки.

Сценарии намеренно проверяют семантику, а не CRUD: идемпотентность приёма,
порядок и владельца в выборках, дедупликацию журнала/истории, optimistic
locking и epoch, границы soft-delete. Существующие PG-only integration-тесты
остаются: parity отвечает на другой вопрос — совпадают ли две реализации.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.conversations.dto import (
    ConversationDeleteStatus,
    ConversationRecord,
    MessageRecord,
)
from src.application.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    MemoryEpochChangedError,
    NotFoundError,
    VersionConflictError,
)
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunLease, RunRecord
from src.domain.mcp import MCPToolRisk, UserMCPServer, UserMCPServerStatus, UserMCPTool
from src.domain.memory import (
    AssertionMode,
    ConfirmationState,
    MemoryKind,
    MemoryOrigin,
    MemoryRecord,
    MemoryStatus,
    ScopeType,
)
from tests.support.storage import PARITY_BACKENDS, ParityBackend, parity_storage

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.bootstrap.factories.storage import StorageBundle

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
_SLOT = 'communication.language'


def _db_fixtures(backend: str, request: pytest.FixtureRequest) -> tuple[Any, Any]:
    """Подтянуть DB-fixtures только для postgres-параметра.

    Ленивое разрешение обязательно: memory-параметр исполняется без PostgreSQL,
    и `--require-db` не должен превращать его в ложный skip. Для `postgres`
    отсутствие тестовой БД честно пропускает (или падает в release-контуре).
    """
    if backend == 'memory':
        return None, None
    return request.getfixturevalue('pg_pool_factory'), request.getfixturevalue('cleanup_registry')


def _register_cleanup(registry: Any, ns: Any, *statements: str) -> None:
    """Удалить строки только текущего прогона; каждая команда получает `ns.like`.

    Регистрация идёт после seed: недоступная БД не должна перекрывать исходный
    skip ошибкой teardown.
    """

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for statement in statements:
                await connection.execute(statement, ns.like)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _ensure_users(connect: Any, *user_ids: str) -> None:
    """Создать пользователей прогона: память и MCP каскадят от `app.users`."""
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


def _scoped(ids: list[str], ns: Any) -> list[str]:
    """Оставить идентификаторы своего прогона: глобальные выборки не ассертятся числом."""
    prefix = ns.name('')
    return [item for item in ids if item.startswith(prefix)]


def _run_record(
    *,
    ns: Any,
    user_id: str,
    conversation_id: str,
    suffix: str,
    created_at: datetime,
    key: str | None = None,
) -> RunRecord:
    """Собрать запись запуска с управляемым `created_at` (порядок выборок)."""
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


def _message(
    *,
    ns: Any,
    conversation_id: str,
    suffix: str,
    run_id: str,
    role: str,
    content: str,
    created_at: datetime,
) -> MessageRecord:
    """Собрать сообщение с явным временем для проверки стабильного порядка."""
    return MessageRecord(
        conversation_id=conversation_id,
        message_id=ns.name(suffix),
        run_id=run_id,
        role=role,  # type: ignore[arg-type]  # литерал приходит только из сценария теста
        content=content,
        created_at=created_at,
    )


def _memory_record(
    *,
    user_id: str,
    content: str,
    segment: str,
    created_at: datetime,
    expires_at: datetime,
    value: str = 'remote',
) -> MemoryRecord:
    """Собрать semantic-кандидата слота с обязательным `expires_at`."""
    return MemoryRecord(
        memory_id=uuid4(),
        logical_id=uuid4(),
        revision=1,
        user_id=user_id,
        kind=MemoryKind.SEMANTIC,
        slot_key=_SLOT,
        value=value,
        content=content,
        scope_type=ScopeType.GLOBAL,
        origin_type=MemoryOrigin.USER_MESSAGE,
        assertion_mode=AssertionMode.EXPLICIT,
        confirmation_state=ConfirmationState.UNREVIEWED,
        status=MemoryStatus.CANDIDATE,
        policy_version='memory-v1',
        memory_epoch=0,
        observed_at=created_at,
        expires_at=expires_at,
        source_segment_id=segment,
        extractor_version='det-v1',
        created_at=created_at,
    )


def _tool(*, server_id: str, user_id: str, name: str, schema_hash: str, risk: MCPToolRisk) -> UserMCPTool:
    """Собрать инструмент MCP-сервера для замены каталога."""
    return UserMCPTool(
        server_id=server_id,
        user_id=user_id,
        name=name,
        description='описание',
        input_schema={'type': 'object'},
        schema_hash=schema_hash,
        risk=risk,
    )


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_run_repository_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Идемпотентность приёма, FIFO/лимит claim, порядок выборок и чужой lease."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:  # noqa: PLR0915 - линейный parity-сценарий порта
        runs = storage.runs
        events = storage.run_events
        user_a = ns.user('runs-a')
        user_b = ns.user('runs-b')
        conv_a = ns.conversation('runs-a')
        conv_b = ns.conversation('runs-b')
        conv_c = ns.conversation('runs-c')
        conv_e = ns.conversation('runs-e')

        # Arrange: приём идемпотентен по ключу, чужой fingerprint — конфликт.
        run_a = _run_record(ns=ns, user_id=user_a, conversation_id=conv_a, suffix='runs-a', created_at=_NOW, key='k-a')
        stored, created = await runs.accept_with_input(run=run_a, prompt='первый ход', fingerprint='fp-1')
        assert created is True
        assert stored.run_id == run_a.run_id

        repeat, created_again = await runs.accept_with_input(run=run_a, prompt='другой ход', fingerprint='fp-1')
        assert created_again is False
        assert repeat.run_id == run_a.run_id
        assert await runs.get_input(run_a.run_id) == 'первый ход'

        with pytest.raises(IdempotencyConflictError):
            await runs.accept_with_input(run=run_a, prompt='первый ход', fingerprint='fp-2')

        found = await runs.find_by_idempotency_key(conversation_id=conv_a, idempotency_key='k-a')
        assert found is not None
        assert found.run_id == run_a.run_id

        assert _scoped(await runs.list_claimable(now=_NOW, limit=10), ns) == [run_a.run_id]
        claimed = await runs.claim(run_id=run_a.run_id, worker_id='worker-1', lease_seconds=60, now=_NOW)
        assert claimed is not None
        assert claimed.status is RunStatus.RUNNING
        assert claimed.attempt == 1
        assert claimed.leased_by == 'worker-1'
        assert _scoped(await runs.list_claimable(now=_NOW, limit=10), ns) == []

        # Arrange: пользователь A уже занят, поэтому его accepted-запуск ждёт слота.
        run_b = _run_record(
            ns=ns,
            user_id=user_a,
            conversation_id=conv_b,
            suffix='runs-b',
            created_at=_NOW - timedelta(minutes=2),
            key='k-b',
        )
        run_c = _run_record(
            ns=ns,
            user_id=user_b,
            conversation_id=conv_c,
            suffix='runs-c',
            created_at=_NOW - timedelta(minutes=1),
            key='k-c',
        )
        await runs.accept_with_input(run=run_b, prompt='второй ход', fingerprint='fp-b')
        await runs.accept_with_input(run=run_c, prompt='третий ход', fingerprint='fp-c')

        assert _scoped(await runs.list_claimable(now=_NOW, limit=10), ns) == [run_b.run_id, run_c.run_id]
        assert _scoped(await runs.list_claimable(now=_NOW, limit=10, max_active_per_user=1), ns) == [run_c.run_id]

        # Arrange: в разговоре E новый запуск вставлен раньше старого по времени.
        run_new = _run_record(
            ns=ns,
            user_id=user_a,
            conversation_id=conv_e,
            suffix='runs-new',
            created_at=_NOW + timedelta(hours=2),
            key='k-new',
        )
        await runs.accept_with_input(run=run_new, prompt='новый ход', fingerprint='fp-new')
        terminal = await runs.transition(
            run_id=run_new.run_id,
            status=RunStatus.COMPLETED,
            now=_NOW + timedelta(hours=2),
        )
        assert terminal is not None
        run_old = _run_record(
            ns=ns,
            user_id=user_a,
            conversation_id=conv_e,
            suffix='runs-old',
            created_at=_NOW + timedelta(hours=1),
            key='k-old',
        )
        await runs.accept_with_input(run=run_old, prompt='старый ход', fingerprint='fp-old')

        latest = await runs.find_latest_by_conversation(conv_e)
        assert latest is not None
        assert latest.run_id == run_new.run_id
        active = await runs.find_active_by_conversation(conv_e)
        assert active is not None
        assert active.run_id == run_old.run_id

        # Assert: история пользователя — от новых к старым и только его запуски.
        history = await runs.list_for_user(user_id=user_a, limit=10)
        assert [item.run_id for item in history] == [
            run_new.run_id,
            run_old.run_id,
            run_a.run_id,
            run_b.run_id,
        ]
        assert [item.run_id for item in await runs.list_for_user(user_id=user_a, limit=2)] == [
            run_new.run_id,
            run_old.run_id,
        ]
        assert [item.run_id for item in await runs.list_for_user(user_id=user_b, limit=10)] == [run_c.run_id]

        # Assert: протухшая попытка не продлевает lease и не меняет статус.
        assert await runs.heartbeat(run_id=run_a.run_id, worker_id='worker-2', lease_seconds=60, now=_NOW) is False
        assert (
            await runs.heartbeat(
                run_id=run_a.run_id,
                worker_id='worker-1',
                lease_seconds=60,
                now=_NOW,
                attempt=2,
            )
            is False
        )
        assert (
            await runs.transition(run_id=run_a.run_id, status=RunStatus.COMPLETED, worker_id='worker-2', now=_NOW)
            is None
        )

        first_cancel = await runs.request_cancel(run_id=run_a.run_id, now=_NOW)
        second_cancel = await runs.request_cancel(run_id=run_a.run_id, now=_NOW + timedelta(seconds=5))
        assert first_cancel is not None
        assert second_cancel is not None
        assert second_cancel.cancel_requested_at == first_cancel.cancel_requested_at
        assert await runs.is_cancel_requested(run_a.run_id) is True

        # Arrange: журнал пишется только владельцем текущей попытки.
        claimed_b = await runs.claim(run_id=run_b.run_id, worker_id='worker-1', lease_seconds=60, now=_NOW)
        assert claimed_b is not None
        lease = RunLease(run_id=run_b.run_id, worker_id='worker-1', attempt=1)
        event0 = RunEventRecord(
            run_id=run_b.run_id,
            seq=0,
            event_id=ns.name('ev-0'),
            kind=EventKind.RUN_ACCEPTED,
            payload={'status': 'accepted', 'agent_id': 'assistant'},
        )
        assert await events.append([event0], lease=lease) == 0
        # Повтор event_id не создаёт вторую строку и не двигает курсор.
        assert await events.append([event0], lease=lease) == 0
        stale_lease = RunLease(run_id=run_b.run_id, worker_id='worker-1', attempt=99)
        event1 = RunEventRecord(
            run_id=run_b.run_id,
            seq=1,
            event_id=ns.name('ev-1'),
            kind=EventKind.RUN_STATUS,
            payload={'status': 'running'},
        )
        assert await events.append([event1], lease=stale_lease) == -1

        assert [record.event_id for record in await events.list_after(run_id=run_b.run_id)] == [event0.event_id]
        snapshot = await runs.get_run_snapshot(run_id=run_b.run_id)
        assert snapshot is not None
        assert [record.seq for record in snapshot.events] == [0]
        assert snapshot.next_seq == 0
        assert await runs.claim(run_id=run_new.run_id, worker_id='worker-1', lease_seconds=60, now=_NOW) is None

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.runs WHERE user_id LIKE $1')
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_conversation_history_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Порядок `seq`, дедупликация, фильтр владельца и границы мягкого удаления."""
    pool_factory, registry = _db_fixtures(backend, request)
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:  # noqa: PLR0915 - линейный parity-сценарий порта
        conversations = storage.conversations
        runs = storage.runs
        user_a = ns.user('conv-a')
        user_b = ns.user('conv-b')
        conv_a = ns.conversation('conv-a')
        conv_b = ns.conversation('conv-b')

        # Arrange: заголовок первого хода не перетирается, agent_id обновляется.
        created = await conversations.upsert(
            ConversationRecord(
                conversation_id=conv_a,
                user_id=user_a,
                thread_id=conv_a,
                title='Первый вопрос',
            ),
            now=_NOW,
        )
        assert created.title == 'Первый вопрос'
        updated = await conversations.upsert(
            ConversationRecord(
                conversation_id=conv_a,
                user_id=user_a,
                thread_id=conv_a,
                agent_id='assistant',
                title='Другой заголовок',
            ),
            now=_NOW + timedelta(minutes=1),
        )
        assert updated.title == 'Первый вопрос'
        assert updated.agent_id == 'assistant'
        assert updated.created_at == created.created_at

        with pytest.raises(ForbiddenError):
            await conversations.upsert(
                ConversationRecord(conversation_id=conv_a, user_id=user_b, thread_id=conv_a),
                now=_NOW,
            )

        # Arrange: assistant уникален по run_id, user-ходы — по message_id.
        run_one = ns.run('conv-run-1')
        run_two = ns.run('conv-run-2')
        first = await conversations.append(
            _message(
                ns=ns,
                conversation_id=conv_a,
                suffix='m-1',
                run_id=run_one,
                role='user',
                content='вопрос',
                created_at=_NOW,
            ),
            now=_NOW,
        )
        answer = await conversations.append(
            _message(
                ns=ns,
                conversation_id=conv_a,
                suffix='m-2',
                run_id=run_one,
                role='assistant',
                content='ответ',
                created_at=_NOW + timedelta(seconds=1),
            ),
            now=_NOW + timedelta(seconds=1),
        )
        second_turn = await conversations.append(
            _message(
                ns=ns,
                conversation_id=conv_a,
                suffix='m-3',
                run_id=run_two,
                role='user',
                content='второй ход',
                created_at=_NOW + timedelta(seconds=2),
            ),
            now=_NOW + timedelta(seconds=2),
        )
        assert first is not None
        assert answer is not None
        assert second_turn is not None
        assert first.seq < answer.seq < second_turn.seq

        # Повтор доставки и второй assistant того же запуска не создают строку.
        assert (
            await conversations.append(
                _message(
                    ns=ns,
                    conversation_id=conv_a,
                    suffix='m-1',
                    run_id=run_one,
                    role='user',
                    content='вопрос',
                    created_at=_NOW,
                ),
                now=_NOW,
            )
            is None
        )
        assert (
            await conversations.append(
                _message(
                    ns=ns,
                    conversation_id=conv_a,
                    suffix='m-4',
                    run_id=run_one,
                    role='assistant',
                    content='дубль ответа',
                    created_at=_NOW + timedelta(seconds=3),
                ),
                now=_NOW + timedelta(seconds=3),
            )
            is None
        )

        assert await conversations.last_message_seq(conv_a) == second_turn.seq
        assert [item.message_id for item in await conversations.list_messages(conv_a, limit=2)] == [
            answer.message_id,
            second_turn.message_id,
        ]
        # `limit=0` — пустая страница, а не «вся история».
        assert await conversations.list_messages(conv_a, limit=0) == ()
        assert [
            item.message_id for item in await conversations.list_messages_until(conv_a, max_seq=answer.seq, limit=10)
        ] == [first.message_id, answer.message_id]
        stored_first = await conversations.get_message_by_run(run_one, role='user')
        assert stored_first is not None
        assert stored_first.message_id == first.message_id

        # Одинаковое `created_at` разрешается стабильным tie-breaker по message_id.
        extra_turn = await conversations.append(
            _message(
                ns=ns,
                conversation_id=conv_a,
                suffix='m-5',
                run_id=run_one,
                role='user',
                content='ещё ход',
                created_at=_NOW,
            ),
            now=_NOW,
        )
        assert extra_turn is not None
        assert [item.message_id for item in await conversations.list_user_messages_for_run(run_one)] == sorted(
            [first.message_id, extra_turn.message_id]
        )

        assert [item.conversation_id for item in await conversations.list_for_user(user_id=user_a, limit=10)] == [
            conv_a
        ]
        assert await conversations.list_for_user(user_id=user_b, limit=10) == ()

        # Arrange: в чужом разговоре есть активный запуск.
        await conversations.upsert(
            ConversationRecord(conversation_id=conv_b, user_id=user_b, thread_id=conv_b),
            now=_NOW,
        )
        foreign_run = _run_record(
            ns=ns,
            user_id=user_b,
            conversation_id=conv_b,
            suffix='conv-run-b',
            created_at=_NOW,
        )
        await runs.accept_with_input(run=foreign_run, prompt='чужой ход', fingerprint='fp-b')

        # Assert: отказ по владельцу не зависит от состояния запуска и ничего не меняет.
        with pytest.raises(ForbiddenError):
            await conversations.delete(conversation_id=conv_b, user_id=user_a, now=_NOW)
        assert await conversations.get(conv_b) is not None

        # Arrange: активный запуск владельца блокирует удаление без мутаций.
        own_run = _run_record(
            ns=ns,
            user_id=user_a,
            conversation_id=conv_a,
            suffix='conv-run-a',
            created_at=_NOW,
        )
        await runs.accept_with_input(run=own_run, prompt='свой ход', fingerprint='fp-a')
        blocked = await conversations.delete(conversation_id=conv_a, user_id=user_a, now=_NOW)
        assert blocked.status is ConversationDeleteStatus.ACTIVE_RUN
        assert await conversations.get(conv_a) is not None

        # Act: после терминального статуса удаление прячет разговор от чтений.
        await runs.transition(run_id=own_run.run_id, status=RunStatus.COMPLETED, now=_NOW)
        deleted = await conversations.delete(conversation_id=conv_a, user_id=user_a, now=_NOW)
        assert deleted.status is ConversationDeleteStatus.DELETED

        # Assert: soft-delete скрывает разговор, повтор и отсутствие различаются.
        assert await conversations.get(conv_a) is None
        assert await conversations.list_for_user(user_id=user_a, limit=10) == ()
        repeated = await conversations.delete(conversation_id=conv_a, user_id=user_a, now=_NOW)
        assert repeated.status is ConversationDeleteStatus.ALREADY_DELETED
        absent = await conversations.delete(
            conversation_id=ns.conversation('conv-missing'),
            user_id=user_a,
            now=_NOW,
        )
        assert absent.status is ConversationDeleteStatus.ABSENT
        with pytest.raises(NotFoundError):
            await conversations.upsert(
                ConversationRecord(conversation_id=conv_a, user_id=user_a, thread_id=conv_a),
                now=_NOW,
            )

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(
                registry,
                ns,
                'DELETE FROM app.runs WHERE user_id LIKE $1',
                'DELETE FROM app.conversations WHERE user_id LIKE $1',
                'DELETE FROM app.deleted_conversations WHERE user_id LIKE $1',
            )
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_memory_repository_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Идемпотентность сегмента, замещение слота, optimistic locking и epoch."""
    pool_factory, registry = _db_fixtures(backend, request)
    connect = request.getfixturevalue('asyncpg_connect') if backend == 'postgres' else None
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:
        memory = storage.memory
        user_a = ns.user('mem-a')
        user_b = ns.user('mem-b')

        # Arrange: кандидат слота и повтор того же сегмента.
        candidate = _memory_record(
            user_id=user_a,
            content=f'{_SLOT}: remote',
            segment=ns.name('mem-seg-1'),
            created_at=_NOW,
            expires_at=_NOW + timedelta(days=30),
        )
        stored = await memory.propose(candidate)
        assert stored.memory_id == candidate.memory_id
        assert stored.status is MemoryStatus.CANDIDATE

        duplicate = await memory.propose(replace(candidate, memory_id=uuid4(), content='повтор сегмента'))
        assert duplicate.memory_id == candidate.memory_id
        # Тот же `memory_id` без сегмента — не идемпотентный повтор, а конфликт.
        with pytest.raises(VersionConflictError):
            await memory.propose(replace(candidate, source_segment_id=None, content='другой текст'))
        assert len(await memory.list_records(user_id=user_a, include_history=True)) == 1
        assert await memory.get(user_id=user_b, memory_id=candidate.memory_id) is None
        assert (
            await memory.current_for_slot(
                user_id=user_a,
                slot_key=_SLOT,
                scope_type=ScopeType.GLOBAL,
                scope_id=None,
                now=_NOW,
            )
            is None
        )

        # Act: подтверждение делает кандидата текущим значением слота.
        active = await memory.activate(
            user_id=user_a,
            memory_id=candidate.memory_id,
            expected_revision=1,
            now=_NOW,
        )
        assert active.status is MemoryStatus.ACTIVE
        assert active.confirmation_state is ConfirmationState.CONFIRMED
        assert active.valid_from == _NOW

        # Arrange: второе значение того же слота вытесняет первое.
        second = _memory_record(
            user_id=user_a,
            content=f'{_SLOT}: hybrid',
            value='hybrid',
            segment=ns.name('mem-seg-2'),
            created_at=_NOW + timedelta(minutes=1),
            expires_at=_NOW + timedelta(days=30),
        )
        await memory.propose(second)
        replaced = await memory.activate(
            user_id=user_a,
            memory_id=second.memory_id,
            expected_revision=1,
            now=_NOW + timedelta(minutes=1),
        )
        assert replaced.status is MemoryStatus.ACTIVE
        assert replaced.supersedes_id == candidate.memory_id

        current = await memory.current_for_slot(
            user_id=user_a,
            slot_key=_SLOT,
            scope_type=ScopeType.GLOBAL,
            scope_id=None,
            now=_NOW + timedelta(minutes=1),
        )
        assert current is not None
        assert current.memory_id == second.memory_id
        history = await memory.list_records(user_id=user_a, include_history=True)
        assert [item.memory_id for item in history] == [second.memory_id, candidate.memory_id]
        visible = await memory.list_records(user_id=user_a, include_history=False)
        assert [item.memory_id for item in visible] == [second.memory_id]

        # Assert: повторное подтверждение и чужая запись не проходят.
        with pytest.raises(VersionConflictError):
            await memory.activate(
                user_id=user_a,
                memory_id=second.memory_id,
                expected_revision=1,
                now=_NOW + timedelta(minutes=2),
            )
        with pytest.raises(NotFoundError):
            await memory.activate(
                user_id=user_b,
                memory_id=second.memory_id,
                expected_revision=1,
                now=_NOW + timedelta(minutes=2),
            )

        third = _memory_record(
            user_id=user_a,
            content=f'{_SLOT}: office',
            value='office',
            segment=ns.name('mem-seg-3'),
            created_at=_NOW + timedelta(minutes=2),
            expires_at=_NOW + timedelta(days=30),
        )
        await memory.propose(third)
        with pytest.raises(VersionConflictError):
            await memory.activate(
                user_id=user_a,
                memory_id=third.memory_id,
                expected_revision=7,
                now=_NOW + timedelta(minutes=2),
            )

        # Act: Forget All стирает содержимое и увеличивает поколение.
        state_before = await memory.state(user_id=user_a)
        assert state_before.memory_epoch == 0
        await memory.forget_all(user_id=user_a, now=_NOW + timedelta(minutes=5))
        state_after = await memory.state(user_id=user_a)
        assert state_after.memory_epoch == state_before.memory_epoch + 1
        assert state_after.memory_revision == state_before.memory_revision + 1

        # Assert: записи недоступны, а запись со старой эпохой отбрасывается.
        assert await memory.list_records(user_id=user_a, include_history=True) == []
        assert await memory.get(user_id=user_a, memory_id=second.memory_id) is None
        assert (
            await memory.search(
                user_id=user_a,
                query='hybrid',
                time_intent='current',
                limit=10,
                now=_NOW + timedelta(minutes=5),
            )
            == []
        )
        with pytest.raises(MemoryEpochChangedError):
            await memory.propose(
                _memory_record(
                    user_id=user_a,
                    content=f'{_SLOT}: office',
                    value='office',
                    segment=ns.name('mem-seg-4'),
                    created_at=_NOW + timedelta(minutes=6),
                    expires_at=_NOW + timedelta(days=30),
                ),
                expected_epoch=state_before.memory_epoch,
            )

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.users WHERE user_id LIKE $1')
            await _ensure_users(connect, ns.user('mem-a'), ns.user('mem-b'))
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())


@pytest.mark.parametrize('backend', PARITY_BACKENDS, ids=PARITY_BACKENDS)
def test_user_mcp_repository_parity(  # noqa: PLR0915 - линейный parity-сценарий порта
    backend: ParityBackend,
    run_namespace: Any,
    selector_run: Callable[[Any], Any],
    request: pytest.FixtureRequest,
) -> None:
    """Ревизия сервера, подтверждение инструментов, владелец и exposed-набор."""
    pool_factory, registry = _db_fixtures(backend, request)
    connect = request.getfixturevalue('asyncpg_connect') if backend == 'postgres' else None
    ns = run_namespace

    async def _scenario(storage: StorageBundle) -> None:  # noqa: PLR0915 - линейный parity-сценарий порта
        user_mcp = storage.user_mcp
        user_a = ns.user('mcp-a')
        user_b = ns.user('mcp-b')
        server = UserMCPServer(
            server_id=ns.name('srv'),
            user_id=user_a,
            name=ns.name('cal'),
            url='https://mcp.example.com/mcp',
        )

        # Arrange: имя сервера уникально в рамках владельца.
        created = await user_mcp.create_server(server)
        assert created.revision == 1
        assert created.status is UserMCPServerStatus.ACTIVE
        by_name = await user_mcp.get_server_by_name(user_id=user_a, name=server.name)
        assert by_name is not None
        assert by_name.server_id == server.server_id
        with pytest.raises(VersionConflictError):
            await user_mcp.create_server(replace(server, server_id=ns.name('srv-dup')))

        # Arrange: каталог из двух инструментов, подтверждение — отдельным шагом.
        tool_read = _tool(
            server_id=server.server_id,
            user_id=user_a,
            name='list_events',
            schema_hash='hash-read',
            risk=MCPToolRisk.READ,
        )
        tool_delete = _tool(
            server_id=server.server_id,
            user_id=user_a,
            name='delete_event',
            schema_hash='hash-delete',
            risk=MCPToolRisk.DESTRUCTIVE,
        )
        await user_mcp.replace_tools(user_id=user_a, server_id=server.server_id, tools=[tool_read, tool_delete])
        catalog = {tool.name: tool for tool in await user_mcp.list_tools(user_id=user_a, server_id=server.server_id)}
        assert sorted(catalog) == ['delete_event', 'list_events']
        assert not any(tool.enabled for tool in catalog.values())
        assert await user_mcp.list_exposed(user_id=user_a) == []

        # Assert: пакетное чтение каталогов совпадает с поштучным; чужой и пустой — по контракту.
        empty = await user_mcp.create_server(
            UserMCPServer(
                server_id=ns.name('srv-empty'),
                user_id=user_a,
                name=ns.name('empty'),
                url='https://empty.example.com/mcp',
            )
        )
        batch = await user_mcp.list_tools_for_servers(
            user_id=user_a,
            server_ids=[server.server_id, empty.server_id, ns.name('missing')],
        )
        assert batch == {
            server.server_id: await user_mcp.list_tools(user_id=user_a, server_id=server.server_id),
            empty.server_id: [],
        }
        assert await user_mcp.list_tools_for_servers(user_id=user_b, server_ids=[server.server_id]) == {}

        # Act: подтверждение инструмента поднимает ревизию сервера.
        enabled = await user_mcp.set_tool_enabled(
            user_id=user_a,
            server_id=server.server_id,
            tool_name='list_events',
            enabled=True,
        )
        assert enabled.enabled is True
        after_enable = await user_mcp.get_server(user_id=user_a, server_id=server.server_id)
        assert after_enable is not None
        assert after_enable.revision == created.revision + 1
        assert [(pair[0].server_id, pair[1].name) for pair in await user_mcp.list_exposed(user_id=user_a)] == [
            (server.server_id, 'list_events')
        ]

        # Assert: подтверждение держится только при том же schema_hash.
        await user_mcp.replace_tools(
            user_id=user_a,
            server_id=server.server_id,
            tools=[
                replace(tool_read, description='новое описание'),
                _tool(
                    server_id=server.server_id,
                    user_id=user_a,
                    name='update_event',
                    schema_hash='hash-update',
                    risk=MCPToolRisk.WRITE,
                ),
            ],
        )
        catalog = {tool.name: tool for tool in await user_mcp.list_tools(user_id=user_a, server_id=server.server_id)}
        assert catalog['list_events'].enabled is True
        assert catalog['update_event'].enabled is False
        assert 'delete_event' not in catalog

        await user_mcp.replace_tools(
            user_id=user_a,
            server_id=server.server_id,
            tools=[replace(tool_read, schema_hash='hash-changed')],
        )
        catalog = {tool.name: tool for tool in await user_mcp.list_tools(user_id=user_a, server_id=server.server_id)}
        assert catalog['list_events'].enabled is False

        # Assert: optimistic locking и неизменяемая идентичность сервера.
        current = await user_mcp.get_server(user_id=user_a, server_id=server.server_id)
        assert current is not None
        with pytest.raises(VersionConflictError):
            await user_mcp.update_server(
                replace(current, status=UserMCPServerStatus.DISABLED),
                expected_revision=current.revision - 1,
            )
        updated = await user_mcp.update_server(
            replace(
                current,
                status=UserMCPServerStatus.DISABLED,
                allow_data_egress=True,
            ),
            expected_revision=current.revision,
        )
        assert updated.status is UserMCPServerStatus.DISABLED
        assert updated.allow_data_egress is True
        assert updated.revision == current.revision + 1

        renamed = await user_mcp.update_server(
            replace(updated, name=ns.name('other'), url='https://other.example.com/mcp'),
            expected_revision=updated.revision,
        )
        assert renamed.name == server.name
        assert renamed.url == server.url
        assert renamed.revision == updated.revision + 1
        assert await user_mcp.list_exposed(user_id=user_a) == []

        # Assert: чужой владелец не видит и не меняет сервер.
        assert await user_mcp.get_server(user_id=user_b, server_id=server.server_id) is None
        assert await user_mcp.list_tools(user_id=user_b, server_id=server.server_id) == []
        with pytest.raises(NotFoundError):
            await user_mcp.set_tool_enabled(
                user_id=user_b,
                server_id=server.server_id,
                tool_name='list_events',
                enabled=True,
            )
        await user_mcp.delete_server(user_id=user_b, server_id=server.server_id)
        assert await user_mcp.get_server(user_id=user_a, server_id=server.server_id) is not None

        # Act: удаление владельцем идемпотентно и снимает инструменты.
        await user_mcp.delete_server(user_id=user_a, server_id=server.server_id)
        assert await user_mcp.get_server(user_id=user_a, server_id=server.server_id) is None
        assert await user_mcp.list_tools(user_id=user_a, server_id=server.server_id) == []
        await user_mcp.delete_server(user_id=user_a, server_id=server.server_id)

    async def _run() -> None:
        if registry is not None:
            _register_cleanup(registry, ns, 'DELETE FROM app.users WHERE user_id LIKE $1')
            await _ensure_users(connect, ns.user('mcp-a'), ns.user('mcp-b'))
        async with parity_storage(backend, pool_factory=pool_factory) as storage:
            await _scenario(storage)

    selector_run(_run())
