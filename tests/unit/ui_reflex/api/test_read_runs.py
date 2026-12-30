"""`GET /api/v1/runs*`: allow-list полей, ACL и журнал событий."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tests.support.storage import InMemoryRunEventStore, InMemoryRunRepository
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.runs.queries import GetRunQuery, GetRunSnapshotQuery, ListRunsQuery

_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


async def _runs() -> tuple[InMemoryRunRepository, InMemoryRunEventStore]:
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    await runs.create(
        RunRecord(
            run_id='run-own',
            conversation_id='c-1',
            thread_id='thread-secret',
            user_id='u-1',
            agent_id='assistant',
            status=RunStatus.COMPLETED,
            resume_payload={'secret': 'x'},
            leased_by='worker-secret',
            attempt=2,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    await runs.create(
        RunRecord(
            run_id='run-foreign',
            conversation_id='c-2',
            thread_id='c-2',
            user_id='u-2',
            agent_id='assistant',
            status=RunStatus.COMPLETED,
            created_at=_NOW,
        )
    )
    return runs, events


def _container(principal, runs: InMemoryRunRepository, events: InMemoryRunEventStore) -> SimpleNamespace:
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        list_runs_query=ListRunsQuery(runs=runs),
        get_run_query=GetRunQuery(runs=runs),
        get_run_snapshot_query=GetRunSnapshotQuery(runs=runs),
    )


async def test_run_dto_allow_list(make_client, principal, auth_headers) -> None:
    """Run-объект отдаёт allow-list и не раскрывает служебные поля."""
    runs, events = await _runs()

    async with make_client(_container(principal, runs, events)) as client:
        response = await client.get('/runs/run-own', headers=auth_headers)

    assert response.status_code == 200
    run = response.json()['run']
    assert run['run_id'] == 'run-own'
    assert run['status'] == 'completed'
    assert run['required_credentials'] == []
    for forbidden in ('thread_id', 'user_id', 'resume_payload', 'leased_by', 'attempt', 'idempotency_key'):
        assert forbidden not in run


async def test_runs_list_is_bounded(make_client, principal, auth_headers) -> None:
    """Список запусков отдаёт только запуски principal."""
    runs, events = await _runs()

    async with make_client(_container(principal, runs, events)) as client:
        response = await client.get('/runs', headers=auth_headers)

    body = response.json()
    assert [item['run_id'] for item in body['runs']] == ['run-own']


@pytest.mark.parametrize('run_id', ['run-foreign', 'run-missing'])
async def test_run_foreign_and_unknown_are_404(make_client, principal, auth_headers, run_id: str) -> None:
    """Чужой и неизвестный run неразличимы: единый 404."""
    runs, events = await _runs()

    async with make_client(_container(principal, runs, events)) as client:
        response = await client.get(f'/runs/{run_id}', headers=auth_headers)

    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'


async def test_run_events_returns_envelope_and_next_seq(make_client, principal, auth_headers) -> None:
    """Журнал отдаётся полями `EventEnvelope` и курсором `next_seq`."""
    runs, events = await _runs()
    await events.append(
        [
            RunEventRecord(
                run_id='run-own',
                seq=0,
                event_id='e-0',
                kind=EventKind.RUN_ACCEPTED,
                payload={'status': 'accepted'},
            )
        ]
    )

    async with make_client(_container(principal, runs, events)) as client:
        response = await client.get('/runs/run-own/events', headers=auth_headers)

    body = response.json()
    assert body['ok'] is True
    assert body['run_id'] == 'run-own'
    assert body['events'][0] == {
        'schema_version': 1,
        'event_id': 'e-0',
        'run_id': 'run-own',
        'conversation_id': 'c-1',
        'seq': 0,
        'kind': 'run.accepted',
        'payload': {'status': 'accepted'},
    }
    assert body['next_seq'] == 0


async def test_run_events_gap_is_not_an_error(make_client, principal, auth_headers) -> None:
    """Пропуск `seq` — штатный контракт, а не ошибка."""
    runs, events = await _runs()
    await events.append(
        [
            RunEventRecord(run_id='run-own', seq=0, event_id='e-0', kind=EventKind.RUN_ACCEPTED, payload={}),
            RunEventRecord(
                run_id='run-own', seq=5, event_id='e-5', kind=EventKind.MESSAGE_DELTA, payload={'text': 'x'}
            ),
        ]
    )

    async with make_client(_container(principal, runs, events)) as client:
        response = await client.get('/runs/run-own/events', headers=auth_headers)

    body = response.json()
    assert [item['seq'] for item in body['events']] == [0, 5]
    assert body['next_seq'] == 5


async def test_run_events_foreign_run_is_404(make_client, principal, auth_headers) -> None:
    """Чужой и отсутствующий запуски в `/events` дают побайтово равный 404 без `params`."""
    runs, events = await _runs()

    async with make_client(_container(principal, runs, events)) as client:
        foreign = await client.get('/runs/run-foreign/events', headers=auth_headers)
        missing = await client.get('/runs/run-missing/events', headers=auth_headers)

    assert foreign.status_code == missing.status_code == 404
    assert foreign.content == missing.content
    assert foreign.json() == missing.json()
    assert foreign.json()['code'] == 'not_found'
    assert 'params' not in foreign.json()


async def test_run_events_refusal_logs_run_id(make_client, principal, auth_headers) -> None:
    """WARNING отказа журнала несёт `run_id` и `user_id`."""
    buf, _ = _capture_json_logs()
    runs, events = await _runs()

    async with make_client(_container(principal, runs, events)) as client:
        await client.get('/runs/run-missing/events', headers=auth_headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']

    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'not_found'
    assert records[0]['user_id'] == 'u-1'
    assert records[0]['run_id'] == 'run-missing'
