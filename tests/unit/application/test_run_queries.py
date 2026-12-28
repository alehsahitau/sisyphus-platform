"""Тесты запроса снимка запуска (`GetRunSnapshotQuery`): курсор, границы страницы, ACL-ошибки."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import (
    CountingProposalRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
)

from src.application.approvals.dto import Decision, DecisionValue, Proposal
from src.application.approvals.queries import GetProposalsQuery
from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.queries import (
    MAX_EVENT_PAGE,
    GetActiveRunQuery,
    GetConversationRunQuery,
    GetRunQuery,
    GetRunResumePlanQuery,
    GetRunSnapshotQuery,
)


def _now() -> datetime:
    """Детерминированное время для координатора."""
    return datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


async def _fixture() -> tuple[GetRunSnapshotQuery, RunCoordinator, str]:
    """Подготовить запуск с тремя семантическими событиями и вернуть id."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore()
    runs.attach_events(events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=_now)
    query = GetRunSnapshotQuery(runs=runs)

    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
    )
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    for kind, payload in (
        (EventKind.RUN_ACCEPTED, {'status': RunStatus.ACCEPTED.value}),
        (EventKind.MESSAGE_FINAL, {'text': 'Готово'}),
        (EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
    ):
        await coordinator.record(RunEventRecord.from_envelope(factory.emit(kind, payload)))
    return query, coordinator, record.run_id


async def test_snapshot_returns_state_and_all_events() -> None:
    """Снимок содержит состояние запуска, все события и курсор последнего события."""
    query, _coordinator, run_id = await _fixture()

    snapshot = await query.execute(run_id=run_id, actor_user_id='usr_1')

    assert snapshot.run.run_id == run_id
    assert [event.kind for event in snapshot.events] == [
        EventKind.RUN_ACCEPTED,
        EventKind.MESSAGE_FINAL,
        EventKind.RUN_TERMINAL,
    ]
    assert snapshot.next_seq == snapshot.events[-1].seq


async def test_snapshot_continues_after_cursor_without_duplicates() -> None:
    """Курсор `next_seq` продолжает чтение строго после последнего полученного события."""
    query, _coordinator, run_id = await _fixture()
    first_page = await query.execute(run_id=run_id, actor_user_id='usr_1', limit=2)

    second_page = await query.execute(run_id=run_id, actor_user_id='usr_1', after_seq=first_page.next_seq)

    first_ids = {event.event_id for event in first_page.events}
    assert second_page.events
    assert not first_ids & {event.event_id for event in second_page.events}
    assert second_page.next_seq > first_page.next_seq


async def test_snapshot_without_new_events_keeps_cursor() -> None:
    """Если новых событий нет, `next_seq` равен курсору клиента (не откатывается)."""
    query, _coordinator, run_id = await _fixture()
    full = await query.execute(run_id=run_id, actor_user_id='usr_1')

    tail = await query.execute(run_id=run_id, actor_user_id='usr_1', after_seq=full.next_seq)

    assert tail.events == ()
    assert tail.next_seq == full.next_seq


async def test_snapshot_of_run_without_events_keeps_cursor() -> None:
    """Запуск без журнала даёт пустую страницу и не откатывает курсор клиента."""
    # Arrange
    runs = InMemoryRunRepository()
    runs.attach_events(InMemoryRunEventStore())
    await runs.create(
        RunRecord(
            run_id='run-bare',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_1',
            agent_id='assistant',
        )
    )
    query = GetRunSnapshotQuery(runs=runs)

    # Act
    snapshot = await query.execute(run_id='run-bare', actor_user_id='usr_1', after_seq=4)

    # Assert
    assert snapshot.events == ()
    assert snapshot.next_seq == 4


async def test_snapshot_page_is_bounded() -> None:
    """`limit` ограничивает страницу и курсор указывает на последнее отданное событие."""
    query, _coordinator, run_id = await _fixture()

    page = await query.execute(run_id=run_id, actor_user_id='usr_1', limit=1)

    assert len(page.events) == 1
    assert page.next_seq == page.events[0].seq


async def test_snapshot_rejects_unknown_run() -> None:
    """Неизвестный запуск — типизированный `NotFoundError`."""
    query, _coordinator, _run_id = await _fixture()

    with pytest.raises(NotFoundError):
        await query.execute(run_id='no-such-run', actor_user_id='usr_1')


async def test_snapshot_rejects_foreign_run() -> None:
    """Чужой `run_id` не отдаёт журнал и текст ответа."""
    query, _coordinator, run_id = await _fixture()

    with pytest.raises(ForbiddenError):
        await query.execute(run_id=run_id, actor_user_id='usr_other')


@pytest.mark.parametrize(
    ('kwargs', 'expected'),
    [
        ({'after_seq': -2}, 'меньше -1'),
        ({'limit': 0}, 'диапазоне'),
        ({'limit': MAX_EVENT_PAGE + 1}, 'диапазоне'),
    ],
)
async def test_snapshot_validates_pagination(kwargs: dict[str, Any], expected: str) -> None:
    """Некорректная пагинация отклоняется до обращения к хранилищу."""
    query, _coordinator, run_id = await _fixture()

    with pytest.raises(InvalidCommandError, match=expected):
        await query.execute(run_id=run_id, actor_user_id='usr_1', **kwargs)


async def test_conversation_run_state_restores_terminal_outcome() -> None:
    """Без активного запуска возвращается последний терминальный и его причина.

    Именно этой пары не хватало после reload: `app.runs.status` даёт `failed`,
    а `run.terminal` — текст причины, который живёт только в payload события.
    """
    # Arrange
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    await runs.create(
        RunRecord(
            run_id='run-failed',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_1',
            agent_id='assistant',
            status=RunStatus.FAILED,
            error_code='internal',
            error_message='Сбой провайдера.',
        )
    )
    factory = EventFactory(run_id='run-failed', conversation_id='conv-1')
    await events.append(
        [
            RunEventRecord.from_envelope(
                factory.emit(
                    EventKind.RUN_TERMINAL,
                    {
                        'status': RunStatus.FAILED.value,
                        'error': {'code': 'internal', 'message': 'Сбой провайдера.'},
                    },
                )
            )
        ]
    )
    query = GetConversationRunQuery(runs=runs, events=events)

    # Act
    state = await query.execute(conversation_id='conv-1', actor_user_id='usr_1')

    # Assert
    assert state.active is None
    assert state.terminal is not None
    assert state.terminal.run.status is RunStatus.FAILED
    assert state.terminal.event is not None
    assert state.terminal.event.payload['error'] == {'code': 'internal', 'message': 'Сбой провайдера.'}


async def test_conversation_run_state_prefers_active_run() -> None:
    """Активный запуск отдаётся с журналом, терминальное поле остаётся пустым."""
    # Arrange
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(runs=runs, events=events, clock=_now)
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
    )
    query = GetConversationRunQuery(runs=runs, events=events)

    # Act
    state = await query.execute(conversation_id='conv-1', actor_user_id='usr_1')

    # Assert
    assert state.terminal is None
    assert state.active is not None
    assert state.active.run.run_id == record.run_id


async def test_conversation_run_state_hides_foreign_terminal_run() -> None:
    """Терминальный запуск другого пользователя не отдаётся ни в каком виде."""
    # Arrange
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    await runs.create(
        RunRecord(
            run_id='run-foreign',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_other',
            agent_id='assistant',
            status=RunStatus.CANCELLED,
        )
    )
    query = GetConversationRunQuery(runs=runs, events=events)

    # Act / Assert
    with pytest.raises(ForbiddenError):
        await query.execute(conversation_id='conv-1', actor_user_id='usr_1')


async def test_conversation_run_state_is_empty_without_runs() -> None:
    """Разговор без запусков не выдумывает статус: оба поля пусты."""
    # Arrange
    query = GetConversationRunQuery(runs=InMemoryRunRepository(), events=InMemoryRunEventStore())

    # Act
    state = await query.execute(conversation_id='conv-1', actor_user_id='usr_1')

    # Assert
    assert state.active is None
    assert state.terminal is None


@pytest.mark.parametrize(
    ('conversation_id', 'actor_user_id'),
    [('', 'usr_1'), ('conv-1', '  ')],
)
async def test_conversation_run_state_validates_actor_and_conversation(
    conversation_id: str,
    actor_user_id: str,
) -> None:
    """Пустые идентификаторы отклоняются до обращения к хранилищу."""
    # Arrange
    query = GetConversationRunQuery(runs=InMemoryRunRepository(), events=InMemoryRunEventStore())

    # Act / Assert
    with pytest.raises(InvalidCommandError):
        await query.execute(conversation_id=conversation_id, actor_user_id=actor_user_id)


async def test_proposals_query_filters_foreign_and_missing_ids() -> None:
    """Карточки HITL отдаются только владельцу; чужие и исчезнувшие id пропускаются."""
    proposals = InMemoryProposalRepository()
    own = Proposal(
        proposal_id='p-own',
        run_id='run-1',
        conversation_id='conv-1',
        user_id='usr_1',
        profile_id='pf-1',
        section='summary',
        before_text='a',
        after_text='b',
        rationale='r',
        base_version=1,
        proposal_hash='h1',
    )
    foreign = Proposal(
        proposal_id='p-foreign',
        run_id='run-2',
        conversation_id='conv-2',
        user_id='usr_other',
        profile_id='pf-2',
        section='title',
        before_text='a',
        after_text='b',
        rationale='r',
        base_version=1,
        proposal_hash='h2',
    )
    await proposals.create(own)
    await proposals.create(foreign)
    query = GetProposalsQuery(proposals=proposals)

    result = await query.execute(
        proposal_ids=('p-own', 'p-foreign', 'p-missing'),
        actor_user_id='usr_1',
    )

    assert [item.proposal_id for item in result] == ['p-own']


async def test_proposals_query_reads_owned_cards_in_one_batch() -> None:
    """Карточки HITL читаются одним пакетным запросом с сохранением порядка id."""
    # Arrange
    proposals = CountingProposalRepository()
    for proposal_id, user_id, run_id in (
        ('p-own-1', 'usr_1', 'run-1'),
        ('p-own-2', 'usr_1', 'run-1'),
        ('p-foreign', 'usr_other', 'run-2'),
    ):
        await proposals.create(
            Proposal(
                proposal_id=proposal_id,
                run_id=run_id,
                conversation_id='conv-1',
                user_id=user_id,
                profile_id='pf-1',
                section='summary',
                before_text='a',
                after_text='b',
                rationale='r',
                base_version=1,
                proposal_hash=f'h-{proposal_id}',
            )
        )
    query = GetProposalsQuery(proposals=proposals)

    # Act
    result = await query.execute(
        proposal_ids=('p-own-2', 'p-own-1', 'p-foreign', 'p-missing', 'p-own-2'),
        actor_user_id='usr_1',
    )

    # Assert: один пакетный вызов, без одиночных чтений; чужие и отсутствующие пропущены.
    assert [item.proposal_id for item in result] == ['p-own-2', 'p-own-1']
    assert proposals.proposal_batch_calls == [
        (['p-own-2', 'p-own-1', 'p-foreign', 'p-missing'], 'usr_1'),
    ]
    assert proposals.proposal_single_calls == []


async def test_proposals_query_without_ids_skips_repository() -> None:
    """Пустой набор id не делает запрос в хранилище."""
    # Arrange
    proposals = CountingProposalRepository()
    query = GetProposalsQuery(proposals=proposals)

    # Act
    result = await query.execute(proposal_ids=(), actor_user_id='usr_1')

    # Assert
    assert result == ()
    assert proposals.proposal_batch_calls == []
    assert proposals.proposal_single_calls == []


async def test_active_run_is_restored_for_owner_only() -> None:
    """Активный run разговора читается владельцем; чужой actor получает Forbidden."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore()
    coordinator = RunCoordinator(runs=runs, events=events, clock=_now)
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
    )
    query = GetActiveRunQuery(runs=runs, events=events)

    snapshot = await query.execute(conversation_id='conv-1', actor_user_id='usr_1')
    assert snapshot is not None
    assert snapshot.run.run_id == record.run_id

    with pytest.raises(ForbiddenError):
        await query.execute(conversation_id='conv-1', actor_user_id='usr_other')

    assert await query.execute(conversation_id='conv-empty', actor_user_id='usr_1') is None


async def test_active_run_snapshot_is_bounded_and_tail_is_read_by_polling() -> None:
    """Снимок активного run отдаёт страницу `MAX_EVENT_PAGE`, хвост — по курсору."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore()
    runs.attach_events(events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=_now)
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
    )
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    total = MAX_EVENT_PAGE + 3
    for index in range(total):
        await coordinator.record(
            RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running', 'index': index}))
        )

    active = GetActiveRunQuery(runs=runs, events=events)
    snapshot = await active.execute(conversation_id='conv-1', actor_user_id='usr_1')

    assert snapshot is not None
    assert len(snapshot.events) == MAX_EVENT_PAGE
    assert snapshot.next_seq == snapshot.events[-1].seq

    tail = await GetRunSnapshotQuery(runs=runs).execute(
        run_id=record.run_id,
        actor_user_id='usr_1',
        after_seq=snapshot.next_seq,
    )
    assert len(tail.events) == total - MAX_EVENT_PAGE
    assert tail.events[0].seq > snapshot.next_seq


async def test_event_page_at_1001_returns_tail_without_loss_or_duplicates() -> None:
    """Граница 1000/1001: первая страница + хвост по курсору дают весь журнал без пропусков."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore()
    runs.attach_events(events)
    coordinator = RunCoordinator(runs=runs, events=events, clock=_now)
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
    )
    factory = EventFactory(run_id=record.run_id, conversation_id='conv-1')
    total = MAX_EVENT_PAGE + 1
    for index in range(total):
        await coordinator.record(
            RunEventRecord.from_envelope(factory.emit(EventKind.RUN_STATUS, {'status': 'running', 'index': index}))
        )

    # Act: первая страница активного run и добор хвоста ровно с её курсора.
    snapshot = await GetActiveRunQuery(runs=runs, events=events).execute(
        conversation_id='conv-1',
        actor_user_id='usr_1',
    )
    assert snapshot is not None
    tail = await GetRunSnapshotQuery(runs=runs).execute(
        run_id=record.run_id,
        actor_user_id='usr_1',
        after_seq=snapshot.next_seq,
    )

    # Assert: обе страницы вместе покрывают журнал без пропусков и дублей.
    assert len(snapshot.events) == MAX_EVENT_PAGE
    assert snapshot.next_seq == snapshot.events[-1].seq
    assert len(tail.events) == 1
    assert tail.events[0].seq == snapshot.next_seq + 1
    seqs = [item.seq for item in (*snapshot.events, *tail.events)]
    assert len(seqs) == total
    assert len(set(seqs)) == total
    assert max(seqs) - min(seqs) + 1 == total


async def test_get_run_query_foreign_and_unknown_are_uniform() -> None:
    """Чужой и неизвестный запуск неразличимы: единый `NotFoundError`."""
    # Arrange
    runs = InMemoryRunRepository()
    await runs.create(
        RunRecord(
            run_id='run-own',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_1',
            agent_id='assistant',
        )
    )
    query = GetRunQuery(runs=runs)

    # Act / Assert: владелец видит запуск, чужой и неизвестный — 404.
    assert (await query.execute(run_id='run-own', actor_user_id='usr_1')).run_id == 'run-own'
    with pytest.raises(NotFoundError):
        await query.execute(run_id='run-own', actor_user_id='usr_other')
    with pytest.raises(NotFoundError):
        await query.execute(run_id='run-missing', actor_user_id='usr_1')


async def _decided_batch(proposals: CountingProposalRepository, *, run_id: str) -> None:
    """Создать последний batch из трёх предложений и записать по ним решения."""
    now = _now()
    outcomes: tuple[DecisionValue, ...] = ('approve', 'reject', 'approve')
    for index, decision_value in enumerate(outcomes):
        proposal_id = f'prop-batch-{index}'
        await proposals.create(
            Proposal(
                proposal_id=proposal_id,
                run_id=run_id,
                conversation_id='conv-1',
                user_id='usr_1',
                profile_id='usr_1',
                section='summary',
                before_text='old',
                after_text=f'new-{index}',
                rationale='batch',
                base_version=1,
                proposal_hash=f'hash-{index}',
                batch_id='batch-1',
                action_index=index,
                created_at=now,
                updated_at=now,
            )
        )
        await proposals.decide(
            decision=Decision(
                decision_id=f'dec-batch-{index}',
                proposal_id=proposal_id,
                actor_id='usr_1',
                decision=decision_value,
                comment='не подходит' if decision_value == 'reject' else '',
                created_at=now,
            ),
            now=now,
        )


async def test_resume_plan_reads_batch_decisions_in_one_query() -> None:
    """План собирает решения batch'а одним запросом, а не по предложению."""
    # Arrange: run ждёт HITL, в последнем batch'е три решённых предложения.
    runs = InMemoryRunRepository()
    proposals = CountingProposalRepository()
    await runs.create(
        RunRecord(
            run_id='run-resume',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id='usr_1',
            agent_id='assistant',
            status=RunStatus.AWAITING_DECISION,
        )
    )
    await _decided_batch(proposals, run_id='run-resume')
    query = GetRunResumePlanQuery(runs=runs, proposals=proposals)

    # Act: построение плана продолжения.
    plan = await query.execute(run_id='run-resume', actor_user_id='usr_1')

    # Assert: одно пакетное чтение, ни одного одиночного; порядок — `action_index`.
    assert plan is not None
    assert plan.decisions == (
        {'type': 'approve'},
        {'type': 'reject', 'message': 'не подходит'},
        {'type': 'approve'},
    )
    assert proposals.batch_calls == [['prop-batch-0', 'prop-batch-1', 'prop-batch-2']]
    assert proposals.single_calls == []


async def test_resume_plans_batch_reads_runs_proposals_and_decisions_once() -> None:
    """Пакет планов: один get_many, один list_by_runs, один get_decisions."""
    # Arrange: два своих awaiting-запуска, один терминальный, чужой и отсутствующий.
    runs = InMemoryRunRepository()
    proposals = CountingProposalRepository()
    for run_id, status in (
        ('run-a', RunStatus.AWAITING_DECISION),
        ('run-b', RunStatus.AWAITING_DECISION),
        ('run-done', RunStatus.COMPLETED),
    ):
        await runs.create(
            RunRecord(
                run_id=run_id,
                conversation_id=f'conv-{run_id}',
                thread_id=f'conv-{run_id}',
                user_id='usr_1',
                agent_id='assistant',
                status=status,
            )
        )
    await runs.create(
        RunRecord(
            run_id='run-foreign',
            conversation_id='conv-foreign',
            thread_id='conv-foreign',
            user_id='usr_other',
            agent_id='assistant',
            status=RunStatus.AWAITING_DECISION,
        )
    )
    await _decided_batch(proposals, run_id='run-a')
    outcomes: tuple[DecisionValue, ...] = ('approve', 'reject')
    for index, decision in enumerate(outcomes):
        proposal_id = f'prop-run-b-{index}'
        await proposals.create(
            Proposal(
                proposal_id=proposal_id,
                run_id='run-b',
                conversation_id='conv-run-b',
                user_id='usr_1',
                profile_id='usr_1',
                section='summary',
                before_text='old',
                after_text='new',
                rationale='batch',
                base_version=1,
                proposal_hash=f'hash-b-{index}',
                batch_id='batch-b',
                action_index=index,
                created_at=_now(),
                updated_at=_now(),
            )
        )
        await proposals.decide(
            decision=Decision(
                decision_id=f'dec-run-b-{index}',
                proposal_id=proposal_id,
                actor_id='usr_1',
                decision=decision,
                comment='причина B' if decision == 'reject' else '',
                created_at=_now(),
            ),
            now=_now(),
        )
    query = GetRunResumePlanQuery(runs=runs, proposals=proposals)

    # Act
    plans = await query.execute_many(
        run_ids=('run-a', 'run-b', 'run-done', 'run-foreign', 'run-missing', 'run-a'),
        actor_user_id='usr_1',
    )

    # Assert: планы только своих awaiting-запусков, все чтения батчевые.
    assert set(plans) == {'run-a', 'run-b'}
    assert plans['run-a'].decisions == (
        {'type': 'approve'},
        {'type': 'reject', 'message': 'не подходит'},
        {'type': 'approve'},
    )
    assert plans['run-b'].decisions == ({'type': 'approve'}, {'type': 'reject', 'message': 'причина B'})
    assert len(proposals.run_batch_calls) == 1
    assert set(proposals.run_batch_calls[0]) == {'run-a', 'run-b'}
    assert proposals.run_calls == []
    assert len(proposals.batch_calls) == 1
    assert set(proposals.batch_calls[0]) == {
        'prop-batch-0',
        'prop-batch-1',
        'prop-batch-2',
        'prop-run-b-0',
        'prop-run-b-1',
    }
    assert proposals.single_calls == []


async def test_resume_plans_batch_skips_incomplete_batch_and_empty_input() -> None:
    """Неполный batch не получает план; пустой набор id не читает хранилище."""
    # Arrange: один proposal batch'а решён, второй остаётся pending.
    runs = InMemoryRunRepository()
    proposals = CountingProposalRepository()
    await runs.create(
        RunRecord(
            run_id='run-incomplete',
            conversation_id='conv-incomplete',
            thread_id='conv-incomplete',
            user_id='usr_1',
            agent_id='assistant',
            status=RunStatus.AWAITING_DECISION,
        )
    )
    for index in range(2):
        await proposals.create(
            Proposal(
                proposal_id=f'prop-incomplete-{index}',
                run_id='run-incomplete',
                conversation_id='conv-incomplete',
                user_id='usr_1',
                profile_id='usr_1',
                section='summary',
                before_text='old',
                after_text='new',
                rationale='batch',
                base_version=1,
                proposal_hash=f'hash-incomplete-{index}',
                batch_id='batch-incomplete',
                action_index=index,
                created_at=_now(),
                updated_at=_now(),
            )
        )
    await proposals.decide(
        decision=Decision(
            decision_id='dec-incomplete-0',
            proposal_id='prop-incomplete-0',
            actor_id='usr_1',
            decision='approve',
            created_at=_now(),
        ),
        now=_now(),
    )
    query = GetRunResumePlanQuery(runs=runs, proposals=proposals)

    # Act / Assert
    assert await query.execute_many(run_ids=('run-incomplete',), actor_user_id='usr_1') == {}
    assert await query.execute_many(run_ids=(), actor_user_id='usr_1') == {}
    with pytest.raises(InvalidCommandError):
        await query.execute_many(run_ids=('run-incomplete',), actor_user_id=' ')
