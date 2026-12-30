"""Тесты owner-scoped SSE-потока `GET /api/v1/runs/{run_id}/stream`."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.requests import ClientDisconnect
from tests.support.storage import InMemoryRunEventStore, InMemoryRunRepository
from tests.unit.ui_reflex.api.conftest import TOKEN, auth_service

from src.application.errors import ForbiddenError, NotFoundError
from src.application.events import EventKind, RunStatus
from src.application.identity.auth import reset_session_checks
from src.application.runs.dto import RunEventRecord, RunRecord, RunSnapshot
from src.application.runs.queries import MAX_EVENT_PAGE, GetRunSnapshotQuery
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.router import build_api_app
from src.ui_reflex.api.stream import (
    STREAM_RUNTIME_STATE_KEY,
    StreamPolicy,
    StreamRuntime,
)
from src.ui_reflex.auth.bearer import reset_api_token_checks
from src.ui_reflex.auth.routes import build_auth_app

if TYPE_CHECKING:
    from collections.abc import Callable, MutableMapping

    from starlette.applications import Starlette

_NOW = datetime(2026, 4, 20, 12, 0, tzinfo=UTC)
_BEARER_TOKEN = 'sis_test_cli_' + '0123456789abcdef' * 2
_TOKEN_A = 'sid-token-a-' + 'a' * 32
_TOKEN_B = 'sid-token-b-' + 'b' * 32
_TOKEN_LIVE = 'sid-token-live-' + 'l' * 32
_TOKEN_INFRA = 'sid-token-infra-' + 'i' * 32
_TOKEN_SECRET = 'sid-token-secret-' + 's' * 32


def _cookie_headers(token: str = TOKEN) -> dict[str, str]:
    """Same-origin заголовки cookie-сессии с валидным CSRF."""
    return {
        'origin': 'https://app.example',
        'x-sisyphus-csrf': '1',
        'cookie': f'__Host-sisyphus_sid={token}',
    }


def _make_principal(user_id: str = 'user-1') -> AuthenticatedSessionDTO:
    """Собрать тестового аутентифицированного пользователя."""
    return AuthenticatedSessionDTO(
        user_id=user_id,
        username=f'user_{user_id}',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
        palette=None,
    )


def _make_run(
    *,
    run_id: str = 'run-1',
    conversation_id: str = 'conv-1',
    user_id: str = 'user-1',
    thread_id: str = 'thread-internal',
    status: RunStatus = RunStatus.COMPLETED,
) -> RunRecord:
    """Собрать `RunRecord` со служебными полями, которые не должны утекать в SSE."""
    return RunRecord(
        run_id=run_id,
        conversation_id=conversation_id,
        thread_id=thread_id,
        user_id=user_id,
        agent_id='assistant',
        status=status,
        resume_payload={'internal': 'secret'},
        leased_by='worker-secret',
        attempt=2,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _make_event(
    *,
    run_id: str = 'run-1',
    seq: int = 0,
    kind: EventKind = EventKind.RUN_STATUS,
    payload: dict[str, Any] | None = None,
) -> RunEventRecord:
    """Собрать запись журнала `RunEventRecord`."""
    return RunEventRecord(
        run_id=run_id,
        seq=seq,
        event_id=f'ev-{run_id}-{seq}',
        kind=kind,
        payload=payload if payload is not None else {'status': 'running'},
    )


@dataclass(frozen=True, slots=True)
class ParsedSSE:
    """Разобранный SSE-поток: `retry`, heartbeat-комментарии и кадры событий."""

    retry_ms: int | None
    comments: list[str]
    frames: list[dict[str, Any]]


def _parse_sse(raw_text: str) -> ParsedSSE:
    """Разобрать текст SSE-ответа по стандарту разделения пустой строкой."""
    retry_ms: int | None = None
    comments: list[str] = []
    frames: list[dict[str, Any]] = []
    normalized = raw_text.replace('\r\n', '\n')
    for block in normalized.split('\n\n'):
        if not block.strip():
            continue
        event_id: str | None = None
        event_name: str | None = None
        data_lines: list[str] = []
        for line in block.split('\n'):
            if line.startswith(':'):
                comments.append(line[1:].strip())
            elif line.startswith('retry:'):
                retry_ms = int(line.partition(':')[2].strip())
            elif line.startswith('id:'):
                event_id = line.partition(':')[2].strip()
            elif line.startswith('event:'):
                event_name = line.partition(':')[2].strip()
            elif line.startswith('data:'):
                data_lines.append(line.partition(':')[2].lstrip(' '))
        if event_name is not None or data_lines or event_id is not None:
            raw_data = '\n'.join(data_lines)
            frames.append(
                {
                    'id': event_id,
                    'event': event_name,
                    'data': json.loads(raw_data) if raw_data else None,
                    'raw_data': raw_data,
                }
            )
    return ParsedSSE(retry_ms=retry_ms, comments=comments, frames=frames)


class _FakeClock:
    """Детерминированные часы и `sleep` для быстрых тестов таймеров SSE."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class _ScriptedSnapshotQuery:
    """Фейковый `GetRunSnapshotQuery` с записью вызовов и сценарием снимков."""

    def __init__(
        self,
        handler: Callable[[str, str, int, int], RunSnapshot],
    ) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def execute(
        self,
        *,
        run_id: str,
        actor_user_id: str,
        after_seq: int = -1,
        limit: int = 200,
    ) -> RunSnapshot:
        self.calls.append(
            {
                'run_id': run_id,
                'actor_user_id': actor_user_id,
                'after_seq': after_seq,
                'limit': limit,
            }
        )
        return self._handler(run_id, actor_user_id, after_seq, limit)


def _install_runtime(
    app: Starlette,
    *,
    policy: StreamPolicy | None = None,
    clock: _FakeClock | None = None,
) -> StreamRuntime:
    """Установить детерминированный `StreamRuntime` на конкретный экземпляр `app`."""
    fake_clock = clock or _FakeClock()
    runtime = StreamRuntime(
        policy=policy or StreamPolicy(),
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    setattr(app.state, STREAM_RUNTIME_STATE_KEY, runtime)
    return runtime


def _build_stream_app(
    monkeypatch: pytest.MonkeyPatch,
    container: Any,
    *,
    policy: StreamPolicy | None = None,
    clock: _FakeClock | None = None,
) -> tuple[Starlette, StreamRuntime]:
    """Собрать API-приложение с патчем контейнера и управляемым `StreamRuntime`."""
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.reads.get_app_container', lambda: container)
    app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    runtime = _install_runtime(app, policy=policy, clock=clock)
    return app, runtime


def _journal_snapshot(
    run: RunRecord,
    events: list[RunEventRecord],
    *,
    after_seq: int,
    limit: int,
) -> RunSnapshot:
    """Отфильтровать события журнала так же, как `GetRunSnapshotQuery`."""
    page = tuple(event for event in events if event.seq > after_seq)[:limit]
    next_seq = page[-1].seq if page else after_seq
    return RunSnapshot(run=run, events=page, next_seq=next_seq)


def _owner_guard_query(
    *,
    owner_id: str,
    run_id: str,
    run_factory: Callable[[int], tuple[RunRecord, list[RunEventRecord]]],
) -> _ScriptedSnapshotQuery:
    """Создать запрос с проверкой владельца и поддержкой сценария шагов."""
    call_index = 0

    def handler(req_run_id: str, actor_user_id: str, after_seq: int, limit: int) -> RunSnapshot:
        nonlocal call_index
        if req_run_id != run_id:
            raise NotFoundError('Запуск не найден.')
        if actor_user_id != owner_id:
            raise ForbiddenError('Нет доступа к запуску.')
        run, events = run_factory(call_index)
        call_index += 1
        return _journal_snapshot(run, events, after_seq=after_seq, limit=limit)

    return _ScriptedSnapshotQuery(handler)


def _base_container(
    *,
    actor_user_id: str = 'user-1',
    query: Any,
    auth_resolver: Any | None = None,
    token_resolver: Any | None = None,
) -> SimpleNamespace:
    """Собрать минимальный контейнер для тестов SSE."""
    actor = _make_principal(actor_user_id)
    return SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_resolver or auth_service(actor)),
        api_token_auth_service=SimpleNamespace(resolve=token_resolver or auth_service(actor)),
        get_run_snapshot_query=query,
    )


async def test_anonymous_stream_rejected_with_401_before_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """Анонимный `GET /runs/{id}/stream` получает 401 и не касается журнала."""
    query = _ScriptedSnapshotQuery(lambda *_args: pytest.fail('query must not be called'))
    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=auth_service(None)),
        get_run_snapshot_query=query,
    )
    app, _ = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get(
            '/runs/run-1/stream',
            headers={'origin': 'https://app.example', 'x-sisyphus-csrf': '1'},
        )

    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'
    assert response.headers['cache-control'] == 'no-store'
    assert query.calls == []


@pytest.mark.parametrize(
    'bad_headers',
    [
        {'origin': 'https://app.example', 'cookie': f'__Host-sisyphus_sid={TOKEN}'},
        {'origin': 'https://evil.example', 'x-sisyphus-csrf': '1', 'cookie': f'__Host-sisyphus_sid={TOKEN}'},
    ],
)
async def test_cookie_stream_requires_csrf_and_trusted_origin(
    monkeypatch: pytest.MonkeyPatch,
    bad_headers: dict[str, str],
) -> None:
    """Cookie-запрос без CSRF или с чужим Origin блокируется 403 до обработчика."""
    query = _ScriptedSnapshotQuery(lambda *_args: pytest.fail('query must not be called'))
    container = _base_container(query=query)
    app, _ = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream', headers=bad_headers)

    assert response.status_code == 403
    assert response.headers['cache-control'] == 'no-store'
    assert query.calls == []


async def test_bearer_stream_through_auth_app_mount_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Валидный Bearer CLI-токен открывает `/api/v1/runs/{id}/stream` через `build_auth_app`."""
    reset_api_token_checks()
    actor = _make_principal('user-cli')
    run = _make_run(run_id='run-cli', user_id='user-cli', status=RunStatus.COMPLETED)
    events = [_make_event(run_id='run-cli', seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': 'completed'})]
    query = _owner_guard_query(owner_id='user-cli', run_id='run-cli', run_factory=lambda _i: (run, events))
    container = _base_container(actor_user_id='user-cli', query=query, token_resolver=auth_service(actor))

    monkeypatch.setattr('src.ui_reflex.auth.bearer.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.auth.routes.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.reads.get_app_container', lambda: container)

    api_app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    _install_runtime(api_app)
    mounted = build_auth_app(api_app=api_app)

    async with AsyncClient(transport=ASGITransport(app=mounted), base_url='https://app.example') as client:
        response = await client.get(
            '/api/v1/runs/run-cli/stream',
            headers={'authorization': f'Bearer {_BEARER_TOKEN}'},
        )

    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/event-stream')
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['x-accel-buffering'] == 'no'
    parsed = _parse_sse(response.text)
    assert len(parsed.frames) == 2
    assert parsed.frames[0]['id'] == '1'
    assert parsed.frames[0]['event'] == 'run.event'
    assert parsed.frames[1]['event'] == 'stream.end'
    assert parsed.frames[1]['data']['reason'] == 'terminal'
    assert _BEARER_TOKEN not in response.text


async def test_owner_b_and_missing_run_return_indistinguishable_404_and_ignore_user_id_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Реальный `GetRunSnapshotQuery`: чужой и отсутствующий запуски дают побайтово равный 404."""
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    await runs.create(_make_run(run_id='run-a', user_id='owner-a', status=RunStatus.COMPLETED))
    real_query = GetRunSnapshotQuery(runs=runs)

    container = _base_container(actor_user_id='owner-b', query=real_query)
    app, runtime = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        foreign = await client.get('/runs/run-a/stream?user_id=owner-a', headers=_cookie_headers())
        missing = await client.get('/runs/run-missing/stream', headers=_cookie_headers())

    assert foreign.status_code == 404
    assert missing.status_code == 404
    assert foreign.content == missing.content
    assert foreign.json() == missing.json()
    assert foreign.json()['code'] == 'not_found'
    assert 'params' not in foreign.json()
    assert foreign.headers['cache-control'] == 'no-store'
    assert runtime.gate.active_total == 0


async def test_cursor_after_seq_last_event_id_precedence_gaps_and_no_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Last-Event-ID` имеет приоритет над `after_seq`, гэпы `seq` сохраняются, reconnect без дублей."""
    run = _make_run(run_id='run-1', status=RunStatus.COMPLETED)
    events = [
        _make_event(run_id='run-1', seq=2, kind=EventKind.RUN_STATUS),
        _make_event(run_id='run-1', seq=7, kind=EventKind.TOOL_START, payload={'tool': 'search'}),
        _make_event(run_id='run-1', seq=15, kind=EventKind.RUN_TERMINAL, payload={'status': 'completed'}),
    ]
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, events))
    container = _base_container(query=query)
    app, _ = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        via_after = await client.get('/runs/run-1/stream?after_seq=2', headers=_cookie_headers())
        via_header = await client.get(
            '/runs/run-1/stream?after_seq=0',
            headers={**_cookie_headers(), 'Last-Event-ID': '7'},
        )
        reconnect_empty = await client.get(
            '/runs/run-1/stream',
            headers={**_cookie_headers(), 'Last-Event-ID': '15'},
        )

    parsed_after = _parse_sse(via_after.text)
    assert [f['id'] for f in parsed_after.frames if f['event'] == 'run.event'] == ['7', '15']
    assert parsed_after.frames[-1]['data']['next_seq'] == 15

    parsed_header = _parse_sse(via_header.text)
    assert [f['id'] for f in parsed_header.frames if f['event'] == 'run.event'] == ['15']
    assert parsed_header.frames[-1]['id'] is None
    assert parsed_header.frames[-1]['data']['next_seq'] == 15

    parsed_reconnect = _parse_sse(reconnect_empty.text)
    assert [f for f in parsed_reconnect.frames if f['event'] == 'run.event'] == []
    assert parsed_reconnect.frames[0]['id'] is None
    assert parsed_reconnect.frames[0]['event'] == 'stream.end'
    assert parsed_reconnect.frames[0]['data'] == {
        'reason': 'terminal',
        'run_id': 'run-1',
        'status': 'completed',
        'next_seq': 15,
        'terminal': True,
        'reconnect': False,
    }


@pytest.mark.parametrize(
    ('url', 'extra_headers', 'expected_field'),
    [
        ('/runs/run-1/stream?after_seq=abc', {}, 'after_seq'),
        ('/runs/run-1/stream?after_seq=1_000', {}, 'after_seq'),
        ('/runs/run-1/stream?after_seq=-2', {}, 'after_seq'),
        ('/runs/run-1/stream?after_seq=1&after_seq=2', {}, 'after_seq'),
        ('/runs/run-1/stream?after_seq=bad', {'Last-Event-ID': '5'}, 'after_seq'),
        ('/runs/run-1/stream', {'Last-Event-ID': 'not-an-int'}, 'Last-Event-ID'),
        ('/runs/run-1/stream', {'Last-Event-ID': '-2'}, 'Last-Event-ID'),
        ('/runs/run-1/stream', {'Last-Event-ID': '9' * 40}, 'Last-Event-ID'),
        ('/runs/run-1/stream?limit=0', {}, 'limit'),
        ('/runs/run-1/stream?limit=-5', {}, 'limit'),
        (f'/runs/run-1/stream?limit={MAX_EVENT_PAGE + 1}', {}, 'limit'),
        ('/runs/run-1/stream?limit=abc', {}, 'limit'),
        ('/runs/run-1/stream?limit=10&limit=20', {}, 'limit'),
    ],
)
async def test_invalid_cursor_or_limit_returns_422_before_query(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    extra_headers: dict[str, str],
    expected_field: str,
) -> None:
    """Некорректные курсор или лимит отклоняются `422 invalid_command` до БД."""
    query = _ScriptedSnapshotQuery(lambda *_args: pytest.fail('query must not be called'))
    container = _base_container(query=query)
    app, runtime = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get(url, headers={**_cookie_headers(), **extra_headers})

    assert response.status_code == 422
    body = response.json()
    assert body['code'] == 'invalid_command'
    assert body['params']['field'] == expected_field
    assert query.calls == []
    assert runtime.gate.active_total == 0


@pytest.mark.parametrize(
    'terminal_status',
    [
        RunStatus.COMPLETED,
        RunStatus.DEGRADED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.INTERRUPTED,
    ],
)
async def test_all_terminal_statuses_close_stream_as_terminal(
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: RunStatus,
) -> None:
    """Каждый терминальный статус закрывает поток кадром `stream.end(reason='terminal')`."""
    run = _make_run(run_id='run-1', status=terminal_status)
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, []))
    container = _base_container(query=query)
    app, runtime = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream', headers=_cookie_headers())

    parsed = _parse_sse(response.text)
    assert parsed.frames[-1]['event'] == 'stream.end'
    assert parsed.frames[-1]['data']['reason'] == 'terminal'
    assert parsed.frames[-1]['data']['status'] == str(terminal_status)
    assert parsed.frames[-1]['data']['terminal'] is True
    assert parsed.frames[-1]['data']['reconnect'] is False
    assert runtime.gate.active_total == 0


async def test_live_stream_transitions_and_adaptive_backoff_until_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поток проходит `accepted -> running -> completed` с адаптивным backoff и корректным закрытием."""
    clock = _FakeClock()
    steps = [
        (_make_run(run_id='run-1', status=RunStatus.ACCEPTED), []),
        (_make_run(run_id='run-1', status=RunStatus.ACCEPTED), []),
        (
            _make_run(run_id='run-1', status=RunStatus.RUNNING),
            [_make_event(run_id='run-1', seq=1, kind=EventKind.RUN_STATUS)],
        ),
        (
            _make_run(run_id='run-1', status=RunStatus.RUNNING),
            [
                _make_event(run_id='run-1', seq=1, kind=EventKind.RUN_STATUS),
                _make_event(run_id='run-1', seq=2, kind=EventKind.MESSAGE_DELTA, payload={'text': 'hi'}),
            ],
        ),
        (
            _make_run(run_id='run-1', status=RunStatus.COMPLETED),
            [
                _make_event(run_id='run-1', seq=1, kind=EventKind.RUN_STATUS),
                _make_event(run_id='run-1', seq=2, kind=EventKind.MESSAGE_DELTA, payload={'text': 'hi'}),
                _make_event(run_id='run-1', seq=3, kind=EventKind.RUN_TERMINAL, payload={'status': 'completed'}),
            ],
        ),
    ]
    query = _owner_guard_query(
        owner_id='user-1',
        run_id='run-1',
        run_factory=lambda idx: steps[min(idx, len(steps) - 1)],
    )
    policy = StreamPolicy(
        active_poll_interval=0.2,
        idle_poll_interval=0.5,
        max_poll_interval=2.0,
        heartbeat_interval=10.0,
        auth_recheck_interval=10.0,
        max_duration_seconds=30.0,
    )
    container = _base_container(query=query)
    app, runtime = _build_stream_app(monkeypatch, container, policy=policy, clock=clock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream', headers=_cookie_headers())

    assert response.status_code == 200
    parsed = _parse_sse(response.text)
    assert parsed.retry_ms == policy.retry_ms
    event_frames = [f for f in parsed.frames if f['event'] == 'run.event']
    assert [f['id'] for f in event_frames] == ['1', '2', '3']
    assert parsed.frames[-1]['event'] == 'stream.end'
    assert parsed.frames[-1]['data'] == {
        'reason': 'terminal',
        'run_id': 'run-1',
        'status': 'completed',
        'next_seq': 3,
        'terminal': True,
        'reconnect': False,
    }
    # accepted backoff: 0.5 -> 1.0, затем активный running: 0.2 -> 0.2.
    assert clock.sleeps == pytest.approx([0.5, 1.0, 0.2, 0.2])
    assert runtime.gate.active_total == 0


async def test_multipage_terminal_drain_delivers_all_events_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Терминальный запуск с несколькими страницами дочитывается целиком до `stream.end`."""
    clock = _FakeClock()
    run = _make_run(run_id='run-1', status=RunStatus.COMPLETED)
    events = [_make_event(run_id='run-1', seq=i, kind=EventKind.MESSAGE_DELTA) for i in range(1, 6)]
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, events))
    container = _base_container(query=query)
    app, _ = _build_stream_app(monkeypatch, container, clock=clock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream?limit=2', headers=_cookie_headers())

    parsed = _parse_sse(response.text)
    assert [f['id'] for f in parsed.frames if f['event'] == 'run.event'] == ['1', '2', '3', '4', '5']
    assert parsed.frames[-1]['data']['reason'] == 'terminal'
    assert parsed.frames[-1]['data']['next_seq'] == 5
    assert [call['after_seq'] for call in query.calls] == [-1, 2, 4]
    assert clock.sleeps == []


async def test_awaiting_decision_is_non_terminal_emits_heartbeats_and_closes_on_max_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`awaiting_decision` остаётся открытым, шлёт `: heartbeat` и закрывается по `max_duration`."""
    clock = _FakeClock()
    run = _make_run(run_id='run-1', status=RunStatus.AWAITING_DECISION)
    events = [_make_event(run_id='run-1', seq=4, kind=EventKind.APPROVAL_REQUESTED)]
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, events))
    policy = StreamPolicy(
        idle_poll_interval=2.0,
        max_poll_interval=4.0,
        heartbeat_interval=1.5,
        auth_recheck_interval=10.0,
        max_duration_seconds=5.0,
    )
    container = _base_container(query=query)
    app, runtime = _build_stream_app(monkeypatch, container, policy=policy, clock=clock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream', headers=_cookie_headers())

    parsed = _parse_sse(response.text)
    assert [f['id'] for f in parsed.frames if f['event'] == 'run.event'] == ['4']
    assert parsed.comments == ['heartbeat', 'heartbeat', 'heartbeat']
    assert parsed.frames[-1]['event'] == 'stream.end'
    assert parsed.frames[-1]['id'] is None
    assert parsed.frames[-1]['data'] == {
        'reason': 'max_duration',
        'run_id': 'run-1',
        'status': 'awaiting_decision',
        'next_seq': 4,
        'terminal': False,
        'reconnect': True,
    }
    assert runtime.gate.active_total == 0


async def test_max_events_per_stream_clamps_fetch_and_supports_clean_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Лимит `max_events_per_stream` режет размер выборки и позволяет продолжить по `Last-Event-ID`."""
    run = _make_run(run_id='run-1', status=RunStatus.COMPLETED)
    events = [_make_event(run_id='run-1', seq=i, kind=EventKind.MESSAGE_DELTA) for i in range(1, 6)]
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, events))
    policy = StreamPolicy(max_events_per_stream=3, default_page_size=2)
    container = _base_container(query=query)
    app, _ = _build_stream_app(monkeypatch, container, policy=policy)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        first = await client.get('/runs/run-1/stream', headers=_cookie_headers())
        second = await client.get(
            '/runs/run-1/stream',
            headers={**_cookie_headers(), 'Last-Event-ID': '3'},
        )

    parsed_first = _parse_sse(first.text)
    assert [f['id'] for f in parsed_first.frames if f['event'] == 'run.event'] == ['1', '2', '3']
    assert parsed_first.frames[-1]['data']['reason'] == 'max_events'
    assert parsed_first.frames[-1]['data']['reconnect'] is True
    assert parsed_first.frames[-1]['data']['next_seq'] == 3
    # Первый запрос 2, второй зажат остатком бюджета до 1.
    assert [call['limit'] for call in query.calls[:2]] == [2, 1]

    parsed_second = _parse_sse(second.text)
    assert [f['id'] for f in parsed_second.frames if f['event'] == 'run.event'] == ['4', '5']
    assert parsed_second.frames[-1]['data']['reason'] == 'terminal'
    assert parsed_second.frames[-1]['data']['next_seq'] == 5


async def test_concurrent_stream_gate_enforces_per_user_and_global_limits_and_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Лимит потоков отвечает `429` с `Retry-After`, не блокирует другого пользователя и освобождает слот."""
    run_a = _make_run(run_id='run-a', user_id='user-a', status=RunStatus.COMPLETED)
    run_b = _make_run(run_id='run-b', user_id='user-b', status=RunStatus.COMPLETED)

    def handler(run_id: str, actor_user_id: str, after_seq: int, limit: int) -> RunSnapshot:
        if run_id == 'run-a' and actor_user_id == 'user-a':
            return _journal_snapshot(run_a, [], after_seq=after_seq, limit=limit)
        if run_id == 'run-b' and actor_user_id == 'user-b':
            return _journal_snapshot(run_b, [], after_seq=after_seq, limit=limit)
        raise NotFoundError('Запуск не найден.')

    query = _ScriptedSnapshotQuery(handler)

    async def resolve_by_token(token: str) -> Any:
        if token == _TOKEN_A:
            return _make_principal('user-a')
        if token == _TOKEN_B:
            return _make_principal('user-b')
        return None

    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=resolve_by_token),
        get_run_snapshot_query=query,
    )
    policy = StreamPolicy(max_concurrent_per_user=1, max_concurrent_total=2, busy_retry_after_seconds=3)
    app, runtime = _build_stream_app(monkeypatch, container, policy=policy)

    # Занимаем 1 слот user-a: второй поток user-a получает 429, а user-b — 200.
    assert runtime.gate.try_acquire('user-a') is True
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        denied_a = await client.get('/runs/run-a/stream', headers=_cookie_headers(_TOKEN_A))
        allowed_b = await client.get('/runs/run-b/stream', headers=_cookie_headers(_TOKEN_B))

        # Занимаем второй глобальный слот за user-c: теперь общий лимит (2) исчерпан и для user-b.
        assert runtime.gate.try_acquire('user-c') is True
        denied_global = await client.get('/runs/run-b/stream', headers=_cookie_headers(_TOKEN_B))

        runtime.gate.release('user-a')
        runtime.gate.release('user-c')
        recovered_a = await client.get('/runs/run-a/stream', headers=_cookie_headers(_TOKEN_A))

    assert denied_a.status_code == 429
    assert denied_a.json()['code'] == 'too_many_attempts'
    assert denied_a.headers['retry-after'] == '3'
    assert denied_a.headers['cache-control'] == 'no-store'

    assert allowed_b.status_code == 200
    assert denied_global.status_code == 429
    assert denied_global.headers['retry-after'] == '3'
    assert recovered_a.status_code == 200
    assert runtime.gate.active_total == 0


async def test_midstream_cookie_session_revocation_closes_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отзыв cookie-сессии во время потока прерывает SSE кадром `unauthorized`."""
    reset_session_checks()
    clock = _FakeClock(start=200.0)
    monkeypatch.setattr('src.application.identity.auth._monotonic', clock)

    actor = _make_principal('user-1')
    session_active = True

    async def resolve_cookie(_token: str) -> Any:
        return actor if session_active else None

    run = _make_run(run_id='run-1', status=RunStatus.RUNNING)
    events = [_make_event(run_id='run-1', seq=1, kind=EventKind.RUN_STATUS)]

    def step_factory(idx: int) -> tuple[RunRecord, list[RunEventRecord]]:
        nonlocal session_active
        if idx >= 1:
            session_active = False
        return run, events

    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=step_factory)
    policy = StreamPolicy(
        active_poll_interval=3.0,
        auth_recheck_interval=6.0,
        heartbeat_interval=30.0,
        max_duration_seconds=60.0,
    )
    container = _base_container(query=query, auth_resolver=resolve_cookie)
    app, runtime = _build_stream_app(monkeypatch, container, policy=policy, clock=clock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream', headers=_cookie_headers(_TOKEN_LIVE))

    parsed = _parse_sse(response.text)
    assert [f['id'] for f in parsed.frames if f['event'] == 'run.event'] == ['1']
    assert parsed.frames[-1]['event'] == 'stream.end'
    assert parsed.frames[-1]['data'] == {
        'reason': 'unauthorized',
        'code': 'unauthenticated',
        'run_id': 'run-1',
        'status': 'running',
        'next_seq': 1,
        'terminal': False,
        'reconnect': False,
    }
    assert runtime.gate.active_total == 0


async def test_midstream_bearer_token_revocation_closes_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отзыв Bearer CLI-токена во время потока закрывает SSE с `reason='unauthorized'`."""
    reset_api_token_checks()
    clock = _FakeClock(start=500.0)
    actor = _make_principal('user-cli')
    token_active = True

    async def resolve_token(_token: str) -> Any:
        return actor if token_active else None

    run = _make_run(run_id='run-cli', user_id='user-cli', status=RunStatus.RUNNING)
    events = [_make_event(run_id='run-cli', seq=1, kind=EventKind.RUN_STATUS)]

    def step_factory(idx: int) -> tuple[RunRecord, list[RunEventRecord]]:
        nonlocal token_active
        if idx >= 1:
            token_active = False
            reset_api_token_checks()
        return run, events

    query = _owner_guard_query(owner_id='user-cli', run_id='run-cli', run_factory=step_factory)
    container = _base_container(actor_user_id='user-cli', query=query, token_resolver=resolve_token)
    monkeypatch.setattr('src.ui_reflex.auth.bearer.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.auth.routes.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.reads.get_app_container', lambda: container)

    policy = StreamPolicy(
        active_poll_interval=2.0,
        auth_recheck_interval=3.0,
        heartbeat_interval=30.0,
        max_duration_seconds=30.0,
    )
    api_app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    runtime = _install_runtime(api_app, policy=policy, clock=clock)
    mounted = build_auth_app(api_app=api_app)

    async with AsyncClient(transport=ASGITransport(app=mounted), base_url='https://app.example') as client:
        response = await client.get(
            '/api/v1/runs/run-cli/stream',
            headers={'authorization': f'Bearer {_BEARER_TOKEN}'},
        )

    parsed = _parse_sse(response.text)
    assert parsed.frames[-1]['event'] == 'stream.end'
    assert parsed.frames[-1]['data']['reason'] == 'unauthorized'
    assert parsed.frames[-1]['data']['code'] == 'unauthenticated'
    assert parsed.frames[-1]['data']['reconnect'] is False
    assert runtime.gate.active_total == 0


async def test_midstream_auth_infra_error_closes_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой проверки сессии сверх stale-окна закрывает поток с `reason='unavailable'`."""
    reset_session_checks()
    clock = _FakeClock(start=100.0)
    monkeypatch.setattr('src.application.identity.auth._monotonic', clock)

    actor = _make_principal('user-1')
    fail_auth = False

    async def resolve_cookie(_token: str) -> Any:
        if fail_auth:
            raise RuntimeError('db down')
        return actor

    run = _make_run(run_id='run-1', status=RunStatus.RUNNING)

    def step_factory(idx: int) -> tuple[RunRecord, list[RunEventRecord]]:
        nonlocal fail_auth
        if idx >= 1:
            fail_auth = True
        return run, []

    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=step_factory)
    # auth_recheck_interval > STALE_SESSION_GRACE_SECONDS (60s), чтобы stale-кэш истёк.
    policy = StreamPolicy(
        active_poll_interval=35.0,
        auth_recheck_interval=70.0,
        heartbeat_interval=120.0,
        max_duration_seconds=200.0,
    )
    container = _base_container(query=query, auth_resolver=resolve_cookie)
    app, runtime = _build_stream_app(monkeypatch, container, policy=policy, clock=clock)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.get('/runs/run-1/stream', headers=_cookie_headers(_TOKEN_INFRA))

    parsed = _parse_sse(response.text)
    assert parsed.frames[-1]['event'] == 'stream.end'
    assert parsed.frames[-1]['data']['reason'] == 'unavailable'
    assert parsed.frames[-1]['data']['code'] == 'api_unavailable'
    assert parsed.frames[-1]['data']['reconnect'] is True
    assert runtime.gate.active_total == 0


async def test_midstream_run_disappearance_and_transient_db_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Исчезновение запуска даёт `not_found`, транзиентная ошибка ретраится, исчерпание даёт `unavailable`."""
    run = _make_run(run_id='run-1', status=RunStatus.RUNNING)
    policy = StreamPolicy(
        active_poll_interval=0.2,
        error_backoff_seconds=0.3,
        max_consecutive_errors=2,
        heartbeat_interval=30.0,
        auth_recheck_interval=30.0,
        max_duration_seconds=30.0,
    )

    calls_missing = 0

    def missing_handler(_run_id: str, _actor: str, after_seq: int, limit: int) -> RunSnapshot:
        nonlocal calls_missing
        calls_missing += 1
        if calls_missing == 1:
            return _journal_snapshot(run, [], after_seq=after_seq, limit=limit)
        raise NotFoundError('Запуск удалён.')

    app1, _ = _build_stream_app(
        monkeypatch,
        _base_container(query=_ScriptedSnapshotQuery(missing_handler)),
        policy=policy,
    )
    async with AsyncClient(transport=ASGITransport(app=app1), base_url='https://app.example') as client:
        resp_missing = await client.get('/runs/run-1/stream', headers=_cookie_headers())

    parsed_missing = _parse_sse(resp_missing.text)
    assert parsed_missing.frames[-1]['data']['reason'] == 'not_found'
    assert parsed_missing.frames[-1]['data']['reconnect'] is False

    calls_recover = 0

    def recover_handler(_run_id: str, _actor: str, after_seq: int, limit: int) -> RunSnapshot:
        nonlocal calls_recover
        calls_recover += 1
        if calls_recover == 1:
            return _journal_snapshot(run, [], after_seq=after_seq, limit=limit)
        if calls_recover == 2:
            raise RuntimeError('transient timeout')
        done = _make_run(run_id='run-1', status=RunStatus.COMPLETED)
        ev = [_make_event(run_id='run-1', seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': 'completed'})]
        return _journal_snapshot(done, ev, after_seq=after_seq, limit=limit)

    app2, _ = _build_stream_app(
        monkeypatch,
        _base_container(query=_ScriptedSnapshotQuery(recover_handler)),
        policy=policy,
    )
    async with AsyncClient(transport=ASGITransport(app=app2), base_url='https://app.example') as client:
        resp_recover = await client.get('/runs/run-1/stream', headers=_cookie_headers())

    parsed_recover = _parse_sse(resp_recover.text)
    assert [f['id'] for f in parsed_recover.frames if f['event'] == 'run.event'] == ['1']
    assert parsed_recover.frames[-1]['data']['reason'] == 'terminal'

    calls_fail = 0

    def fail_handler(_run_id: str, _actor: str, after_seq: int, limit: int) -> RunSnapshot:
        nonlocal calls_fail
        calls_fail += 1
        if calls_fail == 1:
            return _journal_snapshot(run, [], after_seq=after_seq, limit=limit)
        raise RuntimeError('persistent db outage')

    app3, runtime3 = _build_stream_app(
        monkeypatch,
        _base_container(query=_ScriptedSnapshotQuery(fail_handler)),
        policy=policy,
    )
    async with AsyncClient(transport=ASGITransport(app=app3), base_url='https://app.example') as client:
        resp_fail = await client.get('/runs/run-1/stream', headers=_cookie_headers())

    parsed_fail = _parse_sse(resp_fail.text)
    assert parsed_fail.frames[-1]['data']['reason'] == 'unavailable'
    assert parsed_fail.frames[-1]['data']['code'] == 'api_unavailable'
    assert parsed_fail.frames[-1]['data']['reconnect'] is True
    assert runtime3.gate.active_total == 0


@pytest.mark.parametrize('spec_version', ['2.3', '2.4'])
async def test_client_disconnect_stops_stream_and_releases_slot_for_asgi_versions(
    monkeypatch: pytest.MonkeyPatch,
    spec_version: str,
) -> None:
    """Отключение клиента в ASGI < 2.4 и ASGI >= 2.4 завершает поток и освобождает слот."""
    run = _make_run(run_id='run-1', status=RunStatus.RUNNING)
    events = [_make_event(run_id='run-1', seq=1, kind=EventKind.RUN_STATUS)]
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, events))
    container = _base_container(query=query)

    policy = StreamPolicy(
        active_poll_interval=0.02,
        heartbeat_interval=10.0,
        auth_recheck_interval=10.0,
        max_duration_seconds=30.0,
    )
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.reads.get_app_container', lambda: container)
    app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    runtime = StreamRuntime(policy=policy)
    setattr(app.state, STREAM_RUNTIME_STATE_KEY, runtime)

    disconnect_ready = asyncio.Event()
    sent_bodies: list[bytes] = []

    async def receive() -> dict[str, Any]:
        await disconnect_ready.wait()
        return {'type': 'http.disconnect'}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message['type'] == 'http.response.body' and message.get('body'):
            sent_bodies.append(message['body'])
            if b'event: run.event' in message['body']:
                disconnect_ready.set()

    headers = [(k.encode('latin-1'), v.encode('latin-1')) for k, v in _cookie_headers().items()]
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0', 'spec_version': spec_version},
        'http_version': '1.1',
        'method': 'GET',
        'scheme': 'https',
        'path': '/runs/run-1/stream',
        'raw_path': b'/runs/run-1/stream',
        'query_string': b'',
        'headers': headers,
        'server': ('app.example', 443),
        'client': ('127.0.0.1', 50000),
    }

    await asyncio.wait_for(app(scope, receive, send), timeout=3.0)

    assert any(b'event: run.event' in chunk for chunk in sent_bodies)
    assert runtime.gate.active_total == 0


async def test_client_disconnect_before_first_chunk_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Обрыв сокета (`ClientDisconnect`) до первого байта тела освобождает слот без 500."""
    run = _make_run(run_id='run-1', status=RunStatus.RUNNING)
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, []))
    container = _base_container(query=query)
    app, runtime = _build_stream_app(monkeypatch, container)

    async def receive() -> dict[str, Any]:
        return {'type': 'http.disconnect'}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message['type'] == 'http.response.start':
            raise ClientDisconnect

    headers = [(k.encode('latin-1'), v.encode('latin-1')) for k, v in _cookie_headers().items()]
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0', 'spec_version': '2.4'},
        'http_version': '1.1',
        'method': 'GET',
        'scheme': 'https',
        'path': '/runs/run-1/stream',
        'raw_path': b'/runs/run-1/stream',
        'query_string': b'',
        'headers': headers,
        'server': ('app.example', 443),
        'client': ('127.0.0.1', 50000),
    }

    await app(scope, receive, send)
    assert runtime.gate.active_total == 0


async def test_redaction_frame_injection_head_and_polling_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE сохраняет allow-list редакции, экранирует переводы строк, поддерживает HEAD и не ломает `/events`."""
    run = _make_run(
        run_id='run-1',
        conversation_id='conv-1',
        status=RunStatus.COMPLETED,
        user_id='secret-owner-id',
        thread_id='secret-thread-id',
    )
    tricky_text = 'line1\n\nevent: forged\ndata: evil\r\n\u2028\u2029end'
    events = [
        _make_event(
            run_id='run-1',
            seq=1,
            kind=EventKind.MESSAGE_DELTA,
            payload={'text': tricky_text},
        )
    ]
    query = _owner_guard_query(owner_id='secret-owner-id', run_id='run-1', run_factory=lambda _i: (run, events))
    container = _base_container(actor_user_id='secret-owner-id', query=query)
    app, runtime = _build_stream_app(monkeypatch, container)

    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        stream_resp = await client.get('/runs/run-1/stream', headers=_cookie_headers(_TOKEN_SECRET))
        head_resp = await client.head('/runs/run-1/stream', headers=_cookie_headers(_TOKEN_SECRET))
        poll_resp = await client.get('/runs/run-1/events', headers=_cookie_headers(_TOKEN_SECRET))

    assert head_resp.status_code == 200
    assert head_resp.headers['content-type'].startswith('text/event-stream')
    assert head_resp.content == b''
    assert runtime.gate.active_total == 0

    assert poll_resp.status_code == 200
    polled_event = poll_resp.json()['events'][0]

    parsed = _parse_sse(stream_resp.text)
    event_frames = [f for f in parsed.frames if f['event'] == 'run.event']
    assert len(event_frames) == 1
    assert event_frames[0]['data'] == polled_event
    assert event_frames[0]['data']['payload']['text'] == tricky_text

    assert [f['event'] for f in parsed.frames] == ['run.event', 'stream.end']
    forbidden_fragments = (
        'secret-owner-id',
        'secret-thread-id',
        _TOKEN_SECRET,
        'resume_payload',
        'leased_by',
        'idempotency_key',
        'secret_refs',
    )
    for fragment in forbidden_fragments:
        assert fragment not in stream_resp.text


async def test_stalled_send_hits_hard_timeout_and_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Клиент, переставший читать (зависший `send()`), закрывается по жёсткому таймауту и отдаёт слот."""
    run = _make_run(run_id='run-1', status=RunStatus.RUNNING)
    events = [_make_event(run_id='run-1', seq=1, kind=EventKind.RUN_STATUS)]
    query = _owner_guard_query(owner_id='user-1', run_id='run-1', run_factory=lambda _i: (run, events))
    container = _base_container(query=query)

    policy = StreamPolicy(
        max_duration_seconds=0.05,
        hard_timeout_grace_seconds=0.05,
        active_poll_interval=0.02,
        heartbeat_interval=10.0,
        auth_recheck_interval=10.0,
    )
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.reads.get_app_container', lambda: container)
    app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    runtime = StreamRuntime(policy=policy)
    setattr(app.state, STREAM_RUNTIME_STATE_KEY, runtime)

    never = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await never.wait()
        return {'type': 'http.disconnect'}

    async def stalled_send(message: MutableMapping[str, Any]) -> None:
        if message['type'] == 'http.response.body' and message.get('body'):
            await never.wait()

    headers = [(k.encode('latin-1'), v.encode('latin-1')) for k, v in _cookie_headers().items()]
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0', 'spec_version': '2.3'},
        'http_version': '1.1',
        'method': 'GET',
        'scheme': 'https',
        'path': '/runs/run-1/stream',
        'raw_path': b'/runs/run-1/stream',
        'query_string': b'',
        'headers': headers,
        'server': ('app.example', 443),
        'client': ('127.0.0.1', 50000),
    }

    with caplog.at_level('WARNING', logger='sisyphus.ui_reflex.api.stream'):
        await asyncio.wait_for(app(scope, receive, stalled_send), timeout=2.0)

    assert runtime.gate.active_total == 0
    assert any(getattr(rec, 'reason', None) == 'hard_timeout' for rec in caplog.records)


async def test_cancellation_during_initial_snapshot_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отмена (`CancelledError`) во время начального чтения снимка не утекает слотом gate."""
    entered = asyncio.Event()
    never = asyncio.Event()

    class _BlockingQuery:
        async def execute(
            self,
            *,
            run_id: str,
            actor_user_id: str,
            after_seq: int = -1,
            limit: int = 200,
        ) -> RunSnapshot:
            entered.set()
            await never.wait()
            raise AssertionError('unreachable')

    container = _base_container(query=_BlockingQuery())
    app, runtime = _build_stream_app(monkeypatch, container)

    async def receive() -> dict[str, Any]:
        await never.wait()
        return {'type': 'http.disconnect'}

    async def send(_message: MutableMapping[str, Any]) -> None:
        return None

    headers = [(k.encode('latin-1'), v.encode('latin-1')) for k, v in _cookie_headers().items()]
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0', 'spec_version': '2.3'},
        'http_version': '1.1',
        'method': 'GET',
        'scheme': 'https',
        'path': '/runs/run-1/stream',
        'raw_path': b'/runs/run-1/stream',
        'query_string': b'',
        'headers': headers,
        'server': ('app.example', 443),
        'client': ('127.0.0.1', 50000),
    }

    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    assert runtime.gate.active_total == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert runtime.gate.active_total == 0


def test_stream_policy_rejects_invalid_bounds() -> None:
    """`StreamPolicy` отклоняет некорректные границы при создании."""
    with pytest.raises(ValueError, match='default_page_size'):
        StreamPolicy(default_page_size=MAX_EVENT_PAGE + 1)
    with pytest.raises(ValueError, match='max_duration_seconds'):
        StreamPolicy(max_duration_seconds=0.0)
    with pytest.raises(ValueError, match='max_events_per_stream'):
        StreamPolicy(max_events_per_stream=0)
    with pytest.raises(ValueError, match='max_poll_interval'):
        StreamPolicy(idle_poll_interval=2.0, max_poll_interval=1.0)
    with pytest.raises(ValueError, match='retry_ms'):
        StreamPolicy(retry_ms=-1)
    with pytest.raises(ValueError, match='hard_timeout_grace_seconds'):
        StreamPolicy(hard_timeout_grace_seconds=-0.1)
