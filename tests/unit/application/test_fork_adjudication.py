"""ForkAdjudicatorService: CAS, ожидание обеих веток, исходы и ownership."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryForkGroupRepository,
    InMemoryRunRepository,
)

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.history import ConversationHistoryService
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.application.speculative_fork.adjudicator_service import ForkAdjudicatorService
from src.application.speculative_fork.dto import ForkBranchRecord, ForkGroupRecord
from src.domain.speculative_fork import (
    AdjudicationOutcome,
    BranchAdjudication,
    BranchStrategy,
    ForkAdvice,
    ForkGroupKind,
    ForkGroupStatus,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest

_USER = 'usr-a'
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_GROUP_ID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'


class _Adjudicator:
    def __init__(
        self,
        *,
        result: BranchAdjudication | None = None,
        error: Exception | None = None,
        delay: bool = False,
    ) -> None:
        self.result = result or BranchAdjudication(
            outcome=AdjudicationOutcome.WINNER,
            winner_index=1,
            confidence=0.9,
            reason='reverse_consistent',
            reverse_consistent=True,
        )
        self.error = error
        self.delay = delay
        self.calls: list[tuple[str, str, str]] = []

    async def adjudicate(self, *, group_id: str, first_answer: str, second_answer: str) -> BranchAdjudication:
        self.calls.append((group_id, first_answer, second_answer))
        if self.delay:
            await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        return self.result


class _Stack:
    def __init__(self) -> None:
        self.conversations = InMemoryConversationRepository()
        self.groups = InMemoryForkGroupRepository()
        self.conversations.attach_fork_groups(self.groups)
        self.runs = InMemoryRunRepository(conversations=self.conversations)
        self.history = ConversationHistoryService(conversations=self.conversations, clock=lambda: _NOW)

    async def setup_group(
        self,
        *,
        statuses: Sequence[RunStatus] = (RunStatus.COMPLETED, RunStatus.COMPLETED),
        user_id: str = _USER,
    ) -> tuple[ForkGroupRecord, tuple[ForkBranchRecord, ForkBranchRecord]]:
        await self.conversations.upsert(
            ConversationRecord(
                conversation_id='conv-source',
                user_id=user_id,
                thread_id='conv-source',
                title='source',
                created_at=_NOW,
                updated_at=_NOW,
            ),
            now=_NOW,
        )
        group = ForkGroupRecord(
            group_id=_GROUP_ID,
            user_id=user_id,
            source_conversation_id='conv-source',
            source_run_id='run-source',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.RUNNING,
            suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
            created_at=_NOW,
            updated_at=_NOW,
        )
        await self.groups.create_group(group)
        branches: list[ForkBranchRecord] = []
        for index, status in enumerate(statuses):
            conversation_id = f'conv-branch-{index}'
            run_id = f'run-branch-{index}'
            await self.conversations.upsert(
                ConversationRecord(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    thread_id=conversation_id,
                    title=f'branch-{index}',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            await self.runs.create(
                RunRecord(
                    run_id=run_id,
                    conversation_id=conversation_id,
                    thread_id=conversation_id,
                    user_id=user_id,
                    agent_id='speculative_fork_assistant',
                    status=RunStatus.ACCEPTED,
                    execution_class='speculative_fork',
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            await self.runs.transition(run_id=run_id, status=RunStatus.RUNNING, now=_NOW)
            if status is not RunStatus.RUNNING:
                await self.runs.transition(run_id=run_id, status=status, now=_NOW)
            if status is RunStatus.COMPLETED:
                await self.conversations.append(
                    MessageRecord(
                        conversation_id=conversation_id,
                        message_id=f'{run_id}:assistant',
                        run_id=run_id,
                        role='assistant',
                        content=f'Секретный ответ ветки {index}',
                        created_at=_NOW,
                    ),
                    now=_NOW,
                )
            branch = ForkBranchRecord(
                branch_id=f'bbbbbbbb-bbbb-4bbb-8bbb-00000000000{index}',
                group_id=_GROUP_ID,
                branch_index=index,
                conversation_id=conversation_id,
                run_id=run_id,
                strategy=BranchStrategy.DIRECT if index == 0 else BranchStrategy.ALTERNATIVE,
                created_at=_NOW,
            )
            await self.groups.add_branch(branch)
            branches.append(branch)
        assert len(branches) == 2
        return group, (branches[0], branches[1])

    def service(self, adjudicator: _Adjudicator | None = None) -> ForkAdjudicatorService:
        return ForkAdjudicatorService(
            groups=self.groups,
            runs=self.runs,
            adjudicator=adjudicator,  # type: ignore[arg-type]
            conversations=self.conversations,
            history=self.history,
            clock=lambda: _NOW,
        )


async def test_waits_until_both_branches_are_terminal() -> None:
    """Пока вторая ветка не терминальна, группа и судья не трогаются."""
    stack = _Stack()
    group, (first, _second) = await stack.setup_group(statuses=(RunStatus.COMPLETED, RunStatus.RUNNING))
    adjudicator = _Adjudicator()
    record = await stack.runs.get(first.run_id)
    assert record is not None

    await stack.service(adjudicator).on_branch_terminal(record)

    stored = await stack.groups.get_by_source_run_id('run-source')
    assert stored is not None
    assert stored.status is ForkGroupStatus.RUNNING
    assert adjudicator.calls == []
    assert group.status is ForkGroupStatus.RUNNING


async def test_two_completed_reverse_winner_and_concurrent_claim_is_single() -> None:
    """Конкурентные финалы: claim один, судья вызывается один раз, победитель сохраняется."""
    stack = _Stack()
    _group, (first, second) = await stack.setup_group()
    adjudicator = _Adjudicator(delay=True)
    service = stack.service(adjudicator)
    first_record = await stack.runs.get(first.run_id)
    second_record = await stack.runs.get(second.run_id)
    assert first_record is not None
    assert second_record is not None

    await asyncio.gather(
        service.on_branch_terminal(first_record),
        service.on_branch_terminal(second_record),
    )

    stored = await stack.groups.get_by_source_run_id('run-source')
    assert stored is not None
    assert stored.status is ForkGroupStatus.DECIDED
    assert stored.winner_branch_id == second.branch_id
    assert stored.finished_at == _NOW
    assert stored.adjudication is not None
    assert stored.adjudication['outcome'] == 'winner'
    assert stored.adjudication['winner_index'] == 1
    assert len(adjudicator.calls) == 1
    assert adjudicator.calls[0] == (_GROUP_ID, 'Секретный ответ ветки 0', 'Секретный ответ ветки 1')


async def test_tie_sets_tied_without_winner() -> None:
    """Ничья сохраняется статусом `tied` и `winner_branch_id=NULL`."""
    stack = _Stack()
    _group, (first, _second) = await stack.setup_group()
    adjudicator = _Adjudicator(
        result=BranchAdjudication(
            outcome=AdjudicationOutcome.TIE,
            reason='low_confidence',
            confidence=0.5,
        )
    )
    record = await stack.runs.get(first.run_id)
    assert record is not None

    await stack.service(adjudicator).on_branch_terminal(record)

    stored = await stack.groups.get_by_source_run_id('run-source')
    assert stored is not None
    assert stored.status is ForkGroupStatus.TIED
    assert stored.winner_branch_id is None
    assert stored.adjudication is not None
    assert stored.adjudication['outcome'] == 'tie'
    assert stored.adjudication['reason'] == 'low_confidence'


async def test_single_completed_branch_wins_without_classifier() -> None:
    """Один completed и один failed — победитель без вызова судьи."""
    stack = _Stack()
    _group, (first, _second) = await stack.setup_group(statuses=(RunStatus.COMPLETED, RunStatus.FAILED))
    adjudicator = _Adjudicator(error=AssertionError('must not be called'))
    record = await stack.runs.get(first.run_id)
    assert record is not None

    await stack.service(adjudicator).on_branch_terminal(record)

    stored = await stack.groups.get_by_source_run_id('run-source')
    assert stored is not None
    assert stored.status is ForkGroupStatus.DECIDED
    assert stored.winner_branch_id == first.branch_id
    assert stored.adjudication is not None
    assert stored.adjudication['outcome'] == 'winner'
    assert stored.adjudication['winner_index'] == 0
    assert stored.adjudication['reason'] == 'single_completed'
    assert adjudicator.calls == []


async def test_no_completed_branches_fail_group() -> None:
    """Ни одного completed — группа failed(branches_failed)."""
    stack = _Stack()
    _group, (first, _second) = await stack.setup_group(statuses=(RunStatus.FAILED, RunStatus.CANCELLED))
    record = await stack.runs.get(first.run_id)
    assert record is not None

    await stack.service(_Adjudicator()).on_branch_terminal(record)

    stored = await stack.groups.get_by_source_run_id('run-source')
    assert stored is not None
    assert stored.status is ForkGroupStatus.FAILED
    assert stored.error_code == 'branches_failed'
    assert stored.winner_branch_id is None
    assert stored.adjudication is not None
    assert stored.adjudication['outcome'] == 'error'


async def test_adjudicator_error_or_exception_fails_without_winner() -> None:
    """Техническая ошибка/исключение судьи — failed, победитель не выбирается."""
    error_result = BranchAdjudication(
        outcome=AdjudicationOutcome.ERROR,
        reason='decision_model_unavailable',
        error_type='GuardInactive',
    )
    stack = _Stack()
    _group, (first, _second) = await stack.setup_group()
    record = await stack.runs.get(first.run_id)
    assert record is not None

    await stack.service(_Adjudicator(result=error_result)).on_branch_terminal(record)
    unavailable = await stack.groups.get_by_source_run_id('run-source')
    assert unavailable is not None
    assert unavailable.status is ForkGroupStatus.FAILED
    assert unavailable.error_code == 'adjudicator_unavailable'
    assert unavailable.winner_branch_id is None
    assert unavailable.adjudication is not None
    assert unavailable.adjudication['outcome'] == 'error'

    stack2 = _Stack()
    _group2, (first2, _second2) = await stack2.setup_group()
    record2 = await stack2.runs.get(first2.run_id)
    assert record2 is not None
    await stack2.service(_Adjudicator(error=RuntimeError('boom'))).on_branch_terminal(record2)
    failed = await stack2.groups.get_by_source_run_id('run-source')
    assert failed is not None
    assert failed.status is ForkGroupStatus.FAILED
    assert failed.error_code == 'adjudicator_error'


async def test_incomplete_branches_fail_group() -> None:
    """Группа с одной строкой ветки не зависает в running."""
    stack = _Stack()
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-source',
            user_id=_USER,
            thread_id='conv-source',
            title='source',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await stack.groups.create_group(
        ForkGroupRecord(
            group_id=_GROUP_ID,
            user_id=_USER,
            source_conversation_id='conv-source',
            source_run_id='run-source',
            kind=ForkGroupKind.SPECULATIVE,
            status=ForkGroupStatus.RUNNING,
            suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    await stack.conversations.upsert(
        ConversationRecord(
            conversation_id='conv-only',
            user_id=_USER,
            thread_id='conv-only',
            title='only',
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    await stack.runs.create(
        RunRecord(
            run_id='run-only',
            conversation_id='conv-only',
            thread_id='conv-only',
            user_id=_USER,
            agent_id='speculative_fork_assistant',
            status=RunStatus.ACCEPTED,
            execution_class='speculative_fork',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    await stack.runs.transition(run_id='run-only', status=RunStatus.COMPLETED, now=_NOW)
    await stack.groups.add_branch(
        ForkBranchRecord(
            branch_id='bbbbbbbb-bbbb-4bbb-8bbb-000000000000',
            group_id=_GROUP_ID,
            branch_index=0,
            conversation_id='conv-only',
            run_id='run-only',
            strategy=BranchStrategy.DIRECT,
            created_at=_NOW,
        )
    )
    record = await stack.runs.get('run-only')
    assert record is not None

    await stack.service(_Adjudicator()).on_branch_terminal(record)

    stored = await stack.groups.get_by_source_run_id('run-source')
    assert stored is not None
    assert stored.status is ForkGroupStatus.FAILED
    assert stored.error_code == 'branches_incomplete'


async def test_owner_mismatch_and_non_running_group_are_ignored() -> None:
    """Чужой запуск и не-running группа не меняют состояние."""
    stack = _Stack()
    _group, (first, _second) = await stack.setup_group()
    record = await stack.runs.get(first.run_id)
    assert record is not None
    foreign = RunRecord(
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        thread_id=record.thread_id,
        user_id='usr-other',
        agent_id=record.agent_id,
        status=record.status,
        execution_class=record.execution_class,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )

    await stack.service(_Adjudicator()).on_branch_terminal(foreign)
    still_running = await stack.groups.get_by_source_run_id('run-source')
    assert still_running is not None
    assert still_running.status is ForkGroupStatus.RUNNING

    await stack.groups.claim_adjudication(_GROUP_ID, now=_NOW)
    await stack.service(_Adjudicator()).on_branch_terminal(record)
    still_adjudicating = await stack.groups.get_by_source_run_id('run-source')
    assert still_adjudicating is not None
    assert still_adjudicating.status is ForkGroupStatus.ADJUDICATING


async def test_logs_are_structural_without_answers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Событие арбитража содержит только структурные поля, без текстов ответов."""
    caplog.set_level(logging.INFO)
    stack = _Stack()
    _group, (first, _second) = await stack.setup_group()
    record = await stack.runs.get(first.run_id)
    assert record is not None

    await stack.service(_Adjudicator()).on_branch_terminal(record)

    records = [item for item in caplog.records if getattr(item, 'code', '') == 'fork_group_adjudicated']
    assert len(records) == 1
    record_log = records[0].__dict__
    assert record_log['group_id'] == _GROUP_ID
    assert record_log['outcome'] == 'winner'
    assert record_log['status'] == 'decided'
    assert 'Секретный' not in str(record_log)
