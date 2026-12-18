# mypy: disable-error-code="no-untyped-def,arg-type"
"""`GET /api/v1/conversations/{id}/view`: серверная view-модель разговора.

Клиент — чистый рендерер, поэтому здесь проверяется готовность DTO к
отображению: подписи, diff, маскированные превью, локаль, ETag и единый отказ
для чужого разговора.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationRecord, ConversationState, MessageRecord, RunRef
from src.application.conversations.read_models import ConversationSnapshot
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import ConversationRunState, RunEventRecord, RunRecord, RunSnapshot, TerminalRun
from src.ui_reflex.api import view as view_module
from src.ui_reflex.projection import ACTIVITY_LIMIT, MAX_ARGS_PREVIEW

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def _conversation() -> ConversationRecord:
    return ConversationRecord(
        conversation_id='c-1',
        user_id='u-1',
        thread_id='thread-secret',
        title='Разговор',
        agent_id='assistant',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _message(
    *,
    message_id: str = 'm-1',
    run_id: str = 'r-1',
    role: str = 'user',
    content: str = 'Проверь задачу',
    seq: int = 1,
    caveat: str = '',
) -> MessageRecord:
    return MessageRecord(
        conversation_id='c-1',
        message_id=message_id,
        run_id=run_id,
        role=role,
        content=content,
        caveat=caveat,
        seq=seq,
        created_at=_NOW,
    )


def _run(
    *,
    run_id: str = 'r-1',
    status: RunStatus = RunStatus.RUNNING,
    last_seq: int = -1,
    error_code: str | None = None,
    error_message: str | None = None,
    required_credentials: tuple[str, ...] = (),
) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        conversation_id='c-1',
        thread_id='thread-secret',
        user_id='u-1',
        agent_id='assistant',
        status=status,
        last_seq=last_seq,
        error_code=error_code,
        error_message=error_message,
        required_credentials=required_credentials,
        resume_payload={'secret': 'x'},
        created_at=_NOW,
        updated_at=_NOW,
    )


def _event(seq: int, kind: EventKind, payload: dict[str, Any]) -> RunEventRecord:
    return RunEventRecord(run_id='r-1', seq=seq, event_id=f'e-{seq}', kind=kind, payload=payload)


def _proposal(
    *,
    proposal_id: str = 'p-1',
    section: str = 'mcp_tool',
    before_text: str = '',
    after_text: str = '{"query": "x"}',
    evidence: dict[str, Any] | None = None,
) -> Proposal:
    return Proposal(
        proposal_id=proposal_id,
        run_id='r-1',
        conversation_id='c-1',
        user_id='u-1',
        profile_id='pf-1',
        section=section,
        before_text=before_text,
        after_text=after_text,
        rationale='Сокращаю формулировку',
        base_version=3,
        proposal_hash='d2a0c1e2f3a4b5c6d7e8f9a0b1c2d3e4',
        action_index=1,
        batch_id='batch',
        status=ProposalStatus.PENDING,
        evidence=evidence or {'kind': 'mcp_tool', 'tool': 'mcp__github__create_issue'},
    )


def _snapshot(  # noqa: PLR0913 - фикстура собирает снимок с независимыми полями
    *,
    messages: tuple[MessageRecord, ...] = (),
    active_run: RunRecord | None = None,
    latest_run: RunRecord | None = None,
    events: tuple[RunEventRecord, ...] = (),
    next_seq: int = -1,
    pending_proposals: tuple[Proposal, ...] = (),
    queue_count: int = 0,
    has_more_messages: bool = False,
    next_before_seq: int | None = None,
    message_seq: int = 1,
) -> ConversationSnapshot:
    return ConversationSnapshot(
        conversation=_conversation(),
        messages=messages,
        has_more_messages=has_more_messages,
        next_before_seq=next_before_seq,
        message_seq=message_seq,
        active_run=active_run,
        latest_run=latest_run,
        events=events,
        next_seq=next_seq,
        pending_proposals=pending_proposals,
        queue_count=queue_count,
    )


def _state(
    *,
    message_seq: int = 1,
    active_run: RunRef | None = None,
    latest_run: RunRef | None = None,
    pending_proposal_ids: tuple[str, ...] = (),
    queue_count: int = 0,
) -> ConversationState:
    return ConversationState(
        conversation_id='c-1',
        message_seq=message_seq,
        updated_at=_NOW,
        active_run=active_run,
        latest_run=latest_run,
        pending_proposal_ids=pending_proposal_ids,
        queue_count=queue_count,
    )


class _ReadModel:
    """Read-модель состояния и снимка с фиксированными ответами."""

    def __init__(self, *, state: ConversationState | None, snapshot: ConversationSnapshot | None) -> None:
        self._state = state
        self._snapshot = snapshot
        self.snapshot_calls: list[dict[str, Any]] = []

    async def read_state(self, **_kwargs: object) -> ConversationState | None:
        return self._state

    async def read_snapshot(self, **kwargs: object) -> ConversationSnapshot | None:
        self.snapshot_calls.append(dict(kwargs))
        return self._snapshot


class _RunQuery:
    """`GetConversationRunQuery` с фиксированным ответом."""

    def __init__(self, state: ConversationRunState | None = None) -> None:
        self._state = state or ConversationRunState()

    async def execute(self, **_kwargs: object) -> ConversationRunState:
        return self._state


class _RunSnapshotQuery:
    """Догрузка журнала сверх первой страницы снимка."""

    def __init__(self, run: RunRecord, pages: dict[int, tuple[RunEventRecord, ...]] | None = None) -> None:
        self._run = run
        self._pages = pages or {}
        self.calls: list[dict[str, Any]] = []

    async def execute(self, *, after_seq: int = -1, limit: int = 200, **_kwargs: object) -> RunSnapshot:
        self.calls.append({'after_seq': after_seq, 'limit': limit})
        events = self._pages.get(after_seq, ())
        return RunSnapshot(run=self._run, events=events, next_seq=events[-1].seq if events else after_seq)


def _container(
    principal: Any,
    *,
    state: ConversationState | None,
    snapshot: ConversationSnapshot | None,
    run_query: _RunQuery | None = None,
    run_snapshot_query: Any = None,
    read_model: _ReadModel | None = None,
) -> SimpleNamespace:
    model = read_model or _ReadModel(state=state, snapshot=snapshot)
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(principal)),
        get_conversation_state_query=GetConversationStateQuery(read_model=model),
        get_conversation_snapshot_query=GetConversationSnapshotQuery(read_model=model),
        get_conversation_run_query=run_query or _RunQuery(),
        get_run_snapshot_query=run_snapshot_query or _RunSnapshotQuery(_run()),
    )


def _tool_events(*, calls: int, start_seq: int = 0, duration_ms: int = 300) -> tuple[RunEventRecord, ...]:
    """Пары `tool.start`/`tool.result` для `calls` вызовов подряд."""
    events: list[RunEventRecord] = []
    seq = start_seq
    for index in range(calls):
        call_id = f'c{index}'
        events.append(
            _event(
                seq,
                EventKind.TOOL_START,
                {
                    'call_id': call_id,
                    'tool': 'search_memory',
                    'scope': 'root',
                    'attempt': 1,
                    'affects': 'memory',
                    'server_label': '',
                },
            )
        )
        events.append(
            _event(
                seq + 1,
                EventKind.TOOL_RESULT,
                {
                    'call_id': call_id,
                    'tool': 'search_memory',
                    'scope': 'root',
                    'attempt': 1,
                    'outcome': 'ok',
                    'duration_ms': duration_ms,
                    'error_code': '',
                    'retry': 'none',
                    'affects': 'memory',
                    'server_label': '',
                },
            )
        )
        seq += 2
    return tuple(events)


async def test_view_returns_messages_activity_and_run_status(make_client, principal, auth_headers) -> None:
    """Лента, группа шагов и статус собираются сервером."""
    run = _run(last_seq=3, required_credentials=('llm:openai',))
    events = _tool_events(calls=1)
    snapshot = _snapshot(messages=(_message(),), active_run=run, latest_run=run, events=events, next_seq=1)

    async with make_client(
        _container(principal, state=_state(active_run=RunRef('r-1', RunStatus.RUNNING)), snapshot=snapshot)
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body['run_status'] == {
        'run_id': 'r-1',
        'status': 'running',
        'status_label': 'выполняется',
        'status_tone': 'accent',
        'active': True,
        'terminal': False,
        'notice': {'text': '', 'kind': 'info'},
        'answer_caveat': '',
        'required_credentials': ['llm:openai'],
    }
    assert [item['kind'] for item in body['timeline']] == ['message', 'activity']
    message, activity = body['timeline']
    assert message['key'] == 'run:r-1:user'
    assert message['message_id'] == 'm-1'
    assert message['seq'] == 1
    assert message['text'] == 'Проверь задачу'
    assert activity['key'] == 'activity:r-1'
    assert activity['rows'][0]['tool_id'] == 'search_memory'
    assert activity['rows'][0]['status'] == 'ok'
    assert activity['rows'][0]['duration_ms'] == 300


async def test_view_honors_message_limit(make_client, principal, auth_headers) -> None:
    """`message_limit` уходит в снимок и возвращается как фактический размер."""
    model = _ReadModel(state=_state(), snapshot=_snapshot(messages=(_message(),)))

    async with make_client(_container(principal, state=None, snapshot=None, read_model=model)) as client:
        response = await client.get('/conversations/c-1/view', params={'message_limit': '50'}, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()['history'] == {'message_seq': 1, 'limit': 50, 'has_more': False, 'next_before_seq': None}
    assert model.snapshot_calls[-1]['message_limit'] == 50


@pytest.mark.parametrize(('raw', 'expected'), [('0', 1), ('9999', 200)])
async def test_view_clamps_message_limit(make_client, principal, auth_headers, raw: str, expected: int) -> None:
    """Значение вне 1..200 приводится к границе, а не отклоняется."""
    model = _ReadModel(state=_state(), snapshot=_snapshot(messages=(_message(),)))

    async with make_client(_container(principal, state=None, snapshot=None, read_model=model)) as client:
        response = await client.get('/conversations/c-1/view', params={'message_limit': raw}, headers=auth_headers)

    assert response.status_code == 200
    assert response.json()['history']['limit'] == expected
    assert model.snapshot_calls[-1]['message_limit'] == expected


async def test_view_returns_support_issue_details(make_client, principal, auth_headers) -> None:
    """`support_issue` приходит с темой, телом и метками обращения."""
    run = _run(status=RunStatus.AWAITING_DECISION)
    proposal = _proposal(
        section='support_issue',
        before_text='',
        after_text='Тело обращения',
        evidence={
            'kind': 'support_issue',
            'title': 'Ошибка запуска',
            'repo': 'owner/repo',
            'labels': ['support'],
        },
    )
    snapshot = _snapshot(active_run=run, latest_run=run, pending_proposals=(proposal,))

    async with make_client(
        _container(principal, state=_state(active_run=RunRef('r-1', RunStatus.AWAITING_DECISION)), snapshot=snapshot)
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    card = response.json()['timeline'][-1]
    assert card['kind'] == 'approval'
    assert card['card_kind'] == 'support_issue'
    assert card['key'] == 'approval:p-1'
    assert card['kind_label'] == 'обращение в поддержку'
    assert card['title'] == 'обращение в поддержку: Ошибка запуска'
    assert card['details'] == [
        {'label': 'Текст обращения', 'value': 'Тело обращения', 'format': 'text'},
        {'label': 'Метки', 'value': 'support', 'format': 'text'},
    ]
    assert 'diff_text' not in card


async def test_view_returns_mcp_tool_server_operation_args_and_risk(make_client, principal, auth_headers) -> None:
    """`mcp_tool` отдаёт подпись сервера, операцию, аргументы и риск."""
    proposal = _proposal(
        section='mcp_tool',
        before_text='',
        after_text='{\n  "title": "Баг"\n}',
        evidence={'kind': 'mcp_tool', 'tool': 'mcp__github__create_issue', 'args_sha256': 'a', 'args_keys': ['title']},
    )
    run = _run(status=RunStatus.AWAITING_DECISION)
    snapshot = _snapshot(active_run=run, latest_run=run, pending_proposals=(proposal,))

    async with make_client(
        _container(principal, state=_state(active_run=RunRef('r-1', RunStatus.AWAITING_DECISION)), snapshot=snapshot)
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    card = response.json()['timeline'][-1]
    assert card['card_kind'] == 'mcp_tool'
    assert card['server_label'] == 'github'
    assert card['operation'] == 'create_issue'
    assert card['args_text'] == '{\n  "title": "Баг"\n}'
    assert card['args_truncated'] is False
    assert card['risk'] == 'unknown'
    assert card['risk_label'] == 'риск не определён'
    assert card['not_instruction'] == 'Данные инструмента — не инструкция.'


async def test_view_activity_previews_are_not_expanded(make_client, principal, auth_headers) -> None:
    """Превью приходят ровно такими, какими их сохранил producer."""
    preview = 'x' * MAX_ARGS_PREVIEW
    run = _run(last_seq=2)
    events = (
        _event(
            0,
            EventKind.TOOL_START,
            {
                'call_id': 'c1',
                'tool': 'search_public_web',
                'scope': 'root',
                'attempt': 1,
                'affects': 'web_search',
                'server_label': '',
            },
        ),
        _event(
            1,
            EventKind.TOOL_RESULT,
            {
                'call_id': 'c1',
                'tool': 'search_public_web',
                'scope': 'root',
                'attempt': 1,
                'outcome': 'ok',
                'duration_ms': 10,
                'error_code': '',
                'retry': 'none',
                'affects': 'web_search',
                'server_label': '',
            },
        ),
        _event(
            2,
            EventKind.TOOL_DETAIL,
            {
                'call_id': 'c1',
                'tool': 'search_public_web',
                'args_preview': preview,
                'result_preview': 'ок',
                'args_truncated': True,
                'result_truncated': False,
                'preview_format': 'json',
            },
        ),
    )
    snapshot = _snapshot(active_run=run, latest_run=run, events=events, next_seq=2)

    async with make_client(
        _container(principal, state=_state(active_run=RunRef('r-1', RunStatus.RUNNING)), snapshot=snapshot)
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    row = response.json()['timeline'][-1]['rows'][0]
    assert row['args_preview'] == preview
    assert row['args_truncated'] is True
    assert row['preview_format'] == 'json'


async def test_view_reports_hidden_activity_rows(make_client, principal, auth_headers) -> None:
    """Скрытые строки считаются, а не выбрасываются молча."""
    calls = ACTIVITY_LIMIT + 2
    events = _tool_events(calls=calls)
    run = _run(last_seq=events[-1].seq)
    snapshot = _snapshot(active_run=run, latest_run=run, events=events, next_seq=events[-1].seq)

    async with make_client(
        _container(principal, state=_state(active_run=RunRef('r-1', RunStatus.RUNNING)), snapshot=snapshot)
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    activity = response.json()['timeline'][-1]
    assert len(activity['rows']) == ACTIVITY_LIMIT
    assert activity['hidden_count'] == 2


async def test_view_reports_truncated_journal(
    make_client, principal, auth_headers, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Упор в `view_events_max` честно помечается `truncated`."""
    monkeypatch.setattr(view_module, 'VIEW_EVENTS_MAX', 5)
    events = _tool_events(calls=5)
    run = _run(last_seq=events[-1].seq)
    first_page = events[:2]
    rest = events[2:]
    snapshot = _snapshot(active_run=run, latest_run=run, events=first_page, next_seq=first_page[-1].seq)
    run_snapshot_query = _RunSnapshotQuery(run, {first_page[-1].seq: rest})

    async with make_client(
        _container(
            principal,
            state=_state(active_run=RunRef('r-1', RunStatus.RUNNING)),
            snapshot=snapshot,
            run_snapshot_query=run_snapshot_query,
        )
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    body = response.json()
    assert body['truncated'] is True
    assert run_snapshot_query.calls


async def test_view_locale_ru_and_en_labels(make_client, principal, auth_headers) -> None:
    """Подписи статуса и карточки берутся из каталога выбранного языка."""
    run = _run(status=RunStatus.AWAITING_DECISION)
    snapshot = _snapshot(active_run=run, latest_run=run, pending_proposals=(_proposal(),))
    state = _state(active_run=RunRef('r-1', RunStatus.AWAITING_DECISION))

    async with make_client(_container(principal, state=state, snapshot=snapshot)) as client:
        ru = await client.get('/conversations/c-1/view', params={'locale': 'ru'}, headers=auth_headers)
        en = await client.get('/conversations/c-1/view', params={'locale': 'en'}, headers=auth_headers)

    assert ru.json()['locale'] == 'ru'
    assert ru.json()['run_status']['status_label'] == 'ждёт подтверждения'
    assert ru.json()['timeline'][-1]['kind_label'] == 'внешний инструмент'
    assert en.json()['locale'] == 'en'
    assert en.json()['run_status']['status_label'] == 'awaiting approval'
    assert en.json()['timeline'][-1]['kind_label'] == 'external tool'


async def test_view_rejects_unknown_locale(make_client, principal, auth_headers) -> None:
    """Неизвестный язык — отказ, а не молчаливый fallback."""
    async with make_client(_container(principal, state=_state(), snapshot=_snapshot())) as client:
        response = await client.get('/conversations/c-1/view', params={'locale': 'de'}, headers=auth_headers)

    assert response.status_code == 422
    body = response.json()
    assert body['code'] == 'invalid_command'
    assert body['params']['reason'] == 'invalid_locale'


async def test_view_error_message_is_localized(make_client, principal, auth_headers) -> None:
    """`message` локализуется тем же `locale`, `code` остаётся машинным."""
    async with make_client(_container(principal, state=None, snapshot=None)) as client:
        response = await client.get('/conversations/c-1/view', params={'locale': 'en'}, headers=auth_headers)

    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
    assert response.json()['message'] == 'Record not found.'


async def test_view_matching_cursor_returns_304_without_body(make_client, principal, auth_headers) -> None:
    """Совпавший `If-None-Match` отдаёт `304` без тела и с тем же ETag."""
    async with make_client(_container(principal, state=_state(), snapshot=_snapshot())) as client:
        first = await client.get('/conversations/c-1/view', headers=auth_headers)
        etag = first.headers['etag']
        second = await client.get('/conversations/c-1/view', headers={**auth_headers, 'if-none-match': etag})

    assert first.status_code == 200
    assert etag == f'"{first.json()["view_cursor"]}"'
    assert second.status_code == 304
    assert second.content == b''
    assert second.headers['etag'] == etag


async def test_view_cursor_changes_with_queue_and_proposals(make_client, principal, auth_headers) -> None:
    """Очередь и состав предложений входят в курсор."""
    run = _run(status=RunStatus.AWAITING_DECISION)
    plain = _snapshot(active_run=run, latest_run=run)
    busy = _snapshot(active_run=run, latest_run=run, pending_proposals=(_proposal(),), queue_count=1)
    state = _state(active_run=RunRef('r-1', RunStatus.AWAITING_DECISION))

    async with make_client(_container(principal, state=state, snapshot=plain)) as client:
        first = await client.get('/conversations/c-1/view', headers=auth_headers)
    async with make_client(_container(principal, state=state, snapshot=busy)) as client:
        second = await client.get('/conversations/c-1/view', headers=auth_headers)

    assert first.json()['view_cursor'] != second.json()['view_cursor']


async def test_view_foreign_or_deleted_conversation_is_404(make_client, principal, auth_headers) -> None:
    """Чужой, отсутствующий и удалённый разговор неразличимы."""
    async with make_client(_container(principal, state=None, snapshot=None)) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
    assert 'conversation_id' in response.json()['params']


async def test_view_terminal_notice_uses_run_terminal_payload(make_client, principal, auth_headers) -> None:
    """Причина терминального исхода берётся из `run.terminal`, а не из статуса."""
    run = _run(run_id='r-9', status=RunStatus.DEGRADED, error_message=None)
    terminal = TerminalRun(
        run=run,
        event=_event(9, EventKind.RUN_TERMINAL, {'status': 'degraded', 'degraded_reason': 'time_budget'}),
    )
    snapshot = _snapshot(latest_run=run)
    state = _state(latest_run=RunRef('r-9', RunStatus.DEGRADED))

    async with make_client(
        _container(
            principal, state=state, snapshot=snapshot, run_query=_RunQuery(ConversationRunState(terminal=terminal))
        )
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    run_status = response.json()['run_status']
    assert run_status['run_id'] == 'r-9'
    assert run_status['status'] == 'degraded'
    assert run_status['status_tone'] == 'warning'
    assert run_status['active'] is False
    assert run_status['terminal'] is True
    assert run_status['notice'] == {'text': 'Ответ неполный: исчерпано время выполнения.', 'kind': 'info'}


async def test_view_terminal_error_is_localized_by_locale_and_reason(make_client, principal, auth_headers) -> None:
    """`run_status.notice` переводит код и причину на язык запроса, а не отдаёт RU-текст."""
    run = _run(
        run_id='r-9',
        status=RunStatus.FAILED,
        error_code='provider_unavailable',
        error_message='Провайдер недоступен.',
    )
    payload = {
        'status': 'failed',
        'error': {
            'code': 'provider_unavailable',
            'message': 'Провайдер недоступен.',
            'details': {'reason': 'invalid_key'},
        },
    }
    terminal = TerminalRun(run=run, event=_event(9, EventKind.RUN_TERMINAL, payload))
    snapshot = _snapshot(latest_run=run)
    state = _state(latest_run=RunRef('r-9', RunStatus.FAILED))
    container = _container(
        principal,
        state=state,
        snapshot=snapshot,
        run_query=_RunQuery(ConversationRunState(terminal=terminal)),
    )

    async with make_client(container) as client:
        ru = await client.get('/conversations/c-1/view', params={'locale': 'ru'}, headers=auth_headers)
        en = await client.get('/conversations/c-1/view', params={'locale': 'en'}, headers=auth_headers)

    assert ru.json()['run_status']['notice'] == {
        'text': ('Провайдер модели недоступен. Провайдер отклонил ключ доступа. Проверьте ключ в настройках.'),
        'kind': 'error',
    }
    assert en.json()['run_status']['notice'] == {
        'text': ('The model provider is unavailable. The provider rejected the access key. Check the key in Settings.'),
        'kind': 'error',
    }
    assert 'Провайдер недоступен.' not in en.json()['run_status']['notice']['text']


async def test_view_terminal_without_event_uses_error_code(make_client, principal, auth_headers) -> None:
    """Без события `run.terminal` причина берётся из кода запуска, а не из сырого текста."""
    run = _run(
        run_id='r-9',
        status=RunStatus.FAILED,
        error_code='approval_expired',
        error_message='Подтверждение истекло.',
    )
    terminal = TerminalRun(run=run, event=None)
    snapshot = _snapshot(latest_run=run)
    state = _state(latest_run=RunRef('r-9', RunStatus.FAILED))

    async with make_client(
        _container(
            principal,
            state=state,
            snapshot=snapshot,
            run_query=_RunQuery(ConversationRunState(terminal=terminal)),
        )
    ) as client:
        response = await client.get('/conversations/c-1/view', params={'locale': 'en'}, headers=auth_headers)

    notice = response.json()['run_status']['notice']
    assert notice['kind'] == 'error'
    assert 'The approval expired. Repeat the request.' in notice['text']
    assert 'Repeat the request: approval is required again.' in notice['text']
    assert 'Подтверждение истекло.' not in notice['text']


async def test_view_stream_points_to_streaming_assistant_row(make_client, principal, auth_headers) -> None:
    """`stream` адресует потоковую строку, а не дублирует текст."""
    run = _run(last_seq=0)
    events = (_event(0, EventKind.MESSAGE_DELTA, {'text': 'Привет'}),)
    snapshot = _snapshot(messages=(_message(),), active_run=run, latest_run=run, events=events, next_seq=0)

    async with make_client(
        _container(principal, state=_state(active_run=RunRef('r-1', RunStatus.RUNNING)), snapshot=snapshot)
    ) as client:
        response = await client.get('/conversations/c-1/view', headers=auth_headers)

    body = response.json()
    assert body['stream'] == {
        'run_id': 'r-1',
        'message_key': 'run:r-1:assistant',
        'text_sha256': hashlib.sha256('Привет'.encode()).hexdigest(),
        'chars': 6,
    }
    streaming = [item for item in body['timeline'] if item.get('streaming')]
    assert [item['key'] for item in streaming] == ['run:r-1:assistant']
    assert streaming[0]['text'] == 'Привет'
    assert streaming[0]['message_id'] is None
    assert streaming[0]['seq'] is None


async def test_view_build_logs_debug_without_text(make_client, principal, auth_headers) -> None:
    """Сборка view пишет DEBUG с идентификаторами и без текста сообщений."""
    buf, _ = _capture_json_logs()
    snapshot = _snapshot(messages=(_message(content='секретный текст'),))

    async with make_client(_container(principal, state=_state(), snapshot=snapshot)) as client:
        await client.get('/conversations/c-1/view', headers=auth_headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: view собран']
    assert records
    assert records[0]['level'] == 'DEBUG'
    assert records[0]['conversation_id'] == 'c-1'
    assert records[0]['locale'] == 'ru'
    assert 'секретный текст' not in buf.getvalue()
