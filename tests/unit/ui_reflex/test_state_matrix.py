# ty: ignore[unknown-argument]
"""Матрица состояний экрана: статус запуска × соединение × pending-карточки.

Матрица проверяет каноническую проекцию `ChatView` и публикацию в `ChatState`
(`_sync`) без Reflex-рантайма, браузера и сети: каждый статус `RunStatus`
прогоняется через все `ConnectionStatus` и оба варианта наличия pending-карточек.
Инварианты — честный статус (`degraded` не становится успехом), отсутствие
дубля терминального исхода, скрытие Stop и баннера на паузе HITL с карточками,
недоступность отправки в `accepted` и независимость серверного статуса от
транспортного `reconnecting`/`detached`.
"""

from __future__ import annotations

import pytest

from src.application.events import EventKind, RunStatus
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.projection import RUN_STATUS_TONES, ChatView, run_status_label
from src.ui_reflex.projection.status import CONNECTION_STATUSES, ConnectionStatus

_RUN_ID = 'run-matrix'
_APPROVAL_CARD: dict[str, str] = {'proposal_id': 'p1', 'kind': 'mcp_tool'}
_OUTCOME_STATUSES = frozenset({RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.INTERRUPTED})
_TERMINAL_STATUSES = frozenset(
    {
        RunStatus.COMPLETED,
        RunStatus.DEGRADED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.INTERRUPTED,
    }
)
_STATUSES = tuple(RunStatus)
_CONNECTIONS = tuple(ConnectionStatus)


def _apply_status_flow(view: ChatView, status: RunStatus, *, pending: bool) -> None:
    """Провести канонический поток событий до заданного статуса."""
    seq = 0
    if pending:
        view.apply(
            seq=seq,
            kind=EventKind.APPROVAL_REQUESTED,
            payload={'proposal_ids': ['p1']},
            proposals={'p1': dict(_APPROVAL_CARD)},
        )
        seq += 1
    if status is RunStatus.ACCEPTED:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_ACCEPTED,
            payload={'status': RunStatus.ACCEPTED.value, 'agent_id': 'assistant'},
        )
    elif status is RunStatus.RUNNING:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_STATUS,
            payload={'status': RunStatus.RUNNING.value},
        )
    elif status is RunStatus.AWAITING_DECISION:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_TERMINAL,
            payload={
                'status': status.value,
                'interrupt_count': 1,
                'proposal_ids': ['p1'] if pending else [],
            },
        )
    elif status is RunStatus.COMPLETED:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_TERMINAL,
            payload={'status': status.value, 'final_text': 'Готово.'},
        )
    elif status is RunStatus.DEGRADED:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_TERMINAL,
            payload={
                'status': status.value,
                'degraded_reason': 'token_budget',
                'final_text': 'Готово частично.',
            },
        )
    elif status is RunStatus.FAILED:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_TERMINAL,
            payload={'status': status.value, 'error': {'code': 'provider_unavailable'}},
        )
    elif status is RunStatus.CANCELLED:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_TERMINAL,
            payload={'status': status.value},
        )
    else:
        view.apply(
            seq=seq,
            kind=EventKind.RUN_TERMINAL,
            payload={'status': status.value, 'error': {'code': 'lease_expired'}},
        )


def _state_for(
    status: RunStatus,
    connection: ConnectionStatus,
    *,
    pending: bool,
) -> tuple[ChatState, ChatView]:
    """Собрать проекцию и опубликовать её в состояние чата как это делает UI."""
    view = ChatView(locale='ru')
    view.start_turn('вопрос', run_id=_RUN_ID)
    _apply_status_flow(view, status, pending=pending)
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    state._sync(view)
    state.connection_status = connection.value
    return state, view


def _inline_status_items(state: ChatState) -> list[dict[str, str]]:
    """Все inline-строки терминального исхода в ленте."""
    return [item for item in state.timeline if item.get('kind') == 'status']


@pytest.mark.parametrize('status', _STATUSES, ids=lambda item: item.value)
@pytest.mark.parametrize('connection', _CONNECTIONS, ids=lambda item: item.value)
@pytest.mark.parametrize('pending', [False, True], ids=('no-cards', 'pending-cards'))
def test_status_matrix_invariants(
    status: RunStatus,
    connection: ConnectionStatus,
    pending: bool,
) -> None:
    """Все комбинации матрицы сохраняют серверный статус и его UI-контракт."""
    # Arrange / Act
    state, view = _state_for(status, connection, pending=pending)

    # Assert: транспорт не подменяет серверный статус, reconnect не даёт failed.
    assert {'connected', 'reconnecting', 'detached'} == CONNECTION_STATUSES
    assert state.connection_status == connection.value
    assert state.status == status.value
    assert view.status == status.value
    assert run_status_label(state.status) == run_status_label(status)
    assert view.is_stopped is (status in _TERMINAL_STATUSES or status is RunStatus.AWAITING_DECISION)
    assert state.notice_kind in {'info', 'error', 'success'}

    # Assert: pending-карточки остаются только на паузе и активных статусах;
    # терминальный исход их снимает, чтобы не оставалось кликабельных кнопок.
    if status in _TERMINAL_STATUSES:
        assert state.approvals == []
    elif pending:
        assert [item['proposal_id'] for item in state.approvals] == ['p1']
    else:
        assert state.approvals == []

    # Assert: degraded — не success/completed; успех и деградация различаются текстом и тоном.
    if status is RunStatus.DEGRADED:
        assert state.status != RunStatus.COMPLETED.value
        assert state.notice_kind == 'info'
        assert state.notice
        assert state.notice_visible is True
        assert RUN_STATUS_TONES[state.status] == RUN_STATUS_TONES[RunStatus.DEGRADED.value]
        assert RUN_STATUS_TONES[state.status] != RUN_STATUS_TONES[RunStatus.COMPLETED.value]
        assert run_status_label(state.status) != run_status_label(RunStatus.COMPLETED)

    # Assert: failed/cancelled/interrupted дают ровно один inline-исход и без дубля-баннера.
    inline = _inline_status_items(state)
    if status in _OUTCOME_STATUSES:
        assert len(inline) == 1
        assert inline[0]['status'] == status.value
        assert inline[0]['run_id'] == _RUN_ID
        assert state.notice_visible is False
    else:
        assert inline == []

    # Assert: awaiting_decision с pending-карточками скрывает дублирующий баннер и Stop.
    if status is RunStatus.AWAITING_DECISION:
        assert state.notice_visible is (not pending)
        assert state.shows_stop_control is False
        assert state.can_queue is True
    elif status is RunStatus.RUNNING:
        assert state.shows_stop_control is True
        assert state.can_queue is True
    elif status is RunStatus.ACCEPTED:
        assert state.shows_stop_control is True
        assert state.can_queue is False
    else:
        assert state.shows_stop_control is False
        assert state.can_queue is False

    # Assert: пустой черновик не отправляется, а accepted запрещает отправку и с текстом.
    assert state.can_submit_draft is False
    if status is RunStatus.ACCEPTED:
        state.draft = 'новый ход'
        assert state.can_submit_draft is False
        assert state.shows_stop_control is True
