# ty: ignore[invalid-argument-type]
"""`GET /api/v1/conversations/{id}/snapshot`: части снимка и DTO allow-list."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationForkView, ConversationRecord, ConversationState, MessageRecord
from src.application.conversations.read_models import ConversationSnapshot
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord

_NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)


def _snapshot(
    *,
    events: tuple[RunEventRecord, ...] = (),
    next_seq: int = -1,
    fork: ConversationForkView | None = None,
) -> ConversationSnapshot:
    """Снимок разговора с активным запуском и одним pending-предложением."""
    conversation = ConversationRecord(
        conversation_id='c-1',
        user_id='u-1',
        thread_id='thread-secret',
        title='Разговор',
        agent_id='assistant',
        created_at=_NOW,
        updated_at=_NOW,
    )
    message = MessageRecord(
        conversation_id='c-1',
        message_id='m-1',
        run_id='r-1',
        role='user',
        content='Привет',
        seq=1,
        created_at=_NOW,
    )
    run = RunRecord(
        run_id='r-1',
        conversation_id='c-1',
        thread_id='thread-secret',
        user_id='u-1',
        agent_id='assistant',
        status=RunStatus.RUNNING,
        resume_payload={'secret': 'x'},
        required_credentials=(),
        created_at=_NOW,
        updated_at=_NOW,
    )
    proposal = Proposal(
        proposal_id='p-1',
        run_id='r-1',
        conversation_id='c-1',
        user_id='u-1',
        profile_id='pf-1',
        section='summary',
        before_text='before',
        after_text='after',
        rationale='why',
        base_version=3,
        proposal_hash='hash',
        action_index=5,
        batch_id='batch',
        status=ProposalStatus.PENDING,
    )
    return ConversationSnapshot(
        conversation=conversation,
        messages=(message,),
        has_more_messages=True,
        next_before_seq=0,
        message_seq=12,
        active_run=run,
        latest_run=run,
        events=events,
        next_seq=next_seq,
        pending_proposals=(proposal,),
        queue_count=1,
        fork=fork,
    )


class _SnapshotReadModel:
    """Read-модель снимка с фиксированным ответом."""

    def __init__(self, snapshot: ConversationSnapshot | None) -> None:
        self._snapshot = snapshot

    async def read_snapshot(self, **_kwargs: object) -> ConversationSnapshot | None:
        return self._snapshot


class _StateReadModel:
    """Read-модель состояния с фиксированным ответом."""

    def __init__(self, state: ConversationState | None) -> None:
        self._state = state

    async def read_state(self, **_kwargs: object) -> ConversationState | None:
        return self._state


def _container(principal, snapshot: ConversationSnapshot | None) -> SimpleNamespace:
    """Контейнер с реальными state/snapshot запросами поверх fake-моделей."""
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        get_conversation_snapshot_query=GetConversationSnapshotQuery(read_model=_SnapshotReadModel(snapshot)),
        get_conversation_state_query=GetConversationStateQuery(read_model=_StateReadModel(_state())),
    )


def _state() -> ConversationState:
    return ConversationState(conversation_id='c-1', message_seq=1, updated_at=_NOW, deleted=False)


async def test_snapshot_returns_messages_runs_and_proposals(make_client, principal, auth_headers) -> None:
    """Снимок содержит историю, запуски и pending-предложения."""
    async with make_client(_container(principal, _snapshot())) as client:
        response = await client.get('/conversations/c-1/snapshot', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body['conversation']['conversation_id'] == 'c-1'
    assert body['messages'][0]['message_id'] == 'm-1'
    assert body['messages_page'] == {'limit': 50, 'has_more': True, 'next_before_seq': 0}
    assert body['active_run']['run_id'] == 'r-1'
    assert body['pending_proposals'][0]['proposal_id'] == 'p-1'
    assert body['queue_count'] == 1


async def test_snapshot_omits_thread_and_secrets(make_client, principal, auth_headers) -> None:
    """`thread_id`, `user_id` и `resume_payload` не отдаются."""
    async with make_client(_container(principal, _snapshot())) as client:
        response = await client.get('/conversations/c-1/snapshot', headers=auth_headers)

    text = response.text
    assert 'thread-secret' not in text
    assert 'resume_payload' not in text
    assert '"user_id"' not in text


async def test_snapshot_events_preserve_seq_gaps(make_client, principal, auth_headers) -> None:
    """Гэпы `seq` не ошибка: события отдаются как есть."""
    event = RunEventRecord(
        run_id='r-1',
        seq=5,
        event_id='e-5',
        kind=EventKind.MESSAGE_DELTA,
        payload={'text': 'x'},
    )
    async with make_client(_container(principal, _snapshot(events=(event,), next_seq=5))) as client:
        response = await client.get('/conversations/c-1/snapshot', headers=auth_headers)

    body = response.json()
    assert [item['seq'] for item in body['events']] == [5]
    assert body['next_seq'] == 5


@pytest.mark.parametrize(
    'params',
    [
        {'message_limit': '0'},
        {'message_limit': '201'},
        {'event_limit': '-1'},
        {'event_limit': '1001'},
        {'after_seq': '-2'},
    ],
)
async def test_snapshot_rejects_invalid_limits(make_client, principal, auth_headers, params: dict[str, str]) -> None:
    """Некорректная пагинация — 422 `invalid_command`."""
    async with make_client(_container(principal, _snapshot())) as client:
        response = await client.get('/conversations/c-1/snapshot', params=params, headers=auth_headers)

    assert response.status_code == 422
    assert response.json()['code'] == 'invalid_command'


@pytest.mark.parametrize('path', ['/me', '/conversations/c-1/snapshot'])
async def test_success_responses_are_no_store(make_client, principal, auth_headers, path: str) -> None:
    """Успешные ответы не кэшируются."""
    async with make_client(_container(principal, _snapshot())) as client:
        response = await client.get(path, headers=auth_headers)

    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'


async def test_error_responses_are_no_store(make_client, principal, auth_headers) -> None:
    """404 и 401 тоже не кэшируются."""
    async with make_client(_container(principal, None)) as client:
        missing = await client.get('/conversations/c-x/snapshot', headers=auth_headers)
        no_cookie_headers = {key: value for key, value in auth_headers.items() if key != 'cookie'}
        unauthenticated = await client.get('/conversations/c-1/snapshot', headers=no_cookie_headers)

    assert missing.status_code == 404
    assert missing.headers['cache-control'] == 'no-store'
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers['cache-control'] == 'no-store'


async def test_snapshot_serializes_fork_without_source_ids(make_client, principal, auth_headers) -> None:
    """Снимок отдаёт сводку ветки без идентификаторов исходного разговора и запуска."""
    fork = ConversationForkView(
        source_title='Исходный разговор',
        source_excerpt='Фрагмент ответа',
        message_count=4,
        created_at=_NOW,
    )
    async with make_client(_container(principal, _snapshot(fork=fork))) as client:
        response = await client.get('/conversations/c-1/snapshot', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body['fork'] == {
        'source_title': 'Исходный разговор',
        'source_excerpt': 'Фрагмент ответа',
        'message_count': 4,
        'created_at': '2026-12-10T10:00:00+00:00',
    }
    assert 'source_conversation_id' not in response.text
    assert 'source_run_id' not in response.text
