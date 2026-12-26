"""SmartSteerTriage: сценарии триажа, предложения ветки и явные решения владельца."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
    InMemorySteerProposalRepository,
    InMemoryTurnAcceptUnitOfWork,
)

from src.application.conversations.history import ConversationHistoryService
from src.application.errors import (
    ForbiddenError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
)
from src.application.events import RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.queue import EnqueueRunMessageCommand, EnqueueRunMessageUseCase
from src.application.runs.steer_triage import (
    ListSteerProposalsQuery,
    ResolveSteerProposalAction,
    ResolveSteerProposalCommand,
    ResolveSteerProposalUseCase,
    TriageActiveRunMessageUseCase,
    branch_conversation_id,
)
from src.application.runs.turn import AcceptTurnUseCase
from src.application.shared.dto import SelectionRequest, SelectionResult
from src.domain.steer_triage import (
    SteerBranchProposalStatus,
    SteerTriageClassification,
    SteerTriageOutcome,
)

_USER = 'usr_owner'
_OTHER = 'usr_other'
_NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class _Clock:
    """Детерминированные часы."""

    def __call__(self) -> datetime:
        """Вернуть фиксированное время."""
        return _NOW


class _Ids:
    """Последовательные id предложений."""

    def __init__(self) -> None:
        self._next = 0

    def __call__(self) -> str:
        """Вернуть очередной id."""
        self._next += 1
        return f'11111111-1111-4111-8111-{self._next:012d}'


class _Classifier:
    """Двойник классификатора с записью вызовов."""

    def __init__(
        self,
        *,
        outcome: SteerTriageOutcome = SteerTriageOutcome.ADDITIVE_HINT,
        confidence: float = 0.9,
        error: Exception | None = None,
    ) -> None:
        self._outcome = outcome
        self._confidence = confidence
        self._error = error
        self.calls: list[dict[str, str]] = []

    async def classify(self, *, run_id: str, active_prompt: str, message: str) -> SteerTriageClassification:
        """Записать вызов и вернуть заданное решение или сбой."""
        self.calls.append({'run_id': run_id, 'active_prompt': active_prompt, 'message': message})
        if self._error is not None:
            raise self._error
        return SteerTriageClassification(
            outcome=self._outcome,
            confidence=self._confidence,
            fallback=self._outcome is SteerTriageOutcome.ADDITIVE_HINT,
            reason=self._outcome.value,
            backend='typesafe',
        )


class _Selection:
    """Резолвер выбора агента: тест проверяет прикладной сценарий, не каталог."""

    def execute(self, request: SelectionRequest) -> SelectionResult:
        """Вернуть разрешённого агента для любого запроса теста."""
        del request
        return SelectionResult(agent_id='assistant', provider='ollama', model='', reasoning_effort='auto')


class _FailingProposals(InMemorySteerProposalRepository):
    """Хранилище, падающее на создании предложения."""

    async def create_pending(self, proposal: Any, *, pending_limit: int) -> Any:
        del proposal, pending_limit
        raise RuntimeError('proposals down')


class _Stack:
    """Собранный in-memory стек для сценариев триажа."""

    def __init__(self, *, classifier: Any = None, max_pending: int = 3, proposals: Any = None) -> None:
        self.conversations = InMemoryConversationRepository()
        self.runs = InMemoryRunRepository()
        self.events = InMemoryRunEventStore(runs=self.runs)
        self.runs.attach_events(self.events)
        self.coordinator = RunCoordinator(
            runs=self.runs,
            events=self.events,
            clock=_Clock(),
            lease_seconds=30.0,
        )
        self.queue = InMemoryRunMessageQueue(conversations=self.conversations, runs=self.runs)
        self.history = ConversationHistoryService(conversations=self.conversations, clock=_Clock())
        self.proposals = proposals if proposals is not None else InMemorySteerProposalRepository(runs=self.runs)
        self.enqueue = EnqueueRunMessageUseCase(
            runs=self.coordinator,
            queue=self.queue,
            history=self.history,
            clock=_Clock(),
        )
        self.accept_turn = AcceptTurnUseCase(
            selection=_Selection(),  # ty: ignore[invalid-argument-type]  # структурный тестовый двойник
            runs=self.coordinator,
            execution_mode='worker',
            unit_of_work=InMemoryTurnAcceptUnitOfWork(conversations=self.conversations, runs=self.runs),
            history=self.history,
            conversations=self.conversations,
        )
        self.classifier = classifier
        self.triage = TriageActiveRunMessageUseCase(
            runs=self.runs,
            queue=self.queue,
            enqueue=self.enqueue,
            proposals=self.proposals,
            classifier=self.classifier,
            max_side_branch_per_run=max_pending,
            clock=_Clock(),
            id_factory=_Ids(),
        )
        self.list_proposals = ListSteerProposalsQuery(runs=self.runs, proposals=self.proposals)
        self.resolve = ResolveSteerProposalUseCase(
            proposals=self.proposals,
            runs=self.runs,
            enqueue=self.enqueue,
            accept_turn=self.accept_turn,
            clock=_Clock(),
        )

    async def running(self, *, user_id: str = _USER) -> Any:
        """Создать и захватить running-запуск с входом."""
        record = await self.coordinator.accept(
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id=user_id,
            agent_id='assistant',
        )
        await self.coordinator.save_input(run_id=record.run_id, prompt='Разбери запрос')
        claimed = await self.coordinator.claim(record.run_id, worker_id='worker-a')
        assert claimed is not None
        return claimed

    async def side_branch(self, *, user_id: str = _USER, key: str = 'k-branch', content: str = 'Отдельная тема') -> Any:
        """Создать pending-предложение через триаж с side_branch-классификатором."""
        self.classifier = _Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH)
        self.triage._classifier = self.classifier
        run = await self.running(user_id=user_id)
        result = await self.triage.execute(
            EnqueueRunMessageCommand(user_id=user_id, run_id=run.run_id, content=content, idempotency_key=key)
        )
        assert result.proposal is not None
        return run, result.proposal


async def test_disabled_classifier_enqueues_without_call() -> None:
    """Без классификатора сообщение идёт прежней durable-очередью."""
    # Arrange
    stack = _Stack(classifier=None)
    run = await stack.running()

    # Act
    result = await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Уточнение', idempotency_key='k1')
    )

    # Assert
    assert result.kind == 'queued'
    assert result.queued is not None
    assert await stack.queue.count_pending(run.run_id) == 1
    stored = await stack.history.message_for_run(run.run_id, role='user')
    assert stored is not None
    assert stored.message_id == result.queued.message_id


async def test_additive_calls_classifier_and_enqueues() -> None:
    """Additive-решение классификатора сохраняет прежнюю очередь и историю."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.ADDITIVE_HINT)
    stack = _Stack(classifier=classifier)
    run = await stack.running()

    # Act
    result = await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Добавь Python', idempotency_key='k1')
    )

    # Assert
    assert result.kind == 'queued'
    assert result.queued is not None
    assert result.queued.content == 'Добавь Python'
    assert classifier.calls == [{'run_id': run.run_id, 'active_prompt': 'Разбери запрос', 'message': 'Добавь Python'}]
    assert await stack.queue.count_pending(run.run_id) == 1


async def test_side_branch_creates_pending_proposal_without_queue_or_history() -> None:
    """Side branch создаёт pending-предложение и не ставит сообщение в очередь/историю."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH)
    stack = _Stack(classifier=classifier)
    run = await stack.running()

    # Act
    result = await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Новая задача', idempotency_key='k1')
    )

    # Assert
    assert result.kind == 'side_branch_proposed'
    assert result.queued is None
    assert result.proposal is not None
    assert result.proposal.preview == 'Новая задача'
    assert result.proposal.proposal_id
    assert await stack.queue.count_pending(run.run_id) == 0
    assert await stack.history.message_for_run(run.run_id, role='user') is None
    stored = await stack.proposals.get_for_user(user_id=_USER, proposal_id=result.proposal.proposal_id)
    assert stored is not None
    assert stored.status is SteerBranchProposalStatus.PENDING
    assert stored.content == 'Новая задача'
    assert stored.conversation_id == run.conversation_id
    assert stored.run_id == run.run_id


async def test_repeat_pending_proposal_is_idempotent_without_classifier_call() -> None:
    """Повтор ключа pending-предложения возвращает ту же карточку без вызова модели."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH)
    stack = _Stack(classifier=classifier)
    run = await stack.running()
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Тема', idempotency_key='k1')

    # Act
    first = await stack.triage.execute(command)
    second = await stack.triage.execute(command)

    # Assert
    assert first.proposal is not None
    assert second.proposal is not None
    assert first.proposal.proposal_id == second.proposal.proposal_id
    assert len(classifier.calls) == 1
    assert await stack.proposals.count_pending(user_id=_USER, run_id=run.run_id) == 1


async def test_repeat_queued_key_returns_existing_without_classifier_call() -> None:
    """Повтор ключа уже поставленного сообщения возвращает его без классификатора."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.ADDITIVE_HINT)
    stack = _Stack(classifier=classifier)
    run = await stack.running()
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Уточнение', idempotency_key='k1')

    # Act
    first = await stack.triage.execute(command)
    second = await stack.triage.execute(command)

    # Assert
    assert first.queued is not None
    assert second.queued is not None
    assert first.queued.message_id == second.queued.message_id
    assert len(classifier.calls) == 1
    assert await stack.queue.count_pending(run.run_id) == 1


async def test_same_key_with_other_content_conflicts_in_both_paths() -> None:
    """Тот же ключ с другим текстом — конфликт и для предложения, и для очереди."""
    # Arrange
    stack = _Stack(classifier=_Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH))
    run = await stack.running()
    await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='первое', idempotency_key='k1')
    )
    queue_stack = _Stack(classifier=_Classifier(outcome=SteerTriageOutcome.ADDITIVE_HINT))
    queue_run = await queue_stack.running()
    await queue_stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=queue_run.run_id, content='первое', idempotency_key='k1')
    )

    # Act / Assert
    with pytest.raises(IdempotencyConflictError):
        await stack.triage.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='второе', idempotency_key='k1')
        )
    with pytest.raises(IdempotencyConflictError):
        await queue_stack.triage.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=queue_run.run_id, content='второе', idempotency_key='k1')
        )
    assert await stack.proposals.count_pending(user_id=_USER, run_id=run.run_id) == 1
    assert await queue_stack.queue.count_pending(queue_run.run_id) == 1


async def test_repeat_triage_after_proposal_resolved_is_rejected() -> None:
    """Повтор триажа по ключу уже обработанного предложения не создаёт второе."""
    # Arrange
    stack = _Stack()
    run, proposal = await stack.side_branch(key='k1')
    await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.DISMISS
        )
    )

    # Act / Assert
    with pytest.raises(InvalidCommandError) as exc_info:
        await stack.triage.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Отдельная тема', idempotency_key='k1')
        )
    assert exc_info.value.details['reason'] == 'steer_proposal_resolved'
    assert await stack.proposals.count_pending(user_id=_USER, run_id=run.run_id) == 0


async def test_pending_limit_falls_back_to_queue_without_classifier_call() -> None:
    """При достигнутом лимите pending сообщение уходит в очередь без вызова модели."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH)
    stack = _Stack(classifier=classifier, max_pending=1)
    run = await stack.running()
    await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Первая тема', idempotency_key='k1')
    )
    calls_before = len(classifier.calls)

    # Act
    result = await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Вторая тема', idempotency_key='k2')
    )

    # Assert
    assert result.kind == 'queued'
    assert len(classifier.calls) == calls_before
    assert await stack.queue.count_pending(run.run_id) == 1
    assert await stack.proposals.count_pending(user_id=_USER, run_id=run.run_id) == 1


async def test_classifier_exception_falls_back_to_queue() -> None:
    """Исключение классификатора не теряет сообщение: оно уходит в очередь."""
    # Arrange
    stack = _Stack(classifier=_Classifier(error=RuntimeError('model down')))
    run = await stack.running()

    # Act
    result = await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Уточнение', idempotency_key='k1')
    )

    # Assert
    assert result.kind == 'queued'
    assert result.queued is not None
    assert await stack.queue.count_pending(run.run_id) == 1


async def test_proposal_create_failure_falls_back_to_queue() -> None:
    """Сбой записи предложения возвращает сообщение в прежнюю очередь."""
    # Arrange
    stack = _Stack(
        classifier=_Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH),
        proposals=_FailingProposals(),
    )
    run = await stack.running()

    # Act
    result = await stack.triage.execute(
        EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Тема', idempotency_key='k1')
    )

    # Assert
    assert result.kind == 'queued'
    assert await stack.queue.count_pending(run.run_id) == 1


async def test_triage_rejects_foreign_and_unknown_run() -> None:
    """Чужой запуск отклоняется Forbidden, неизвестный — NotFound, без вызова модели."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH)
    stack = _Stack(classifier=classifier)
    run = await stack.running()

    # Act / Assert
    with pytest.raises(ForbiddenError):
        await stack.triage.execute(
            EnqueueRunMessageCommand(user_id=_OTHER, run_id=run.run_id, content='Тема', idempotency_key='k1')
        )
    with pytest.raises(NotFoundError):
        await stack.triage.execute(
            EnqueueRunMessageCommand(user_id=_USER, run_id='missing', content='Тема', idempotency_key='k2')
        )
    assert classifier.calls == []


async def test_concurrent_triage_same_key_creates_one_proposal() -> None:
    """Две параллельные доставки одного ключа дают одно предложение."""
    # Arrange
    classifier = _Classifier(outcome=SteerTriageOutcome.SIDE_BRANCH)
    stack = _Stack(classifier=classifier)
    run = await stack.running()
    command = EnqueueRunMessageCommand(user_id=_USER, run_id=run.run_id, content='Тема', idempotency_key='k1')

    # Act
    first, second = await asyncio.gather(stack.triage.execute(command), stack.triage.execute(command))

    # Assert
    assert first.proposal is not None
    assert second.proposal is not None
    assert first.proposal.proposal_id == second.proposal.proposal_id
    assert await stack.proposals.count_pending(user_id=_USER, run_id=run.run_id) == 1


async def test_list_pending_only_active_run_and_owner() -> None:
    """Карточки видны только владельцу активного запуска; терминал скрывает их."""
    # Arrange
    stack = _Stack()
    run, proposal = await stack.side_branch()

    # Act
    views = await stack.list_proposals.execute(
        user_id=_USER,
        conversation_id=run.conversation_id,
        run_id=run.run_id,
    )
    await stack.coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')
    after_terminal = await stack.list_proposals.execute(
        user_id=_USER,
        conversation_id=run.conversation_id,
        run_id=run.run_id,
    )

    # Assert
    assert [view.proposal_id for view in views] == [proposal.proposal_id]
    assert views[0].preview == 'Отдельная тема'
    assert after_terminal == ()
    with pytest.raises(NotFoundError):
        await stack.list_proposals.execute(
            user_id=_OTHER,
            conversation_id=run.conversation_id,
            run_id=run.run_id,
        )


async def test_dismiss_clears_content_and_is_idempotent() -> None:
    """Отклонение очищает текст, ставит decided_at и повторяется безопасно."""
    # Arrange
    stack = _Stack()
    _run, proposal = await stack.side_branch()

    # Act
    result = await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.DISMISS
        )
    )
    repeat = await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.DISMISS
        )
    )

    # Assert
    assert result.already_resolved is False
    assert repeat.already_resolved is True
    stored = await stack.proposals.get_for_user(user_id=_USER, proposal_id=proposal.proposal_id)
    assert stored is not None
    assert stored.status is SteerBranchProposalStatus.DISMISSED
    assert stored.content == ''
    assert stored.decided_at == _NOW
    with pytest.raises(InvalidCommandError) as exc_info:
        await stack.resolve.execute(
            ResolveSteerProposalCommand(
                user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.ENQUEUE_NOW
            )
        )
    assert exc_info.value.details['reason'] == 'steer_proposal_resolved'


async def test_enqueue_now_enqueues_message_and_marks_enqueued() -> None:
    """«Добавить в текущий запуск» ставит сообщение в очередь и закрывает предложение."""
    # Arrange
    stack = _Stack()
    run, proposal = await stack.side_branch()

    # Act
    result = await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.ENQUEUE_NOW
        )
    )
    repeat = await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.ENQUEUE_NOW
        )
    )

    # Assert
    assert result.queued is not None
    assert result.queued.content == 'Отдельная тема'
    assert result.queued.run_id == run.run_id
    assert result.already_resolved is False
    assert repeat.already_resolved is True
    assert await stack.queue.count_pending(run.run_id) == 1
    stored = await stack.proposals.get_for_user(user_id=_USER, proposal_id=proposal.proposal_id)
    assert stored is not None
    assert stored.status is SteerBranchProposalStatus.ENQUEUED
    assert stored.content == ''
    assert stored.resolved_message_id == result.queued.message_id


async def test_enqueue_now_terminal_run_is_stale() -> None:
    """Если исходный запуск завершился, enqueue_now отклоняется proposal_stale."""
    # Arrange
    stack = _Stack()
    run, proposal = await stack.side_branch()
    await stack.coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')

    # Act / Assert
    with pytest.raises(InvalidCommandError) as exc_info:
        await stack.resolve.execute(
            ResolveSteerProposalCommand(
                user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.ENQUEUE_NOW
            )
        )
    assert exc_info.value.details['reason'] == 'proposal_stale'
    stored = await stack.proposals.get_for_user(user_id=_USER, proposal_id=proposal.proposal_id)
    assert stored is not None
    assert stored.status is SteerBranchProposalStatus.PENDING
    assert stored.content == 'Отдельная тема'
    assert await stack.queue.count_pending(run.run_id) == 0


async def test_accept_branch_creates_new_conversation_and_run_without_touching_source() -> None:
    """Открытие ветки создаёт новый разговор и запуск, не меняя исходный запуск."""
    # Arrange
    stack = _Stack()
    run, proposal = await stack.side_branch()

    # Act
    result = await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER,
            proposal_id=proposal.proposal_id,
            action=ResolveSteerProposalAction.ACCEPT_BRANCH,
            user_role='user',
        )
    )

    # Assert
    assert result.conversation_id == branch_conversation_id(proposal.proposal_id)
    assert result.run_id
    assert result.conversation_id != run.conversation_id
    new_run = await stack.runs.get(result.run_id)
    assert new_run is not None
    assert new_run.user_id == _USER
    assert new_run.status is RunStatus.ACCEPTED
    assert new_run.agent_id == run.agent_id
    assert new_run.conversation_id == result.conversation_id
    source_after = await stack.runs.get(run.run_id)
    assert source_after is not None
    assert source_after.status is RunStatus.RUNNING
    stored = await stack.proposals.get_for_user(user_id=_USER, proposal_id=proposal.proposal_id)
    assert stored is not None
    assert stored.status is SteerBranchProposalStatus.ACCEPTED
    assert stored.content == ''
    assert stored.resolved_conversation_id == result.conversation_id
    assert stored.resolved_run_id == result.run_id
    message = await stack.history.message_for_run(result.run_id, role='user')
    assert message is not None
    assert message.content == 'Отдельная тема'


async def test_accept_branch_repeat_is_idempotent() -> None:
    """Повторный accept возвращает ту же ветку и не создаёт второй запуск."""
    # Arrange
    stack = _Stack()
    _run, proposal = await stack.side_branch()
    command = ResolveSteerProposalCommand(
        user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.ACCEPT_BRANCH
    )
    first = await stack.resolve.execute(command)

    # Act
    second = await stack.resolve.execute(command)

    # Assert
    assert second.already_resolved is True
    assert second.conversation_id == first.conversation_id
    assert second.run_id == first.run_id
    runs = await stack.runs.list_for_user(user_id=_USER, limit=10)
    assert len([item for item in runs if item.conversation_id == first.conversation_id]) == 1


async def test_accept_branch_allowed_after_source_run_terminal() -> None:
    """Явное открытие ветки работает и после завершения исходного запуска."""
    # Arrange
    stack = _Stack()
    run, proposal = await stack.side_branch()
    await stack.coordinator.finish(run.run_id, status=RunStatus.COMPLETED, worker_id='worker-a')

    # Act
    result = await stack.resolve.execute(
        ResolveSteerProposalCommand(
            user_id=_USER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.ACCEPT_BRANCH
        )
    )

    # Assert
    assert result.run_id
    assert result.conversation_id == branch_conversation_id(proposal.proposal_id)


async def test_resolve_rejects_foreign_owner_unknown_and_invalid_action() -> None:
    """Чужое предложение неотличимо от отсутствующего; действие проверяется."""
    # Arrange
    stack = _Stack()
    _run, proposal = await stack.side_branch()

    # Act / Assert
    with pytest.raises(NotFoundError):
        await stack.resolve.execute(
            ResolveSteerProposalCommand(
                user_id=_OTHER, proposal_id=proposal.proposal_id, action=ResolveSteerProposalAction.DISMISS
            )
        )
    with pytest.raises(NotFoundError):
        await stack.resolve.execute(
            ResolveSteerProposalCommand(user_id=_USER, proposal_id='missing', action=ResolveSteerProposalAction.DISMISS)
        )
    with pytest.raises(InvalidCommandError) as exc_info:
        await stack.resolve.execute(
            ResolveSteerProposalCommand(user_id=_USER, proposal_id=proposal.proposal_id, action='unknown')
        )
    assert exc_info.value.details['reason'] == 'invalid_steer_action'
    stored = await stack.proposals.get_for_user(user_id=_USER, proposal_id=proposal.proposal_id)
    assert stored is not None
    assert stored.status is SteerBranchProposalStatus.PENDING
    assert stored.content == 'Отдельная тема'
