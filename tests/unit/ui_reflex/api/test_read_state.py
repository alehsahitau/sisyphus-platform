# mypy: disable-error-code="no-untyped-def,arg-type"
"""`GET /api/v1/conversations/{id}/state`: контракт W6 и единый 404."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.conversations.dto import ConversationState, RunRef
from src.application.conversations.state import GetConversationStateQuery
from src.application.events import RunStatus


class _ReadModel:
    """Read-модель состояния с фиксированным ответом."""

    def __init__(self, state: ConversationState | None) -> None:
        self._state = state

    async def read_state(self, *, conversation_id: str, actor_user_id: str) -> ConversationState | None:
        return self._state


def _state(**overrides: object) -> ConversationState:
    base = {
        'conversation_id': 'c-1',
        'message_seq': 12,
        'updated_at': datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        'deleted': False,
        'active_run': RunRef(run_id='r-1', status=RunStatus.AWAITING_DECISION),
        'latest_run': RunRef(run_id='r-1', status=RunStatus.AWAITING_DECISION),
        'pending_proposal_ids': ('p-1', 'p-2'),
        'queue_count': 1,
    }
    base.update(overrides)
    return ConversationState(**base)


def _container(principal, state: ConversationState | None) -> SimpleNamespace:
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        get_conversation_state_query=GetConversationStateQuery(read_model=_ReadModel(state)),
    )


async def test_state_shape_matches_w6_contract(make_client, principal, auth_headers) -> None:
    """Все поля контракта W6 присутствуют и сериализуются строками."""
    async with make_client(_container(principal, _state())) as client:
        response = await client.get('/conversations/c-1/state', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body == {
        'ok': True,
        'conversation_id': 'c-1',
        'message_seq': 12,
        'updated_at': '2026-12-10T10:00:00+00:00',
        'deleted': False,
        'active_run': {'run_id': 'r-1', 'status': 'awaiting_decision', 'last_seq': -1},
        'latest_run': {'run_id': 'r-1', 'status': 'awaiting_decision', 'last_seq': -1},
        'pending_proposal_ids': ['p-1', 'p-2'],
        'queue_count': 1,
    }


async def test_state_active_run_includes_awaiting_decision(make_client, principal, auth_headers) -> None:
    """`awaiting_decision` входит в `active_run`."""
    async with make_client(_container(principal, _state())) as client:
        response = await client.get('/conversations/c-1/state', headers=auth_headers)

    assert response.json()['active_run']['status'] == 'awaiting_decision'


async def test_state_latest_run_present_without_active(make_client, principal, auth_headers) -> None:
    """После терминала `active_run` пуст, но `latest_run` заполнен."""
    state = _state(active_run=None, latest_run=RunRef(run_id='r-9', status=RunStatus.COMPLETED))

    async with make_client(_container(principal, state)) as client:
        response = await client.get('/conversations/c-1/state', headers=auth_headers)

    body = response.json()
    assert body['active_run'] is None
    assert body['latest_run'] == {'run_id': 'r-9', 'status': 'completed', 'last_seq': -1}


async def test_state_pending_ids_and_queue_count(make_client, principal, auth_headers) -> None:
    """Pending-предложения и очередь отдаются значениями read-модели."""
    async with make_client(_container(principal, _state())) as client:
        response = await client.get('/conversations/c-1/state', headers=auth_headers)

    body = response.json()
    assert body['pending_proposal_ids'] == ['p-1', 'p-2']
    assert body['queue_count'] == 1


async def test_state_tombstone_is_404_like_unknown(make_client, principal, auth_headers) -> None:
    """Tombstone/чужой/неизвестный разговор — единый 404 без деталей."""
    async with make_client(_container(principal, None)) as client:
        response = await client.get('/conversations/c-missing/state', headers=auth_headers)

    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_state_refusal_logs_identifiers(make_client, principal, auth_headers) -> None:
    """WARNING отказа несёт `code`, `user_id` и `conversation_id`, но не текст."""
    buf, _ = _capture_json_logs()

    async with make_client(_container(principal, None)) as client:
        await client.get('/conversations/c-missing/state', headers=auth_headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']

    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'not_found'
    assert records[0]['http_status'] == 404
    assert records[0]['user_id'] == 'u-1'
    assert records[0]['conversation_id'] == 'c-missing'
    assert 'alice' not in buf.getvalue()
