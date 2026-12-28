"""Двойники прикладных операций write-API для unit-тестов.

Тесты идут по HTTP поверх `build_api_app`: проверяется контракт эндпоинта, а не
только сценарий. Двойники записывают команды, чтобы тест мог утверждать, что
владелец взят из principal, ключ — из заголовка, а секреты в сценарий не попали.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.application.approvals.dto import ApprovalResult, Decision, Proposal, ProposalStatus
from src.application.conversations.dto import ConversationPage, ConversationRecord, MessageRecord
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord, RunSnapshot
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

OWNER = 'u-owner'
STRANGER = 'u-stranger'
CONVERSATION = 'c-1'
RUN = 'r-1'
PROPOSAL_ID = 'p-1'
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


def session(user_id: str = OWNER) -> AuthenticatedSessionDTO:
    """Проверенный principal владельца."""
    return AuthenticatedSessionDTO(
        user_id=user_id,
        username='owner',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
    )


def run_record(
    *,
    status: RunStatus = RunStatus.ACCEPTED,
    run_id: str = RUN,
    user_id: str = OWNER,
    required_credentials: tuple[str, ...] = (),
    cancel_requested_at: datetime | None = None,
) -> RunRecord:
    """Запись запуска для ответов двойников."""
    return RunRecord(
        run_id=run_id,
        conversation_id=CONVERSATION,
        thread_id=CONVERSATION,
        user_id=user_id,
        agent_id='assistant',
        status=status,
        provider='mistral',
        model='mistral-small',
        required_credentials=required_credentials,
        cancel_requested_at=cancel_requested_at,
        created_at=NOW,
        updated_at=NOW,
    )


def conversation_page(*, run_id: str = RUN) -> ConversationPage:
    """Страница истории с пользовательским сообщением принятого хода."""
    conversation = ConversationRecord(
        conversation_id=CONVERSATION,
        user_id=OWNER,
        thread_id=CONVERSATION,
        agent_id='assistant',
        created_at=NOW,
        updated_at=NOW,
    )
    return ConversationPage(
        conversation=conversation,
        messages=(
            MessageRecord(
                conversation_id=CONVERSATION,
                message_id='m-1',
                run_id=run_id,
                role='user',
                content='Подготовь план',
                seq=1,
                created_at=NOW,
            ),
        ),
    )


def approval_result(
    *,
    decision: str = 'approve',
    resume_decisions: tuple[dict[str, str], ...] = (),
    applied: bool = True,
    proposal_status: ProposalStatus = ProposalStatus.APPROVED,
    edited_after_text: str = '',
) -> ApprovalResult:
    """Сохранённое решение по предложению."""
    proposal = Proposal(
        proposal_id=PROPOSAL_ID,
        run_id=RUN,
        conversation_id=CONVERSATION,
        user_id=OWNER,
        profile_id=OWNER,
        section='mcp_tool',
        before_text='',
        after_text='{"query": "x"}',
        rationale='уточнение',
        base_version=1,
        proposal_hash='hash-1',
        status=proposal_status,
        created_at=NOW,
        updated_at=NOW,
        decided_at=NOW,
    )
    return ApprovalResult(
        proposal=proposal,
        decision=Decision(
            decision_id='dec-1',
            proposal_id=PROPOSAL_ID,
            actor_id=OWNER,
            decision=decision,  # ty: ignore[invalid-argument-type]  # тест выбирает одно из двух допустимых значений
            edited_after_text=edited_after_text,
            created_at=NOW,
        ),
        applied=applied,
        status_message='chat.approval.receipt_tool_applied',
        resume_decisions=resume_decisions,
    )


class FakeContainer:
    """Контейнер-заглушка: только прикладная поверхность, нужная write-роутам."""

    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


class SessionService:
    """Cookie-сессия владельца без Reflex-состояния."""

    def __init__(self, *, user_id: str = OWNER, error: Exception | None = None) -> None:
        self._user_id = user_id
        self._error = error
        self.calls = 0

    async def resolve(self, _token: str) -> AuthenticatedSessionDTO:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return session(self._user_id)


class CommandUseCase:
    """Сценарий с одним аргументом-командой: записывает вызовы и отдаёт ответ."""

    def __init__(self, *, result: Any = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[Any] = []

    async def execute(self, command: Any) -> Any:
        self.calls.append(command)
        if self._error is not None:
            raise self._error
        return self._result


class KeywordUseCase:
    """Сценарий/запрос с именованными аргументами."""

    def __init__(self, *, result: Any = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._result


class ResumeUseCase:
    """`ResumeRunUseCase` — async-генератор: ошибка поднимается при прокрутке."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.calls: list[Any] = []

    async def execute(self, command: Any) -> AsyncIterator[object]:
        self.calls.append(command)
        if self._error is not None:
            raise self._error
        return
        yield  # pragma: no cover - собственных событий у сценария нет


class SnapshotQuery:
    """`GetRunSnapshotQuery`: статус запуска для write-ответа."""

    def __init__(self, *, status: RunStatus = RunStatus.ACCEPTED, error: Exception | None = None) -> None:
        self._status = status
        self._error = error
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> RunSnapshot:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return RunSnapshot(run=run_record(status=self._status), events=(), next_seq=-1)
