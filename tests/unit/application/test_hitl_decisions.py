"""Тесты транзакционного решения HITL: run-state, TTL, гонка и replay."""

from __future__ import annotations

import inspect
import itertools
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage import (
    CountingProposalRepository,
    InMemoryProposalDecisionUnitOfWork,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunRepository,
    InMemoryWriteOperationJournal,
)
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.approvals.dto import Decision
from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.application.approvals.proposal_service import ProposalService
from src.application.approvals.resolve_approval import ResolveApprovalUseCase, code_for
from src.application.errors import (
    AlreadyResolvedError,
    InternalApplicationError,
    InvalidCommandError,
)
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.shared.operations import UNKNOWN_CODE, WriteOperationRunner, payload_hash as compute_payload_hash
from src.infrastructure.logging import clear_log_context

_USER = 'usr_1'
_RUN = 'run-1'


class _Clock:
    """Управляемые часы для TTL."""

    def __init__(self, now: datetime) -> None:
        """Зафиксировать время."""
        self.now = now

    def __call__(self) -> datetime:
        """Вернуть текущее «время»."""
        return self.now


@dataclass(slots=True)
class _Stack:
    """Стенд HITL-решения поверх in-memory."""

    proposals: InMemoryProposalRepository
    journal: InMemoryWriteOperationJournal
    runs: InMemoryRunRepository
    service: ProposalService
    resolve: ResolveApprovalUseCase
    clock: _Clock


async def _stack(*, proposals: InMemoryProposalRepository | None = None) -> _Stack:
    """Собрать run в awaiting_decision, proposal-сервис и UoW."""
    clock = _Clock(datetime(2026, 10, 30, 12, 0, tzinfo=UTC))
    proposals = proposals if proposals is not None else InMemoryProposalRepository()
    journal = InMemoryWriteOperationJournal()
    runs = InMemoryRunRepository()
    coordinator = RunCoordinator(runs=runs, events=InMemoryRunEventStore(), clock=clock)
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
        run_id=_RUN,
    )
    await runs.transition(run_id=record.run_id, status=RunStatus.AWAITING_DECISION, now=clock())
    proposal_ids = itertools.count(1)
    service = ProposalService(
        proposals=proposals,
        clock=clock,
        id_factory=lambda: f'prop-{next(proposal_ids)}',
    )
    resolve = ResolveApprovalUseCase(
        uow=InMemoryProposalDecisionUnitOfWork(
            runs=runs,
            proposals=proposals,
            journal=journal,
        ),
        clock=clock,
        id_factory=lambda: 'dec-1',
        approval_ttl=timedelta(hours=24),
    )
    return _Stack(
        proposals=proposals,
        journal=journal,
        runs=runs,
        service=service,
        resolve=resolve,
        clock=clock,
    )


async def _propose(stack: _Stack) -> str:
    """Создать durable-предложение вызова внешнего инструмента."""
    proposal = await stack.service.create_from_action(
        run_id=_RUN,
        conversation_id='conv-1',
        user_id=_USER,
        action={
            'name': 'mcp__user_tools__send_message',
            'id': 'call-1',
            'args': {'channel': 'general', 'text': 'Отчёт готов.'},
        },
    )
    assert proposal is not None
    return proposal.proposal_id


async def _ok_action() -> dict[str, str]:
    """Фейковое write-действие: контракт `WriteOperationRunner` требует Awaitable."""
    return {'status': 'ok'}


async def test_decision_requires_awaiting_run() -> None:
    """Решение по предложению отклоняется, если запуск уже не ждёт HITL."""
    stack = await _stack()
    proposal_id = await _propose(stack)
    await stack.runs.transition(run_id=_RUN, status=RunStatus.RUNNING, now=stack.clock())

    with pytest.raises(AlreadyResolvedError):
        await stack.resolve.execute(actor_user_id=_USER, proposal_id=proposal_id, decision='approve')

    assert (await stack.proposals.get_decision(proposal_id)) is None


async def test_decision_rejects_overlong_comment_before_transaction() -> None:
    """Предел комментария держит сценарий и не оставляет частичных мутаций."""
    # Arrange
    stack = await _stack()
    proposal_id = await _propose(stack)

    # Act / Assert
    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute(
            actor_user_id=_USER,
            proposal_id=proposal_id,
            decision='approve',
            comment='x' * (MAX_DECISION_COMMENT_CHARS + 1),
        )

    assert raised.value.details == {'reason': 'comment_too_long', 'limit': MAX_DECISION_COMMENT_CHARS}
    assert await stack.proposals.get_decision(proposal_id) is None


def test_resolve_approval_does_not_depend_on_store() -> None:
    """Решение HITL не синхронизирует память: ни порта Store, ни пост-коммитного hook'а."""
    assert 'memory_store' not in inspect.signature(ResolveApprovalUseCase).parameters
    assert not hasattr(ResolveApprovalUseCase, '_sync_memory')


async def test_unknown_write_outcome_is_not_a_client_error() -> None:
    """`unknown_outcome` — не «данные изменились»: отдельный код и ERROR с `operation_id`."""
    # Arrange: журнал уже содержит `unknown`-операцию по этому ключу.
    clear_log_context()
    buf, _ = _capture_json_logs()
    journal = InMemoryWriteOperationJournal()
    runner = WriteOperationRunner(journal=journal, clock=lambda: datetime(2026, 10, 30, 12, 0, tzinfo=UTC))
    operation_id = 'proposal:prop-1'
    await journal.begin(
        operation_id=operation_id,
        run_id=_RUN,
        tool_name='mcp__user_tools__send_message',
        payload_hash=compute_payload_hash({}),
        request={},
        now=datetime(2026, 10, 30, 12, 0, tzinfo=UTC),
    )
    await journal.mark_unknown(operation_id=operation_id, now=datetime(2026, 10, 30, 12, 0, tzinfo=UTC))

    # Act: повторный вызов write-операции.
    result = await runner.run(
        run_id=_RUN,
        tool_name='mcp__user_tools__send_message',
        payload={},
        operation_id=operation_id,
        action=_ok_action,
    )

    # Assert: исход не повторён вслепую, причина в логе.
    assert result['error_code'] == UNKNOWN_CODE
    assert result['retryable'] is False
    record = next(
        item for item in _parse_json_lines(buf) if item['message'] == 'write-операция не применена: исход неизвестен'
    )
    assert record['level'] == 'ERROR'
    assert record['run_id'] == _RUN
    assert record['operation_id'] == operation_id
    assert record['error_type'] == UNKNOWN_CODE


async def test_pending_write_is_reported_as_operation_in_progress() -> None:
    """Незавершённая операция — `operation_in_progress`, а не ошибка ввода пользователя."""
    # Arrange: журнал содержит незавершённую (`pending`) операцию.
    clear_log_context()
    buf, _ = _capture_json_logs()
    journal = InMemoryWriteOperationJournal()
    runner = WriteOperationRunner(journal=journal, clock=lambda: datetime(2026, 10, 30, 12, 0, tzinfo=UTC))
    operation_id = 'proposal:prop-1'
    await journal.begin(
        operation_id=operation_id,
        run_id=_RUN,
        tool_name='mcp__user_tools__send_message',
        payload_hash=compute_payload_hash({}),
        request={},
        now=datetime(2026, 10, 30, 12, 0, tzinfo=UTC),
    )

    # Act: повторный вызов write-операции.
    result = await runner.run(
        run_id=_RUN,
        tool_name='mcp__user_tools__send_message',
        payload={},
        operation_id=operation_id,
        action=_ok_action,
    )

    # Assert: отказ называет незавершённую операцию и оставляет след в логе.
    assert result['error_code'] == 'operation_in_progress'
    record = next(
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'write-операция не запущена повторно: операция в процессе'
    )
    assert record['level'] == 'WARNING'
    assert record['operation_id'] == operation_id


def test_unplanned_outcome_is_not_client_error() -> None:
    """Незапланированный исход решения — 500/internal, а не 422/invalid_command."""
    error = code_for(RuntimeError('boom'), message='safe text', proposal_id='prop-1')

    assert isinstance(error, InternalApplicationError)
    assert error.http_status == 500
    assert error.code == 'internal'
    assert not isinstance(error, InvalidCommandError)


async def _propose_batch(stack: _Stack, *, batch_id: str, count: int) -> list[str]:
    """Создать `count` предложений одного interrupt'а в порядке `action_index`."""
    proposal_ids: list[str] = []
    for index in range(count):
        proposal = await stack.service.create_from_action(
            run_id=_RUN,
            conversation_id='conv-1',
            user_id=_USER,
            action={
                'name': 'mcp__user_tools__send_message',
                'id': f'call-{index}',
                'args': {'channel': f'ch-{index}', 'text': f'Сообщение {index}.'},
            },
            batch_id=batch_id,
            action_index=index,
        )
        assert proposal is not None
        proposal_ids.append(proposal.proposal_id)
    return proposal_ids


async def _record_decisions(stack: _Stack, proposal_ids: list[str]) -> None:
    """Записать решение `reject` по каждому предложению."""
    for index, proposal_id in enumerate(proposal_ids):
        await stack.proposals.decide(
            decision=Decision(
                decision_id=f'dec-{index}',
                proposal_id=proposal_id,
                actor_id=_USER,
                decision='reject',
                comment='',
                created_at=stack.clock(),
            ),
            now=stack.clock(),
        )


@pytest.mark.parametrize('count', [2, 5])
async def test_batch_decisions_read_all_decisions_in_one_query(count: int) -> None:
    """Решения batch'а читаются одним запросом: одиночный вызов остаётся только для карточки."""
    # Arrange: `count` предложений одного interrupt'а уже решены.
    counting = CountingProposalRepository()
    stack = await _stack(proposals=counting)
    proposal_ids = await _propose_batch(stack, batch_id='batch-count', count=count)
    await _record_decisions(stack, proposal_ids)
    counting.single_calls.clear()
    counting.batch_calls.clear()

    # Act: повторный клик по последней карточке собирает решения batch'а.
    result = await stack.resolve.execute(actor_user_id=_USER, proposal_id=proposal_ids[-1], decision='reject')

    # Assert: одно пакетное чтение; одиночное — только проверка самой карточки.
    assert result.resume_decisions == ({'type': 'reject', 'message': ''},) * count
    assert counting.batch_calls == [proposal_ids]
    assert counting.single_calls == [proposal_ids[-1]]


async def test_get_decisions_returns_only_recorded_proposals() -> None:
    """Пакетный метод отдаёт решения по ключу `proposal_id`; нерешённые отсутствуют."""
    # Arrange: два предложения, решение записано только по первому.
    stack = await _stack()
    proposal_ids = await _propose_batch(stack, batch_id='batch-missing', count=2)
    await _record_decisions(stack, proposal_ids[:1])

    # Act: пакетное чтение вместе с отсутствующим предложением.
    decisions = await stack.proposals.get_decisions([*proposal_ids, 'missing-proposal'])

    # Assert: ключи — только решённые; решение первой карточки доступно.
    assert set(decisions) == {proposal_ids[0]}
    assert decisions[proposal_ids[0]].decision == 'reject'


async def test_batch_decisions_include_reject_message_only_for_reject() -> None:
    """Reject несёт message из комментария, approve — без message."""
    # Arrange
    stack = await _stack()
    first, second = await _propose_batch(stack, batch_id='batch-message', count=2)
    await stack.resolve.execute(actor_user_id=_USER, proposal_id=first, decision='approve')

    # Act
    result = await stack.resolve.execute(
        actor_user_id=_USER,
        proposal_id=second,
        decision='reject',
        comment='Не подходит',
    )

    # Assert
    assert result.resume_decisions == (
        {'type': 'approve'},
        {'type': 'reject', 'message': 'Не подходит'},
    )


@pytest.mark.parametrize(
    ('decision', 'edited', 'reason'),
    [
        ('approve', 'Мой текст', 'edited_after_text_not_allowed'),
        ('reject', 'Мой текст', 'edited_after_text_not_allowed'),
        ('approve', '   ', 'edited_after_text_empty'),
        ('reject', '   ', 'edited_after_text_not_allowed'),
    ],
)
async def test_edited_text_is_rejected_for_platform_proposals(decision: str, edited: str, reason: str) -> None:
    """Платформенные предложения не редактируются: правка отклоняется до записи решения."""
    # Arrange
    stack = await _stack()
    proposal_id = await _propose(stack)

    # Act
    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute(
            actor_user_id=_USER,
            proposal_id=proposal_id,
            decision=decision,
            edited_after_text=edited,
        )

    # Assert
    assert raised.value.details['reason'] == reason
    assert await stack.proposals.get_decision(proposal_id) is None


async def test_edited_text_non_string_is_rejected_before_transaction() -> None:
    """Нестроковый edited_after_text — ошибка формы без решения и мутации."""
    # Arrange
    stack = await _stack()
    proposal_id = await _propose(stack)

    # Act
    with pytest.raises(InvalidCommandError) as raised:
        await stack.resolve.execute(
            actor_user_id=_USER,
            proposal_id=proposal_id,
            decision='approve',
            edited_after_text=1,  # ty: ignore[invalid-argument-type]
        )

    # Assert
    assert raised.value.details['reason'] == 'invalid_field'
    assert await stack.proposals.get_decision(proposal_id) is None


async def test_repeat_with_different_edited_text_is_rejected_without_new_decision() -> None:
    """Сохранённое решение с правкой не подменяется повтором с другим текстом."""
    # Arrange
    stack = await _stack()
    proposal_id = await _propose(stack)
    stored = Decision(
        decision_id='dec-legacy',
        proposal_id=proposal_id,
        actor_id=_USER,
        decision='approve',
        comment='',
        edited_after_text='Старый текст',
        created_at=stack.clock(),
    )
    await stack.proposals.decide(decision=stored, now=stack.clock())

    # Act
    with pytest.raises(AlreadyResolvedError) as raised:
        await stack.resolve.execute(actor_user_id=_USER, proposal_id=proposal_id, decision='approve')

    # Assert
    assert raised.value.details['reason'] == 'edited_after_text_mismatch'
    decision = await stack.proposals.get_decision(proposal_id)
    assert decision is not None
    assert decision.decision_id == 'dec-legacy'
    assert decision.edited_after_text == 'Старый текст'
