"""Инструмент обращения: HITL-решение и идемпотентность журнала."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from src.application.approvals.dto import OperationStatus, Proposal, ProposalStatus
from src.application.support.ports import IssuePublishError, IssueRef
from src.bootstrap.tools.support_tools import SupportToolset

if TYPE_CHECKING:
    from src.application.support.diagnostics import RunDiagnostics

_CONFIG: Any = {'configurable': {'user_id': 'usr_a', 'run_id': 'run-support'}}


class _Diagnostics:
    async def for_user(self, **_: Any) -> RunDiagnostics | None:
        return None


def _proposal() -> Proposal:
    return Proposal(
        proposal_id='prop-1',
        run_id='run-support',
        conversation_id='conv',
        user_id='usr_a',
        profile_id='usr_a',
        section='support_issue',
        before_text='',
        after_text='body',
        rationale='title',
        base_version=0,
        proposal_hash='hash',
        status=ProposalStatus.APPROVED,
        evidence={
            'kind': 'support_issue',
            'title': '[failed] agent: internal',
            'body': 'body',
            'labels': ['support'],
            'dedup_key': 'abc',
        },
    )


class _Proposals:
    async def find_by_run(self, *, run_id: str, proposal_hash: str) -> Proposal:
        return _proposal()


@dataclass
class _Record:
    status: OperationStatus
    result: dict[str, Any] | None = None
    error_code: str | None = None


class _Journal:
    def __init__(self) -> None:
        self.records: dict[str, _Record] = {}
        self._lock = asyncio.Lock()

    async def get(self, operation_id: str) -> _Record | None:
        return self.records.get(operation_id)

    async def begin(self, *, operation_id: str, **_: Any) -> tuple[_Record, bool]:
        async with self._lock:
            existing = self.records.get(operation_id)
            if existing is not None:
                return existing, False
            record = _Record(status=OperationStatus.PENDING)
            self.records[operation_id] = record
            return record, True

    async def commit(self, *, operation_id: str, result: dict[str, Any], **_: Any) -> _Record:
        record = _Record(status=OperationStatus.COMMITTED, result=dict(result))
        self.records[operation_id] = record
        return record

    async def fail(self, *, operation_id: str, error_code: str, **_: Any) -> _Record:
        record = _Record(status=OperationStatus.FAILED, error_code=error_code)
        self.records[operation_id] = record
        return record

    async def mark_unknown(self, *, operation_id: str, **_: Any) -> _Record:
        record = _Record(status=OperationStatus.UNKNOWN)
        self.records[operation_id] = record
        return record


class _Publisher:
    def __init__(self, *, fail: IssuePublishError | None = None) -> None:
        self.calls = 0
        self.fail = fail

    async def create_issue(self, *, title: str, body: str, labels: tuple[str, ...]) -> IssueRef:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return IssueRef(number=7, url='https://github.test/owner/repo/issues/7')

    async def find_issue(self, *, marker: str) -> IssueRef | None:
        return None


def _toolset(journal: _Journal, publisher: _Publisher) -> SupportToolset:
    return SupportToolset(
        diagnostics=cast('Any', _Diagnostics()),
        proposals=cast('Any', _Proposals()),
        journal=cast('Any', journal),
        publisher=cast('Any', publisher),
        labels=('support',),
    )


async def test_create_issue_once_and_reuse_committed_result() -> None:
    """Повторный resume возвращает сохранённый issue, не создавая второй."""
    journal = _Journal()
    publisher = _Publisher()
    toolset = _toolset(journal, publisher)

    first = await toolset.propose_support_issue(_CONFIG)
    second = await toolset.propose_support_issue(_CONFIG)

    assert first['status'] == 'ok'
    assert first['data']['issue_number'] == 7
    assert second['data']['issue_number'] == 7
    assert publisher.calls == 1
    assert journal.records['proposal:prop-1'].status is OperationStatus.COMMITTED


async def test_unknown_outcome_marks_journal_and_does_not_create_again() -> None:
    """Таймаут GitHub не повторяется слепо: журнал становится unknown."""
    journal = _Journal()
    publisher = _Publisher(
        fail=IssuePublishError(code='unknown_outcome', message='unknown'),
    )
    toolset = _toolset(journal, publisher)

    first = await toolset.propose_support_issue(_CONFIG)
    second = await toolset.propose_support_issue(_CONFIG)

    assert first['error_code'] == 'unknown_outcome'
    assert second['error_code'] == 'unknown_outcome'
    assert publisher.calls == 1
    assert journal.records['proposal:prop-1'].status is OperationStatus.UNKNOWN


class _RacingJournal(_Journal):
    """Имитирует окно между `get` и `begin`: обе задачи не видят запись."""

    async def get(self, operation_id: str) -> _Record | None:
        return None


class _BlockingPublisher(_Publisher):
    """Первый create висит, пока второй вызов не проверит pending."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def create_issue(self, *, title: str, body: str, labels: tuple[str, ...]) -> IssueRef:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return IssueRef(number=9, url='https://github.test/owner/repo/issues/9')


async def test_concurrent_resume_creates_one_issue() -> None:
    """Конкурентный resume видит `pending` после `begin`, а не создаёт второй issue."""
    journal = _RacingJournal()
    publisher = _BlockingPublisher()
    toolset = _toolset(journal, publisher)

    first = asyncio.create_task(toolset.propose_support_issue(_CONFIG))
    await asyncio.wait_for(publisher.started.wait(), timeout=1.0)
    second = await asyncio.wait_for(toolset.propose_support_issue(_CONFIG), timeout=1.0)
    publisher.release.set()
    first_result = await asyncio.wait_for(first, timeout=1.0)

    assert first_result['status'] == 'ok'
    assert first_result['data']['issue_number'] == 9
    assert second['error_code'] == 'operation_in_progress'
    assert publisher.calls == 1
