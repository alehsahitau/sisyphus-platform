# ty: ignore[unknown-argument]
"""W3 HITL 2.0 UI: причина отказа, квитанции и история решений."""

from __future__ import annotations

import inspect
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from src.application.approvals.dto import (
    ApprovalResult,
    Decision,
    Proposal,
    ProposalStatus,
)
from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.application.errors import AlreadyResolvedError, VersionConflictError
from src.application.events import EventKind
from src.ui_reflex.blocks.proposals import validate_decision_comment
from src.ui_reflex.chat.components_approvals import _approval_card, _approval_receipt
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.projection import ChatView, decision_history_view, proposal_queue_view
from src.ui_reflex.workspace.components.history import _decision_row
from src.ui_reflex.workspace.components.review import _review_card, _review_resolved
from src.ui_reflex.workspace.components.today import _queue_card
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

_USER = 'usr_hitl'
_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _proposal(
    proposal_id: str = 'p1',
    *,
    kind: str = 'mcp_tool',
    status: ProposalStatus = ProposalStatus.PENDING,
) -> Proposal:
    return Proposal(
        proposal_id=proposal_id,
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        profile_id=_USER,
        section=kind,
        before_text='Старое.',
        after_text='Новое.',
        rationale='точнее',
        base_version=2,
        proposal_hash=f'hash-{proposal_id}',
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
        evidence={'kind': kind},
    )


def _result(
    *,
    proposal_id: str = 'p1',
    decision: str = 'approve',
    comment: str = '',
    resume_decisions: tuple[dict[str, str], ...] = (),
) -> ApprovalResult:
    proposal = _proposal(
        proposal_id,
        status=ProposalStatus.APPROVED if decision == 'approve' else ProposalStatus.REJECTED,
    )
    recorded = Decision(
        decision_id='dec-1',
        proposal_id=proposal_id,
        actor_id=_USER,
        decision=decision,  # ty: ignore[invalid-argument-type]  # тест выбирает approve/reject
        comment=comment,
        created_at=_NOW,
    )
    return ApprovalResult(
        proposal=proposal,
        decision=recorded,
        applied=decision == 'approve',
        status_message='chat.approval.receipt_tool_applied'
        if decision == 'approve'
        else 'chat.approval.receipt_tool_rejected',
        status_params={},
        resume_decisions=resume_decisions,
    )


class _ResolveUseCase:
    """Фейковый сценарий решения: записывает аргументы и отдаёт результат/ошибку."""

    def __init__(self, *, result: ApprovalResult | None = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> ApprovalResult:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


async def _drain(result: Any) -> None:
    """Выполнить async-генератор события до конца или дождаться awaitable."""
    if inspect.isasyncgen(result):
        async for _ in result:
            pass
        return
    if inspect.isawaitable(result):
        await result


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


def _workspace() -> WorkspaceState:
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


def _runs() -> RunsState:
    return RunsState(_reflex_internal_init=True, init_substates=False)


def _wire_runs(monkeypatch: pytest.MonkeyPatch) -> tuple[WorkspaceState, RunsState]:
    state = _workspace()
    runs = _runs()

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    return state, runs


def _wire_chat(monkeypatch: pytest.MonkeyPatch, usecase: _ResolveUseCase) -> ChatState:
    state = _chat()
    container = SimpleNamespace(resolve_approval_use_case=usecase)

    async def _principal(_self: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    return state


def _wire_workspace(
    monkeypatch: pytest.MonkeyPatch,
    usecase: _ResolveUseCase,
    *,
    section: str = 'review',
) -> tuple[WorkspaceState, RunsState]:
    state, runs = _wire_runs(monkeypatch)
    state.section = section
    runs.locale = 'ru'
    container = SimpleNamespace(resolve_approval_use_case=usecase)

    async def _principal(_self: Any) -> str:
        return _USER

    async def _after(_self: Any, _container: Any, *, user_id: str) -> None:
        del _self, _container, user_id

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_after_decision', _after)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)
    return state, runs


# --- Валидация ---------------------------------------------------------------


def test_validate_decision_comment_optional_and_bounded() -> None:
    """Причина отказа необязательна, но длиннее лимита отклоняется."""
    assert validate_decision_comment('') == ('', '')
    assert validate_decision_comment('  нет оснований  ') == ('нет оснований', '')
    assert validate_decision_comment('x' * (MAX_DECISION_COMMENT_CHARS + 1)) == ('', 'chat.approval.reject_too_long')


# --- Карточка и проекция -----------------------------------------------------


def test_approval_card_renders_reject_form() -> None:
    """Карточка чата показывает форму причины отказа и связывает её с полем."""
    item = proposal_queue_view(_proposal())
    markup = _markup(_approval_card(item, state=ChatState))

    assert '"data-approval-reject":"true"' in markup
    assert 'chat.approval.reject_title' in markup
    assert 'chat.approval.reject_label' in markup
    assert 'chat.approval.reject_hint' in markup
    assert '"data-approval-action":"reject-confirm"' in markup
    assert '"data-approval-consequence":"true"' in markup
    assert 'approval-reject-p1-hint' in markup
    assert 'approval-reject-p1-error' in markup
    assert 'aria-invalid' in markup
    assert '44px' in markup


def test_queue_and_review_cards_share_reject_controls() -> None:
    """«Сегодня» и `/review` используют общие data-* и разметку формы отказа."""
    item = proposal_queue_view(_proposal())
    today_markup = _markup(_queue_card(item))
    review_markup = _markup(_review_card(item))

    assert '"data-approval-reject":"true"' in today_markup
    assert '"data-approval-action":"reject-confirm"' in today_markup
    assert '"data-review-action":"reject"' in review_markup
    assert '"data-review-action":"reject-confirm"' in review_markup
    assert '"data-approval-reject":"true"' in review_markup
    assert '"data-approval-consequence":"true"' in today_markup
    assert '"data-approval-consequence":"true"' in review_markup


def _script_text(event: Any) -> str:
    """Текст JavaScript из возвращённого `rx.call_script`."""
    assert event is not None
    values = [getattr(value, '_var_value', None) for _, value in event.args]
    return ' '.join(str(value) for value in values if isinstance(value, str))


def test_reject_form_focus_scripts_cover_open_and_cancel() -> None:
    """Открытие фокусирует поле, отмена возвращает фокус на триггер той же карточки."""
    state = _chat()
    opened = state.open_approval_reject('p1')
    assert '[data-approval-reject-input]' in _script_text(opened)
    assert '"/p1"' in _script_text(opened) or '"p1"' in _script_text(opened)

    cancelled = state.cancel_approval_reject()
    text = _script_text(cancelled)
    assert 'data-approval-action' in text
    assert 'data-review-action' in text
    assert '"p1"' in text
    assert state.approval_reject_id == ''


async def test_reject_submit_ignores_stale_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Устаревшее событие другой карточки не отправляет сохранённую причину."""
    usecase = _ResolveUseCase(result=_result(decision='reject'))
    chat = _wire_chat(monkeypatch, usecase)
    chat.locale = 'ru'
    chat.open_approval_reject('p1')
    chat.set_approval_reject_comment('Причина для p1')

    await _drain(chat.submit_approval_reject('p2'))

    assert usecase.calls == []
    workspace, runs = _wire_workspace(monkeypatch, usecase, section='review')
    await workspace.open_approval_reject('p1')
    await workspace.set_approval_reject_comment('Причина для p1')
    await _drain(workspace.submit_approval_reject('p2'))
    assert usecase.calls == []
    assert runs.approval_reject_id == 'p1'


# --- Чат: форма и отправка ---------------------------------------------------


async def test_chat_reject_with_comment_sends_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отклонение передаёт причину отказа и закрывает форму."""
    usecase = _ResolveUseCase(result=_result(decision='reject', comment='Не подтверждено'))
    state = _wire_chat(monkeypatch, usecase)
    state.locale = 'ru'
    state.approvals = [{'proposal_id': 'p1', 'kind': 'mcp_tool', 'after_text': 'args'}]

    state.open_approval_reject('p1')
    state.set_approval_reject_comment('  Не подтверждено  ')
    events = [event async for event in state.submit_approval_reject('p1')]

    assert usecase.calls
    call = usecase.calls[0]
    assert call['decision'] == 'reject'
    assert call['comment'] == 'Не подтверждено'
    assert state.approvals == []
    assert state.approval_reject_id == ''
    assert state._approval_notes['p1'] == {'comment': 'Не подтверждено'}
    assert events == []


async def test_chat_reject_comment_too_long_is_local_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Длинная причина отказа не доходит до сервера и показывает ошибку поля."""
    usecase = _ResolveUseCase(result=_result(decision='reject'))
    state = _wire_chat(monkeypatch, usecase)
    state.locale = 'ru'
    state.approvals = [{'proposal_id': 'p1', 'kind': 'mcp_tool', 'after_text': 'args'}]
    state.open_approval_reject('p1')
    state.approval_reject_comment = 'x' * (MAX_DECISION_COMMENT_CHARS + 1)

    await _drain(state.submit_approval_reject('p1'))

    assert usecase.calls == []
    assert state.approval_reject_error == resolve(
        'chat.approval.reject_too_long', 'ru', limit=MAX_DECISION_COMMENT_CHARS
    )
    assert state.approval_reject_id == 'p1'


@pytest.mark.parametrize(
    ('error', 'expected_code'),
    [
        (VersionConflictError('Секция изменилась.', details={}), 'version_conflict'),
        (AlreadyResolvedError('Уже решено.', details={}), 'already_resolved'),
    ],
)
async def test_chat_conflict_keeps_card_and_form(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_code: str,
) -> None:
    """409/конфликт версии показывает причину, не теряет карточку и форму."""
    usecase = _ResolveUseCase(error=error)
    state = _wire_chat(monkeypatch, usecase)
    state.locale = 'ru'
    state.approvals = [{'proposal_id': 'p1', 'kind': 'mcp_tool', 'after_text': 'args'}]
    state.open_approval_reject('p1')
    state.set_approval_reject_comment('Причина')

    await _drain(state.submit_approval_reject('p1'))

    assert len(usecase.calls) == 1
    assert state.approvals
    assert state.approvals[0]['proposal_id'] == 'p1'
    assert state.approval_reject_id == 'p1'
    assert state.approval_reject_comment == 'Причина'
    assert state.notice_kind == 'error'
    assert state.notice == translate_error(expected_code, 'ru')
    assert state.deciding is False


# --- Workspace: форма и отправка ---------------------------------------------


def _queue_item(proposal_id: str = 'p1', *, kind: str = 'mcp_tool') -> dict[str, Any]:
    return proposal_queue_view(_proposal(proposal_id, kind=kind))


async def test_workspace_review_reject_with_comment_stays_on_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """На проверке reject с причиной отправляет comment и остаётся на экране."""
    usecase = _ResolveUseCase(result=_result(decision='reject', comment='Причина'))
    state, runs = _wire_workspace(monkeypatch, usecase, section='review')
    runs.pending = [_queue_item('p1')]

    await state.open_approval_reject('p1')
    await state.set_approval_reject_comment('  Причина  ')
    events = [event async for event in state.submit_approval_reject('p1')]

    assert usecase.calls
    call = usecase.calls[0]
    assert call['decision'] == 'reject'
    assert call['comment'] == 'Причина'
    assert runs.approval_reject_id == ''
    assert runs.deciding is False
    assert state.section == 'review'
    assert events == []


async def test_workspace_reject_validation_errors_stay_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """Длинная причина не уходит в use case и показывает ошибку поля."""
    usecase = _ResolveUseCase(result=_result())
    state, runs = _wire_workspace(monkeypatch, usecase, section='review')
    runs.pending = [_queue_item('p1')]

    await state.open_approval_reject('p1')
    runs.approval_reject_comment = 'x' * (MAX_DECISION_COMMENT_CHARS + 1)
    await _drain(state.submit_approval_reject('p1'))
    assert runs.approval_reject_error == resolve(
        'chat.approval.reject_too_long', 'ru', limit=MAX_DECISION_COMMENT_CHARS
    )
    assert usecase.calls == []


async def test_workspace_version_conflict_marks_review_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Конфликт версии на `/review` гасит действия и сохраняет карточку/форму."""
    usecase = _ResolveUseCase(error=VersionConflictError('Секция изменилась.', details={}))
    state, runs = _wire_workspace(monkeypatch, usecase, section='review')
    runs.pending = [_queue_item('p1')]
    await state.open_approval_reject('p1')

    await _drain(state.submit_approval_reject('p1'))

    assert runs.review_conflict == 'p1'
    assert state.notice_kind == 'error'
    assert runs.approval_reject_id == 'p1'
    assert runs.deciding is False


async def test_workspace_already_resolved_shows_honest_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """409 `already_resolved` показывается честно и не повторяет решение."""
    usecase = _ResolveUseCase(error=AlreadyResolvedError('Уже решено.', details={}))
    state, runs = _wire_workspace(monkeypatch, usecase, section='review')
    runs.pending = [_queue_item('p1')]
    await state.open_approval_reject('p1')

    await _drain(state.submit_approval_reject('p1'))

    assert len(usecase.calls) == 1
    assert runs.review_conflict == ''
    assert state.notice_kind == 'error'
    assert state.notice == translate_error('already_resolved', 'ru')
    assert runs.deciding is False


# --- Квитанция, история, решение ---------------------------------------------


def test_decision_history_view_exposes_edited_flag_and_reason() -> None:
    """История владельца показывает факт правки, текст правки и причину отказа."""
    edited = decision_history_view(
        _proposal(status=ProposalStatus.APPROVED),
        decision=Decision(
            decision_id='d1',
            proposal_id='p1',
            actor_id=_USER,
            decision='approve',
            edited_after_text='Мой текст',
            created_at=_NOW,
        ),
    )
    rejected = decision_history_view(
        _proposal(status=ProposalStatus.REJECTED),
        decision=Decision(
            decision_id='d2',
            proposal_id='p1',
            actor_id=_USER,
            decision='reject',
            comment='Не подтверждено',
            created_at=_NOW,
        ),
    )

    assert edited['edited_by_user'] == '1'
    assert edited['edited_after_text'] == 'Мой текст'
    assert edited['comment'] == ''
    assert rejected['edited_by_user'] == '0'
    assert rejected['comment'] == 'Не подтверждено'


def test_receipt_shows_reason_from_owner_scoped_notes() -> None:
    """Квитанция чата дополняется причиной отказа из решений владельца."""
    view = ChatView(locale='ru')
    view.run_id = 'run-1'
    view.decision_notes = {
        'p1': {'comment': ''},
        'p2': {'comment': 'Не подтверждено'},
    }
    view.apply(
        seq=0,
        kind=EventKind.APPROVAL_RESOLVED,
        payload={
            'proposal_ids': ['p1', 'p2'],
            'decisions': {'p1': 'approve', 'p2': 'reject'},
            'agent_id': 'assistant',
        },
    )

    receipt = next(item for item in view.timeline if item['kind'] == 'receipt')

    assert 'Не подтверждено' in receipt['detail']
    assert 'изменено пользователем' not in receipt['detail']
    assert receipt['tone'] == 'mixed'


def test_receipt_component_renders_detail() -> None:
    """Компонент квитанции показывает строку подробности, когда она есть."""
    markup = _markup(
        _approval_receipt(
            {
                'label': 'Решение: отклонено',
                'detail': 'причина: Не подтверждено',
                'tone': 'rejected',
                'receipt_id': 'r1:p1',
            }
        )
    )

    assert 'причина: Не подтверждено' in markup


def test_history_row_shows_edited_and_reject_reason() -> None:
    """Строка истории решений показывает правку пользователя и причину отказа."""
    item = decision_history_view(
        _proposal(status=ProposalStatus.REJECTED),
        decision=Decision(
            decision_id='d1',
            proposal_id='p1',
            actor_id=_USER,
            decision='reject',
            comment='Не подтверждено фактами',
            created_at=_NOW,
        ),
    )
    markup = _markup(_decision_row(item))

    assert 'workspace.history.reject_reason' in markup
    assert 'Не подтверждено фактами' in markup
    edited = {**item, 'edited_by_user': '1', 'edited_after_text': 'Мой текст'}
    assert 'workspace.history.edited_by_user' in _markup(_decision_row(edited))


def test_review_resolved_renders_reject_reason() -> None:
    """Экран «уже решено» показывает причину отказа."""
    markup = _markup(_review_resolved())

    assert 'workspace.review.decided_reason_label' in markup
    assert '"data-review-reason":"true"' in markup


async def test_chat_hydration_reads_owner_scoped_decision_notes() -> None:
    """После reload заметки квитанций читаются owner-scoped запросом по proposal_id."""
    state = _chat()
    decisions = {
        'p1': Decision(
            decision_id='d1',
            proposal_id='p1',
            actor_id=_USER,
            decision='approve',
            created_at=_NOW,
        ),
        'p2': Decision(
            decision_id='d2',
            proposal_id='p2',
            actor_id=_USER,
            decision='reject',
            comment='Причина',
            created_at=_NOW,
        ),
    }
    calls: list[dict[str, Any]] = []

    class _Query:
        async def execute(self, **kwargs: Any) -> dict[str, Decision]:
            calls.append(kwargs)
            return decisions

    container = SimpleNamespace(get_proposal_decisions_query=_Query())
    receipts = [
        {'receipt_id': 'run-1:p1', 'run_id': 'run-1', 'proposal_ids': 'p1'},
        {'receipt_id': 'run-1:p2', 'run_id': 'run-1', 'proposal_ids': 'p2'},
    ]

    notes = await state._load_decision_notes(container, user_id=_USER, receipts=receipts)

    assert calls == [{'proposal_ids': ('p1', 'p2'), 'actor_user_id': _USER}]
    assert notes['p1'] == {'comment': ''}
    assert notes['p2'] == {'comment': 'Причина'}
