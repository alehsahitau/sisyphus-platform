"""SpeculativeFork: советник, запуск веток, скрытость, предложения и adopt."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import NAMESPACE_URL, uuid5

import pytest
from tests.support.storage import (
    InMemoryConversationReadModel,
    InMemoryConversationRepository,
    InMemoryForkGroupRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.fork import fork_source_excerpt
from src.application.conversations.history import ConversationHistoryService
from src.application.conversations.queries import GetConversationPageQuery
from src.application.conversations.search import SessionSearchService
from src.application.errors import InvalidCommandError, NotFoundError
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.speculative_fork import (
    AdoptSpeculativeBranchUseCase,
    ForkAdvisorService,
    GetForkGroupQuery,
    ListForkGroupsQuery,
    ResolveForkProposalUseCase,
    StartSpeculativeForkUseCase,
)
from src.application.speculative_fork.dto import (
    AdoptSpeculativeBranchCommand,
    ForkGroupRecord,
    ResolveForkProposalCommand,
)
from src.domain.secrets_vault import SecretScope
from src.domain.speculative_fork import (
    SPECULATIVE_FORK_AGENT_ID,
    ForkAdvice,
    ForkAdviceDecision,
    ForkGroupKind,
    ForkGroupStatus,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.secrets.dto import RunSecretRef

_USER = 'usr-a'
_OTHER = 'usr-b'
_SOURCE_CONV = 'conv-source'
_SOURCE_RUN = 'run-source'
_AGENT = 'assistant'
_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_FINAL = (
    'Финальный ответ ассистента содержит достаточно подробностей, '
    'чтобы советник мог оценить развилку и предложить ветвление диалога.'
)
_ALT_INSTRUCTION = 'alternative interpretation'


class _Advisor:
    def __init__(
        self,
        *,
        decision: ForkAdviceDecision | None = None,
        error: Exception | None = None,
    ) -> None:
        self.decision = decision or ForkAdviceDecision(
            advice=ForkAdvice.PROPOSE_FORK,
            confidence=0.91,
            fallback=False,
            reason='decision',
            backend='typesafe',
        )
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    async def advise(self, *, run_id: str, user_request: str, final_answer: str) -> ForkAdviceDecision:
        self.calls.append((run_id, user_request, final_answer))
        if self.error is not None:
            raise self.error
        return self.decision


class _Credentials:
    def __init__(self, *, result: tuple[str, ...] = ('llm:openai',), error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def resolve(self, *, user_id: str, provider: str) -> tuple[str, ...]:
        self.calls.append((user_id, provider))
        if self.error is not None:
            raise self.error
        return self.result


class _Secrets:
    def __init__(self, *, refs: tuple[RunSecretRef, ...] = (), error: Exception | None = None) -> None:
        self.refs = refs
        self.error = error
        self.calls: list[tuple[str, tuple[SecretScope, ...] | None]] = []

    async def refs_for_user(
        self,
        user_id: str,
        *,
        scopes: Sequence[SecretScope] | None = None,
    ) -> tuple[RunSecretRef, ...]:
        self.calls.append((user_id, tuple(scopes) if scopes is not None else None))
        if self.error is not None:
            raise self.error
        return self.refs


class _FailSecondForkConversationRepository(InMemoryConversationRepository):
    """Падает на второй `create_fork`, проверяя атомарность ветки."""

    def __init__(self) -> None:
        super().__init__()
        self.fork_calls = 0

    async def create_fork(self, fork: Any, *, now: datetime) -> Any:
        self.fork_calls += 1
        if self.fork_calls == 2:
            raise RuntimeError('fork write failed')
        return await super().create_fork(fork, now=now)


@dataclass
class _Stack:
    conversations: InMemoryConversationRepository
    fork_groups: InMemoryForkGroupRepository
    runs: InMemoryRunRepository
    events: InMemoryRunEventStore
    history: ConversationHistoryService
    coordinator: RunCoordinator
    start: StartSpeculativeForkUseCase
    advisor_service: ForkAdvisorService | None = None
    credentials: _Credentials = field(default_factory=_Credentials)
    secrets: _Secrets = field(default_factory=_Secrets)


def _build_stack(
    *,
    advisor: _Advisor | None = None,
    fork_advisor_enabled: bool = True,
    speculative_enabled: bool = True,
    credentials: _Credentials | None = None,
    secrets: _Secrets | None = None,
    conversations: InMemoryConversationRepository | None = None,
) -> _Stack:
    conversations = conversations or InMemoryConversationRepository()
    fork_groups = InMemoryForkGroupRepository()
    conversations.attach_fork_groups(fork_groups)
    runs = InMemoryRunRepository(conversations=conversations)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=lambda: _NOW,
        finalizer=None,
    )
    uow = InMemoryTurnAcceptUnitOfWork(conversations=conversations, runs=runs, fork_groups=fork_groups)
    creds = credentials or _Credentials()
    secrets_port = secrets or _Secrets()
    start = StartSpeculativeForkUseCase(
        runs=coordinator,
        unit_of_work=uow,
        history=history,
        conversations=conversations,
        groups=fork_groups,
        credentials=creds,
        secrets=secrets_port,
        agent_id=SPECULATIVE_FORK_AGENT_ID,
        clock=lambda: _NOW,
    )
    advisor_service: ForkAdvisorService | None = None
    if advisor is not None:
        advisor_service = ForkAdvisorService(
            advisor=advisor,
            groups=fork_groups,
            runs=runs,
            history=history,
            conversations=conversations,
            start_speculative=start,
            speculative_fork_enabled=speculative_enabled,
            fork_advisor_enabled=fork_advisor_enabled,
            clock=lambda: _NOW,
            id_factory=lambda: f'00000000-0000-4000-8000-{len(fork_groups._groups) + 1:012d}',
        )
    return _Stack(
        conversations=conversations,
        fork_groups=fork_groups,
        runs=runs,
        events=events,
        history=history,
        coordinator=coordinator,
        start=start,
        advisor_service=advisor_service,
        credentials=creds,
        secrets=secrets_port,
    )


async def _append(
    conversations: InMemoryConversationRepository,
    *,
    conversation_id: str,
    message_id: str,
    run_id: str,
    role: str,
    content: str,
) -> None:
    await conversations.append(
        MessageRecord(
            conversation_id=conversation_id,
            message_id=message_id,
            run_id=run_id,
            role=role,  # ty: ignore[invalid-argument-type]
            content=content,
            created_at=_NOW,
        ),
        now=_NOW,
    )


async def _seed_source(
    conversations: InMemoryConversationRepository,
    *,
    user_id: str = _USER,
    conversation_id: str = _SOURCE_CONV,
    title: str = 'Исходный разговор',
    with_messages: bool = True,
) -> None:
    await conversations.upsert(
        ConversationRecord(
            conversation_id=conversation_id,
            user_id=user_id,
            thread_id=conversation_id,
            agent_id=_AGENT,
            title=title,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    if not with_messages:
        return
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id='m1',
        run_id='run-old',
        role='user',
        content='Первый вопрос',
    )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id='m2',
        run_id='run-old',
        role='assistant',
        content='Первый ответ',
    )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id='m3',
        run_id=_SOURCE_RUN,
        role='user',
        content='Второй вопрос',
    )
    await _append(
        conversations,
        conversation_id=conversation_id,
        message_id='m4',
        run_id=_SOURCE_RUN,
        role='assistant',
        content=_FINAL,
    )


def _record(
    *,
    status: RunStatus = RunStatus.COMPLETED,
    execution_class: str = 'interactive',
    user_id: str = _USER,
    conversation_id: str = _SOURCE_CONV,
    run_id: str = _SOURCE_RUN,
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        conversation_id=conversation_id,
        thread_id=conversation_id,
        user_id=user_id,
        agent_id=_AGENT,
        status=status,
        execution_class=execution_class,
        provider='openai',
        model='gpt-4.1',
        reasoning='high',
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_disabled_advisor_makes_no_writes_and_no_calls() -> None:
    """Выключенный слой/подфлаг — ноль вызовов классификатора и ноль групп."""
    stack = _build_stack(advisor=None)
    await _seed_source(stack.conversations)
    result = await stack.start.start(_record(), group_id='missing')
    assert result is None

    advisor = _Advisor()
    disabled = _build_stack(advisor=advisor, fork_advisor_enabled=False)
    await _seed_source(disabled.conversations)
    assert disabled.advisor_service is not None
    created = await disabled.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    assert created is None
    assert advisor.calls == []
    assert disabled.fork_groups._groups == {}
    assert disabled.fork_groups._branches == {}


@pytest.mark.parametrize(
    ('status', 'execution_class', 'final_text'),
    [
        (RunStatus.DEGRADED, 'interactive', _FINAL),
        (RunStatus.FAILED, 'interactive', _FINAL),
        (RunStatus.COMPLETED, 'research', _FINAL),
        (RunStatus.COMPLETED, 'scheduled', _FINAL),
        (RunStatus.COMPLETED, 'goal', _FINAL),
        (RunStatus.COMPLETED, 'speculative_fork', _FINAL),
        (RunStatus.COMPLETED, 'interactive', 'коротко'),
    ],
)
async def test_advisor_eligibility_skips_ineligible_runs(
    status: RunStatus,
    execution_class: str,
    final_text: str,
) -> None:
    """Советник не вызывается для не-inactive, не-completed и коротких ответов."""
    advisor = _Advisor()
    stack = _build_stack(advisor=advisor)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None

    result = await stack.advisor_service.consider_completed_run(
        _record(status=status, execution_class=execution_class),
        final_text=final_text,
    )

    assert result is None
    assert advisor.calls == []
    assert stack.fork_groups._groups == {}


async def test_advisor_skips_missing_or_deleted_conversation_and_missing_request() -> None:
    """Удалённый разговор и отсутствующий запрос не создают записей."""
    advisor = _Advisor()
    stack = _build_stack(advisor=advisor)
    assert stack.advisor_service is not None
    missing = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    await _seed_source(stack.conversations, with_messages=False)
    no_request = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    await _seed_source(stack.conversations, conversation_id='conv-deleted')
    await stack.conversations.delete(conversation_id='conv-deleted', user_id=_USER, now=_NOW)
    deleted = await stack.advisor_service.consider_completed_run(
        _record(conversation_id='conv-deleted'),
        final_text=_FINAL,
    )

    assert missing is None
    assert no_request is None
    assert deleted is None
    assert advisor.calls == []
    assert stack.fork_groups._groups == {}


async def test_advisor_creates_idempotent_proposal_without_branches() -> None:
    """PROPOSE_FORK создаёт durable-предложение без run/веток и без дублей."""
    advisor = _Advisor()
    stack = _build_stack(advisor=advisor)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None

    first = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)
    second = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    assert first is not None
    assert second is not None
    assert first.group_id == second.group_id
    assert first.kind is ForkGroupKind.PROPOSAL
    assert first.status is ForkGroupStatus.PROPOSED
    assert first.suggestion is ForkAdvice.PROPOSE_FORK
    assert first.confidence == pytest.approx(0.91)
    assert first.source_run_id == _SOURCE_RUN
    assert first.source_title == 'Исходный разговор'
    assert first.source_excerpt == fork_source_excerpt(_FINAL)
    assert await stack.fork_groups.list_branches(first.group_id) == ()
    assert await stack.runs.list_for_user(user_id=_USER, limit=50) == ()
    assert len(advisor.calls) == 1
    assert advisor.calls[0] == (_SOURCE_RUN, 'Второй вопрос', _FINAL)


async def test_advisor_starts_two_hidden_branches_with_expected_contract() -> None:  # noqa: PLR0915 - линейный контракт
    """SPECULATIVE_AUTO_FORK создаёт две скрытые read-only ветки с контекстом до запроса."""
    # Arrange
    advisor = _Advisor(
        decision=ForkAdviceDecision(
            advice=ForkAdvice.SPECULATIVE_AUTO_FORK,
            confidence=0.88,
            fallback=False,
            reason='decision',
            backend='typesafe',
        )
    )
    credentials = _Credentials()
    secrets = _Secrets()
    stack = _build_stack(advisor=advisor, credentials=credentials, secrets=secrets)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None

    # Act
    group = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    # Assert
    assert group is not None
    assert group.kind is ForkGroupKind.SPECULATIVE
    assert group.status is ForkGroupStatus.RUNNING
    assert group.suggestion is ForkAdvice.SPECULATIVE_AUTO_FORK
    branches = await stack.fork_groups.list_branches(group.group_id)
    assert len(branches) == 2
    assert [branch.branch_index for branch in branches] == [0, 1]
    assert [branch.strategy.value for branch in branches] == ['direct', 'alternative']
    assert credentials.calls == [(_USER, 'openai')]
    assert secrets.calls == [(_USER, (SecretScope.LLM_PROVIDER, SecretScope.USER_MCP))]
    for index, branch in enumerate(branches):
        assert branch.conversation_id.startswith('conv_')
        run = await stack.runs.get(branch.run_id)
        assert run is not None
        assert run.status is RunStatus.ACCEPTED
        assert run.execution_class == 'speculative_fork'
        assert run.agent_id == SPECULATIVE_FORK_AGENT_ID
        assert run.provider == 'openai'
        assert run.model == 'gpt-4.1'
        assert run.reasoning == 'high'
        assert run.requested_model == 'gpt-4.1'
        assert run.requested_reasoning == 'high'
        assert run.gearshift_gear == ''
        assert run.required_credentials == ('llm:openai',)
        prompt = await stack.runs.get_input(branch.run_id)
        assert prompt is not None
        if index == 0:
            assert prompt == 'Второй вопрос'
        else:
            assert prompt.startswith('Второй вопрос')
            assert _ALT_INSTRUCTION in prompt
        fork = await stack.conversations.get_fork(branch.conversation_id)
        assert fork is not None
        assert fork.source_conversation_id == _SOURCE_CONV
        assert fork.source_run_id == _SOURCE_RUN
        assert fork.context_messages == (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))
        assert _FINAL not in {content for _, content in fork.context_messages}
        assert fork.idempotency_key == f'fork-group:{group.group_id}:{index}'
        assert fork.run_id == branch.run_id
        assert fork.source_excerpt == fork_source_excerpt(_FINAL)
        page = await GetConversationPageQuery(conversations=stack.conversations).execute(
            user_id=_USER,
            conversation_id=branch.conversation_id,
        )
        assert page.messages[0].content == prompt
    visible = await stack.conversations.list_for_user(user_id=_USER, limit=50)
    assert [item.conversation_id for item in visible] == [_SOURCE_CONV]
    assert await stack.runs.list_for_user(user_id=_USER, limit=50) == ()
    read_model = InMemoryConversationReadModel(
        conversations=stack.conversations,
        runs=stack.runs,
        proposals=InMemoryProposalRepository(),
        events=stack.events,
        run_messages=InMemoryRunMessageQueue(conversations=stack.conversations, runs=stack.runs),
    )
    hits = await SessionSearchService(read_model=read_model).search(user_id=_USER, query='Второй вопрос')
    assert hits == ()


async def test_speculative_downgrades_when_auto_flag_disabled() -> None:
    """Даже при совете auto сервис с выключенным флагом создаёт только предложение."""
    advisor = _Advisor(
        decision=ForkAdviceDecision(
            advice=ForkAdvice.SPECULATIVE_AUTO_FORK,
            confidence=0.95,
            fallback=False,
            reason='decision',
        )
    )
    stack = _build_stack(advisor=advisor, speculative_enabled=False)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None

    group = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    assert group is not None
    assert group.kind is ForkGroupKind.PROPOSAL
    assert group.status is ForkGroupStatus.PROPOSED
    assert await stack.fork_groups.list_branches(group.group_id) == ()
    assert await stack.runs.list_for_user(user_id=_USER, limit=50) == ()


async def test_start_missing_user_prompt_fails_group_without_branches() -> None:
    """Без пользовательского хода ветки не запускаются, группа становится failed."""
    stack = _build_stack()
    await _seed_source(stack.conversations, with_messages=False)
    group = ForkGroupRecord(
        group_id='11111111-1111-4111-8111-111111111111',
        user_id=_USER,
        source_conversation_id=_SOURCE_CONV,
        source_run_id=_SOURCE_RUN,
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.RUNNING,
        suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
        created_at=_NOW,
        updated_at=_NOW,
    )
    await stack.fork_groups.create_group(group)

    started = await stack.start.start(_record(), group_id=group.group_id)

    assert started is not None
    assert started.status is ForkGroupStatus.FAILED
    assert started.error_code == 'user_prompt_missing'
    assert await stack.fork_groups.list_branches(group.group_id) == ()
    assert await stack.runs.list_for_user(user_id=_USER, limit=50) == ()


async def test_start_second_branch_failure_rolls_back_and_marks_group_failed() -> None:
    """Сбой второй ветки откатывает её строки и помечает группу failed без видимых сирот."""
    conversations = _FailSecondForkConversationRepository()
    stack = _build_stack(conversations=conversations)
    await _seed_source(stack.conversations)
    group = ForkGroupRecord(
        group_id='22222222-2222-4222-8222-222222222222',
        user_id=_USER,
        source_conversation_id=_SOURCE_CONV,
        source_run_id=_SOURCE_RUN,
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.RUNNING,
        suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
        created_at=_NOW,
        updated_at=_NOW,
    )
    await stack.fork_groups.create_group(group)

    started = await stack.start.start(_record(), group_id=group.group_id)

    assert started is not None
    assert started.status is ForkGroupStatus.FAILED
    assert started.error_code == 'branch_start_failed'
    branches = await stack.fork_groups.list_branches(group.group_id)
    assert len(branches) == 1
    second_token = f'sisyphus:fork-group:{group.group_id}:1'
    second_conv = f'conv_{uuid5(NAMESPACE_URL, f"{second_token}:conversation").hex}'
    assert await stack.conversations.get(second_conv) is None
    assert await stack.conversations.get_fork(second_conv) is None
    visible = await stack.conversations.list_for_user(user_id=_USER, limit=50)
    assert [item.conversation_id for item in visible] == [_SOURCE_CONV]
    assert await stack.runs.list_for_user(user_id=_USER, limit=50) == ()
    all_conversations = await stack.conversations.list_all_for_user(user_id=_USER)
    assert {item.conversation_id for item in all_conversations} == {_SOURCE_CONV, branches[0].conversation_id}


async def test_start_is_idempotent_and_secret_failures_do_not_block(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Повтор start не дублирует ветки; сбои credentials/секретов лишь предупреждают."""
    caplog.set_level(logging.WARNING)
    credentials = _Credentials(error=RuntimeError('creds down'))
    secrets = _Secrets(error=RuntimeError('vault down'))
    stack = _build_stack(credentials=credentials, secrets=secrets)
    await _seed_source(stack.conversations)
    group = ForkGroupRecord(
        group_id='33333333-3333-4333-8333-333333333333',
        user_id=_USER,
        source_conversation_id=_SOURCE_CONV,
        source_run_id=_SOURCE_RUN,
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.RUNNING,
        suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
        created_at=_NOW,
        updated_at=_NOW,
    )
    await stack.fork_groups.create_group(group)

    first = await stack.start.start(_record(), group_id=group.group_id)
    second = await stack.start.start(_record(), group_id=group.group_id)

    assert first is not None
    assert second is not None
    assert first.status is ForkGroupStatus.RUNNING
    assert len(await stack.fork_groups.list_branches(group.group_id)) == 2
    assert len(stack.runs._runs) == 2
    assert credentials.calls
    assert secrets.calls
    warnings = [item for item in caplog.records if item.levelno == logging.WARNING]
    assert warnings


async def test_resolve_proposal_accept_dismiss_idempotent_and_ownership() -> None:
    """Решение по предложению: accept/dismiss CAS, повтор идемпотентен, чужой — NotFound."""
    advisor = _Advisor()
    stack = _build_stack(advisor=advisor)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None
    group = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)
    assert group is not None
    use_case = ResolveForkProposalUseCase(
        groups=stack.fork_groups,
        runs=stack.runs,
        conversations=stack.conversations,
        clock=lambda: _NOW,
    )

    accepted = await use_case.execute(
        ResolveForkProposalCommand(user_id=_USER, group_id=group.group_id, action='accept')
    )
    repeat = await use_case.execute(user_id=_USER, group_id=group.group_id, action='accept')
    foreign = None
    try:
        await use_case.execute(user_id=_OTHER, group_id=group.group_id, action='accept')
    except NotFoundError:
        foreign = 'not_found'
    conflicting = None
    try:
        await use_case.execute(user_id=_USER, group_id=group.group_id, action='dismiss')
    except InvalidCommandError as exc:
        conflicting = exc.details.get('reason')
    invalid_action = None
    try:
        await use_case.execute(user_id=_USER, group_id=group.group_id, action='weird')
    except InvalidCommandError as exc:
        invalid_action = exc.details.get('reason')

    assert accepted.status is ForkGroupStatus.ACCEPTED
    assert accepted.decided_at == _NOW
    assert repeat.status is ForkGroupStatus.ACCEPTED
    assert foreign == 'not_found'
    assert conflicting == 'fork_proposal_resolved'
    assert invalid_action == 'invalid_fork_action'
    assert await stack.runs.list_for_user(user_id=_USER, limit=50) == ()

    speculative = ForkGroupRecord(
        group_id='44444444-4444-4444-8444-444444444444',
        user_id=_USER,
        source_conversation_id=_SOURCE_CONV,
        source_run_id='run-other',
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.RUNNING,
        suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
        created_at=_NOW,
        updated_at=_NOW,
    )
    await stack.fork_groups.create_group(speculative)
    not_proposal = None
    try:
        await use_case.execute(user_id=_USER, group_id=speculative.group_id, action='dismiss')
    except InvalidCommandError as exc:
        not_proposal = exc.details.get('reason')
    assert not_proposal == 'not_fork_proposal'


async def test_adopt_branch_makes_it_visible_and_is_owner_idempotent() -> None:  # noqa: PLR0915 - линейный сценарий
    """До adopt ветка скрыта; owner-adopt открывает её в списке и поиске идемпотентно."""
    advisor = _Advisor(
        decision=ForkAdviceDecision(
            advice=ForkAdvice.SPECULATIVE_AUTO_FORK,
            confidence=0.9,
            fallback=False,
            reason='decision',
        )
    )
    stack = _build_stack(advisor=advisor)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None
    group = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)
    assert group is not None
    branches = await stack.fork_groups.list_branches(group.group_id)
    target = branches[0]
    await stack.runs.transition(run_id=target.run_id, status=RunStatus.COMPLETED, now=_NOW)
    await stack.conversations.append(
        MessageRecord(
            conversation_id=target.conversation_id,
            message_id=f'{target.run_id}:assistant',
            run_id=target.run_id,
            role='assistant',
            content='Ответ ветки для проверки выдержки. ' * 20,
            created_at=_NOW,
        ),
        now=_NOW,
    )
    list_query = ListForkGroupsQuery(groups=stack.fork_groups, runs=stack.runs, conversations=stack.conversations)
    get_query = GetForkGroupQuery(groups=stack.fork_groups, runs=stack.runs, conversations=stack.conversations)
    adopt = AdoptSpeculativeBranchUseCase(
        groups=stack.fork_groups,
        runs=stack.runs,
        conversations=stack.conversations,
        clock=lambda: _NOW,
    )
    read_model = InMemoryConversationReadModel(
        conversations=stack.conversations,
        runs=stack.runs,
        proposals=InMemoryProposalRepository(),
        events=stack.events,
        run_messages=InMemoryRunMessageQueue(conversations=stack.conversations, runs=stack.runs),
    )
    search = SessionSearchService(read_model=read_model)

    before_views = await list_query.execute(user_id=_USER, conversation_id=_SOURCE_CONV)
    assert len(before_views) == 1
    branch_view = before_views[0].branches[0]
    assert branch_view.adopted is False
    assert branch_view.run_status == 'completed'
    assert branch_view.excerpt
    assert len(branch_view.excerpt) <= 280
    assert await search.search(user_id=_USER, query='Второй вопрос') == ()
    assert await list_query.execute(user_id=_OTHER, conversation_id=_SOURCE_CONV) == ()
    foreign_get = None
    try:
        await get_query.execute(user_id=_OTHER, group_id=group.group_id)
    except NotFoundError:
        foreign_get = 'not_found'

    adopted = await adopt.execute(
        AdoptSpeculativeBranchCommand(user_id=_USER, group_id=group.group_id, branch_id=target.branch_id)
    )
    repeat = await adopt.execute(user_id=_USER, group_id=group.group_id, branch_id=target.branch_id)

    assert foreign_get == 'not_found'
    assert adopted.branches[0].adopted is True
    assert repeat.branches[0].adopted is True
    stored_branch = await stack.fork_groups.get_by_branch_run_id(target.run_id)
    assert stored_branch is not None
    assert stored_branch[1].adopted_at == _NOW
    visible = await stack.conversations.list_for_user(user_id=_USER, limit=50)
    assert {item.conversation_id for item in visible} == {_SOURCE_CONV, target.conversation_id}
    search_ids = {hit.conversation_id for hit in await search.search(user_id=_USER, query='Второй вопрос')}
    assert target.conversation_id in search_ids
    foreign_adopt = None
    try:
        await adopt.execute(user_id=_OTHER, group_id=group.group_id, branch_id=target.branch_id)
    except NotFoundError:
        foreign_adopt = 'not_found'
    wrong_branch = None
    try:
        await adopt.execute(user_id=_USER, group_id=group.group_id, branch_id='00000000-0000-4000-8000-000000000000')
    except NotFoundError:
        wrong_branch = 'not_found'
    assert foreign_adopt == 'not_found'
    assert wrong_branch == 'not_found'


class _StartReturnsNone:
    """Подменённый запуск веток, возвращающий `None` без исключения."""

    async def start(self, source_record: RunRecord, *, group_id: str, **kwargs: Any) -> None:
        del source_record, group_id, kwargs


def _start_without_history(stack: _Stack) -> StartSpeculativeForkUseCase:
    """Собрать сценарий запуска веток без истории сообщений."""
    uow = InMemoryTurnAcceptUnitOfWork(
        conversations=stack.conversations,
        runs=stack.runs,
        fork_groups=stack.fork_groups,
    )
    return StartSpeculativeForkUseCase(
        runs=stack.coordinator,
        unit_of_work=uow,
        history=None,
        conversations=stack.conversations,
        groups=stack.fork_groups,
        credentials=stack.credentials,
        secrets=stack.secrets,
        agent_id=SPECULATIVE_FORK_AGENT_ID,
        clock=lambda: _NOW,
    )


async def _running_group(stack: _Stack, group_id: str) -> ForkGroupRecord:
    group = ForkGroupRecord(
        group_id=group_id,
        user_id=_USER,
        source_conversation_id=_SOURCE_CONV,
        source_run_id=_SOURCE_RUN,
        kind=ForkGroupKind.SPECULATIVE,
        status=ForkGroupStatus.RUNNING,
        suggestion=ForkAdvice.SPECULATIVE_AUTO_FORK,
        created_at=_NOW,
        updated_at=_NOW,
    )
    await stack.fork_groups.create_group(group)
    return group


@pytest.mark.parametrize(
    ('with_messages', 'prompt', 'expected_context'),
    [
        (True, 'Второй вопрос', (('user', 'Первый вопрос'), ('assistant', 'Первый ответ'))),
        (True, 'Неизвестный запрос', ()),
        (False, 'Запрос без истории', ()),
    ],
)
async def test_start_context_without_history_never_includes_final_answer(
    with_messages: bool,
    prompt: str,
    expected_context: tuple[tuple[str, str], ...],
) -> None:
    """Без истории контекст строго до найденного user-хода либо пуст, без финального ответа."""
    stack = _build_stack()
    await _seed_source(stack.conversations, with_messages=with_messages)
    group = await _running_group(stack, '55555555-5555-4555-8555-555555555555')
    start = _start_without_history(stack)

    started = await start.start(_record(), group_id=group.group_id, user_prompt=prompt)

    assert started is not None
    assert started.status is ForkGroupStatus.RUNNING
    branches = await stack.fork_groups.list_branches(group.group_id)
    assert len(branches) == 2
    for branch in branches:
        fork = await stack.conversations.get_fork(branch.conversation_id)
        assert fork is not None
        assert fork.context_messages == expected_context
        assert _FINAL not in {content for _, content in fork.context_messages}


async def test_advisor_marks_group_failed_when_start_returns_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`start`, вернувший `None`, не оставляет группу `running`: failed + WARNING без контента."""
    caplog.set_level(logging.WARNING)
    advisor = _Advisor(
        decision=ForkAdviceDecision(
            advice=ForkAdvice.SPECULATIVE_AUTO_FORK,
            confidence=0.9,
            fallback=False,
            reason='decision',
        )
    )
    stack = _build_stack(advisor=advisor)
    await _seed_source(stack.conversations)
    assert stack.advisor_service is not None
    stack.advisor_service._start_speculative = cast('Any', _StartReturnsNone())

    group = await stack.advisor_service.consider_completed_run(_record(), final_text=_FINAL)

    assert group is not None
    assert group.status is ForkGroupStatus.FAILED
    assert group.error_code == 'branch_start_failed'
    stored = await stack.fork_groups.get_by_source_run_id(_SOURCE_RUN)
    assert stored is not None
    assert stored.status is ForkGroupStatus.FAILED
    assert stored.error_code == 'branch_start_failed'
    assert await stack.fork_groups.list_branches(group.group_id) == ()
    warnings = [item for item in caplog.records if getattr(item, 'code', None) == 'fork_group_start_unavailable']
    assert len(warnings) == 1
    logged = warnings[0].__dict__
    assert logged['group_id'] == group.group_id
    assert logged['error_code'] == 'branch_start_failed'
    assert _FINAL not in str(logged)
    assert 'Второй вопрос' not in str(logged)
