"""Аутентифицированный owner-scoped SSE-поток журнала запуска (`/api/v1/runs/{run_id}/stream`).

Поток работает поверх существующего `GetRunSnapshotQuery` и сохраняет полный
контракт редакции событий (`dto.serialize_event`) и fallback на polling
(`GET /runs/{run_id}/events`). Валидация параметров, проверка владельца и
лимит одновременных потоков выполняются до отправки `200 text/event-stream`.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from http import HTTPStatus
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from starlette.requests import ClientDisconnect
from starlette.responses import Response, StreamingResponse

from src.application.errors import ApplicationError, ForbiddenError, InvalidCommandError, NotFoundError
from src.application.identity.api_tokens import MAX_API_TOKEN_LENGTH, MIN_API_TOKEN_LENGTH
from src.application.identity.auth import confirm_session
from src.application.runs.queries import MAX_EVENT_PAGE
from src.infrastructure.logging import get_logger
from src.ui_reflex.api import reads as _reads
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.dto import serialize_event
from src.ui_reflex.api.errors import api_error_guard, application_error_response, request_locale
from src.ui_reflex.auth.bearer import api_auth_source, confirm_api_token
from src.ui_reflex.auth.http import error_response, read_session_cookie
from src.ui_reflex.i18n import DEFAULT_LOCALE, translate_error

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

    from starlette.requests import Request
    from starlette.types import Receive, Scope, Send

    from src.application.runs.dto import RunEventRecord, RunSnapshot
    from src.application.shared.dto import AuthenticatedSessionDTO

__all__ = [
    'DEFAULT_STREAM_POLICY',
    'STREAM_RUNTIME_STATE_KEY',
    'StreamAdmissionGate',
    'StreamPolicy',
    'StreamRuntime',
    'default_stream_runtime',
    'stream_run_events',
]

_log = get_logger(__name__)

#: Ключ в `app.state`, под которым живёт runtime SSE-потоков.
STREAM_RUNTIME_STATE_KEY = 'run_stream_runtime'

#: Заголовки SSE-ответа: запрет кэша и буферизации прокси.
_SSE_HEADERS: dict[str, str] = {
    'Cache-Control': 'no-store',
    'X-Accel-Buffering': 'no',
}

#: Максимальная длина целочисленного курсора/лимита на границе HTTP.
_MAX_INT_TOKEN_CHARS = 32
_STRICT_INT_RE = re.compile(r'-?[0-9]+')

#: Тип исхода периодической перепроверки авторизации внутри потока.
type _AuthRecheckOutcome = Literal['ok', 'unauthorized', 'unavailable']


@dataclass(frozen=True, slots=True)
class StreamPolicy:
    """Ограничения и тайминги одного SSE-потока и процессного лимита потоков."""

    default_page_size: int = 100
    active_poll_interval: float = 0.25
    idle_poll_interval: float = 0.5
    max_poll_interval: float = 2.0
    heartbeat_interval: float = 15.0
    auth_recheck_interval: float = 5.0
    max_duration_seconds: float = 300.0
    hard_timeout_grace_seconds: float = 5.0
    max_events_per_stream: int = 5000
    max_consecutive_errors: int = 3
    error_backoff_seconds: float = 0.5
    retry_ms: int = 2000
    max_concurrent_per_user: int = 4
    max_concurrent_total: int = 128
    busy_retry_after_seconds: int = 2

    def __post_init__(self) -> None:
        """Проверить инварианты параметров, чтобы поток всегда оставался ограничен."""
        if not 1 <= self.default_page_size <= MAX_EVENT_PAGE:
            raise ValueError(f'default_page_size должен быть в 1..{MAX_EVENT_PAGE}')
        positive_floats = (
            ('active_poll_interval', self.active_poll_interval),
            ('idle_poll_interval', self.idle_poll_interval),
            ('max_poll_interval', self.max_poll_interval),
            ('heartbeat_interval', self.heartbeat_interval),
            ('auth_recheck_interval', self.auth_recheck_interval),
            ('max_duration_seconds', self.max_duration_seconds),
            ('error_backoff_seconds', self.error_backoff_seconds),
        )
        for name, value in positive_floats:
            if value <= 0:
                raise ValueError(f'{name} должен быть > 0')
        if self.max_poll_interval < self.idle_poll_interval:
            raise ValueError('max_poll_interval не может быть меньше idle_poll_interval')
        positive_ints = (
            ('max_events_per_stream', self.max_events_per_stream),
            ('max_consecutive_errors', self.max_consecutive_errors),
            ('max_concurrent_per_user', self.max_concurrent_per_user),
            ('max_concurrent_total', self.max_concurrent_total),
            ('busy_retry_after_seconds', self.busy_retry_after_seconds),
        )
        for name, value in positive_ints:
            if value < 1:
                raise ValueError(f'{name} должен быть >= 1')
        if self.retry_ms < 0:
            raise ValueError('retry_ms должен быть >= 0')
        if self.hard_timeout_grace_seconds < 0:
            raise ValueError('hard_timeout_grace_seconds должен быть >= 0')


DEFAULT_STREAM_POLICY = StreamPolicy()


class StreamAdmissionGate:
    """In-process ограничение одновременных SSE-потоков на пользователя и процесс."""

    def __init__(self, *, max_per_user: int, max_total: int) -> None:
        """Задать лимиты на пользователя и на весь процесс."""
        if max_per_user < 1 or max_total < 1:
            raise ValueError('лимиты одновременных потоков должны быть >= 1')
        self._max_per_user = max_per_user
        self._max_total = max_total
        self._active_by_user: dict[str, int] = {}
        self._active_total = 0

    def try_acquire(self, user_id: str) -> bool:
        """Занять слот для `user_id`, если не превышен личный и общий лимит."""
        user_count = self._active_by_user.get(user_id, 0)
        if self._active_total >= self._max_total or user_count >= self._max_per_user:
            return False
        self._active_by_user[user_id] = user_count + 1
        self._active_total += 1
        return True

    def release(self, user_id: str) -> None:
        """Освободить ранее занятый слот и убрать пустую запись пользователя."""
        user_count = self._active_by_user.get(user_id, 0)
        if user_count <= 0:
            return
        if user_count == 1:
            self._active_by_user.pop(user_id, None)
        else:
            self._active_by_user[user_id] = user_count - 1
        self._active_total = max(0, self._active_total - 1)

    @property
    def active_total(self) -> int:
        """Текущее число открытых потоков в процессе."""
        return self._active_total

    def active_for(self, user_id: str) -> int:
        """Текущее число открытых потоков пользователя."""
        return self._active_by_user.get(user_id, 0)


@dataclass(slots=True)
class StreamRuntime:
    """Конфигурация и зависимости SSE-потока на уровне Starlette `app.state`."""

    policy: StreamPolicy = DEFAULT_STREAM_POLICY
    gate: StreamAdmissionGate = field(init=False)
    clock: Callable[[], float] = monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def __post_init__(self) -> None:
        """Связать gate с лимитами выбранной политики."""
        self.gate = StreamAdmissionGate(
            max_per_user=self.policy.max_concurrent_per_user,
            max_total=self.policy.max_concurrent_total,
        )


def default_stream_runtime(policy: StreamPolicy = DEFAULT_STREAM_POLICY) -> StreamRuntime:
    """Создать стандартный runtime SSE-потоков для `build_api_app`."""
    return StreamRuntime(policy=policy)


def _runtime_for(request: Request) -> StreamRuntime:
    """Вернуть `StreamRuntime` из `app.state` либо лениво создать его."""
    state = getattr(request.app, 'state', None)
    runtime = getattr(state, STREAM_RUNTIME_STATE_KEY, None)
    if isinstance(runtime, StreamRuntime):
        return runtime
    created = default_stream_runtime()
    if state is not None:
        setattr(state, STREAM_RUNTIME_STATE_KEY, created)
    return created


def _stream_guard(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    """Единый перевод пред-потоковых `ApplicationError` и неожиданных сбоев."""
    return api_error_guard(
        handler,
        serialize_application_error=lambda exc, locale: application_error_response(exc, locale=locale),
        serialize_internal_error=lambda _locale: error_response(
            500, 'internal', translate_error('internal', DEFAULT_LOCALE)
        ),
    )


def _parse_strict_int(raw: str, *, field_name: str, reason: str) -> int:
    """Прочитать строгое ASCII-целое без пробелов, подчёркиваний и переполнений."""
    if len(raw) > _MAX_INT_TOKEN_CHARS or _STRICT_INT_RE.fullmatch(raw) is None:
        raise InvalidCommandError(
            f'Параметр {field_name} должен быть целым числом.',
            details={'reason': reason, 'field': field_name},
        )
    return int(raw)


def _parse_cursor(request: Request) -> int:
    """Прочитать `after_seq` и `Last-Event-ID`; при наличии обоих приоритет у `Last-Event-ID`."""
    after_values = request.query_params.getlist('after_seq')
    if len(after_values) > 1:
        raise InvalidCommandError(
            'Параметр after_seq должен быть передан один раз.',
            details={'reason': 'duplicate_parameter', 'field': 'after_seq'},
        )
    after_seq = -1
    if after_values and after_values[0] != '':
        after_seq = _parse_strict_int(after_values[0], field_name='after_seq', reason='invalid_cursor')
        if after_seq < -1:
            raise InvalidCommandError(
                'Параметр after_seq не может быть меньше -1.',
                details={'reason': 'invalid_cursor', 'field': 'after_seq'},
            )

    raw_headers = [value.strip() for value in request.headers.getlist('last-event-id') if value.strip()]
    if len(raw_headers) > 1:
        raise InvalidCommandError(
            'Заголовок Last-Event-ID должен быть передан один раз.',
            details={'reason': 'duplicate_parameter', 'field': 'Last-Event-ID'},
        )
    if not raw_headers:
        return after_seq
    last_event_id = _parse_strict_int(raw_headers[0], field_name='Last-Event-ID', reason='invalid_cursor')
    if last_event_id < -1:
        raise InvalidCommandError(
            'Заголовок Last-Event-ID не может быть меньше -1.',
            details={'reason': 'invalid_cursor', 'field': 'Last-Event-ID'},
        )
    return last_event_id


def _parse_page_limit(request: Request, *, default: int) -> int:
    """Прочитать размер страницы журнала `limit` в пределах `1..MAX_EVENT_PAGE`."""
    values = request.query_params.getlist('limit')
    if len(values) > 1:
        raise InvalidCommandError(
            'Параметр limit должен быть передан один раз.',
            details={'reason': 'duplicate_parameter', 'field': 'limit'},
        )
    if not values or values[0] == '':
        return default
    limit = _parse_strict_int(values[0], field_name='limit', reason='invalid_pagination')
    if not 1 <= limit <= MAX_EVENT_PAGE:
        raise InvalidCommandError(
            f'Параметр limit должен быть в пределах 1..{MAX_EVENT_PAGE}.',
            details={'reason': 'invalid_pagination', 'field': 'limit', 'min': 1, 'max': MAX_EVENT_PAGE},
        )
    return limit


def _extract_bearer_token(header: str) -> str | None:
    """Извлечь Bearer-токен из заголовка Authorization по правилам CLI-аутентификации."""
    if not header:
        return None
    scheme, sep, token = header.strip().partition(' ')
    if not sep or scheme.lower() != 'bearer':
        return None
    if not token or any(ch.isspace() for ch in token):
        return None
    if not MIN_API_TOKEN_LENGTH <= len(token) <= MAX_API_TOKEN_LENGTH:
        return None
    return token


def _capture_credential(request: Request) -> tuple[str, str | None]:
    """Зафиксировать способ аутентификации и credential для периодической перепроверки."""
    source = api_auth_source(request)
    if source == 'token':
        return source, _extract_bearer_token(request.headers.get('authorization', ''))
    return 'cookie', read_session_cookie(request.headers.get('cookie', ''))


async def _confirm_token_owner(container: Any, credential: str, expected_user_id: str) -> _AuthRecheckOutcome:
    """Подтвердить Bearer CLI-токен и совпадение владельца."""
    confirmation = await confirm_api_token(container.api_token_auth_service, credential)
    if confirmation.retry_after is not None or confirmation.infrastructure_error:
        return 'unavailable'
    if confirmation.principal is None or confirmation.principal.user_id != expected_user_id:
        return 'unauthorized'
    return 'ok'


async def _confirm_cookie_owner(container: Any, credential: str, expected_user_id: str) -> _AuthRecheckOutcome:
    """Подтвердить cookie-сессию и совпадение владельца."""
    confirmation = await confirm_session(container.auth_service, credential)
    if confirmation.infrastructure_error:
        return 'unavailable'
    if confirmation.status == 'revoked' or confirmation.principal is None:
        return 'unauthorized'
    return 'ok' if confirmation.principal.user_id == expected_user_id else 'unauthorized'


async def _recheck_authorization(
    *,
    auth_source: str,
    credential: str | None,
    expected_user_id: str,
) -> _AuthRecheckOutcome:
    """Повторно подтвердить активную сессию или Bearer-токен владельца потока."""
    if not credential:
        return 'unauthorized'
    try:
        container = _reads.get_app_container()
    except Exception as exc:  # noqa: BLE001 - деградация контейнера внутри открытого потока
        _log.warning(
            'api: контейнер недоступен при перепроверке SSE-авторизации',
            extra={'user_id': expected_user_id, 'error_type': type(exc).__name__},
        )
        return 'unavailable'
    if auth_source == 'token':
        return await _confirm_token_owner(container, credential, expected_user_id)
    return await _confirm_cookie_owner(container, credential, expected_user_id)


def _supports_asgi_24_disconnect(request: Request) -> bool:
    """Проверить ASGI >= 2.4, где Starlette не слушает `receive` параллельно с потоком."""
    raw = str(request.scope.get('asgi', {}).get('spec_version', '2.0'))
    major, sep, rest = raw.partition('.')
    minor = rest.partition('.')[0]
    if not sep or not major.isdigit() or not minor.isdigit():
        return False
    return (int(major), int(minor)) >= (2, 4)


def _dump_json_line(payload: Mapping[str, Any]) -> str:
    """Сериализовать JSON в одну безопасную строку SSE `data:`."""
    return (
        json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        .replace('\u2028', '\\u2028')
        .replace('\u2029', '\\u2029')
    )


def _format_event_frame(record: RunEventRecord, *, conversation_id: str) -> str:
    """Собрать SSE-кадр события журнала через закрытый allow-list `dto.serialize_event`."""
    payload = _dump_json_line(serialize_event(record, conversation_id=conversation_id))
    return f'id: {record.seq}\nevent: run.event\ndata: {payload}\n\n'


def _format_end_frame(
    *,
    reason: str,
    run_id: str,
    next_seq: int,
    status: str,
    terminal: bool,
    reconnect: bool,
    code: str | None = None,
) -> str:
    """Собрать управляющий кадр закрытия потока без `id:` (сохраняет `Last-Event-ID`)."""
    body: dict[str, Any] = {
        'reason': reason,
        'run_id': run_id,
        'status': status,
        'next_seq': next_seq,
        'terminal': terminal,
        'reconnect': reconnect,
    }
    if code is not None:
        body['code'] = code
    return f'event: stream.end\ndata: {_dump_json_line(body)}\n\n'


class _ManagedStreamingResponse(StreamingResponse):
    """`StreamingResponse` с жёстким потолком времени отправки и освобождением слота."""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        release_slot: Callable[[], None],
        hard_timeout_seconds: float,
        log_extra: dict[str, object],
        headers: Mapping[str, str],
        media_type: str,
    ) -> None:
        super().__init__(content, headers=headers, media_type=media_type)
        self._release_slot = release_slot
        self._hard_timeout_seconds = hard_timeout_seconds
        self._log_extra = log_extra

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Провести поток в пределах `hard_timeout_seconds` и освободить слот при любом исходе."""
        try:
            async with asyncio.timeout(self._hard_timeout_seconds):
                await super().__call__(scope, receive, send)
        except TimeoutError:
            _log.warning(
                'api: SSE-поток закрыт по жёсткому таймауту отправки',
                extra={
                    **self._log_extra,
                    'reason': 'hard_timeout',
                    'timeout_seconds': self._hard_timeout_seconds,
                },
            )
        except ClientDisconnect:
            _log.debug('api: клиент разорвал SSE-соединение', extra=self._log_extra)
        finally:
            self._release_slot()


def _busy_response(request: Request, *, retry_after: int, run_id: str, user_id: str) -> Response:
    """Отказать `429 too_many_attempts` при исчерпании слотов SSE-потоков."""
    locale = request_locale(request)
    _log.warning(
        'api: лимит одновременных SSE-потоков исчерпан',
        extra={
            'code': 'too_many_attempts',
            'http_status': 429,
            'run_id': run_id,
            'user_id': user_id,
            'retry_after_seconds': retry_after,
        },
    )
    response = error_response(
        429,
        'too_many_attempts',
        translate_error('too_many_attempts', locale),
        params={'retry_after_seconds': retry_after, 'reason': 'stream_limit_exceeded'},
    )
    response.headers['Retry-After'] = str(retry_after)
    return response


@dataclass(slots=True)
class _StreamConfig:
    """Фиксированные параметры одного открытого SSE-потока."""

    request: Request
    actor: AuthenticatedSessionDTO
    run_id: str
    page_limit: int
    auth_source: str
    credential: str | None
    runtime: StreamRuntime
    release_slot: Callable[[], None]


class _RunEventStreamer:
    """Состояние и цикл одного owner-scoped SSE-потока поверх `GetRunSnapshotQuery`."""

    def __init__(
        self,
        config: _StreamConfig,
        *,
        initial_snapshot: RunSnapshot,
        initial_cursor: int,
        initial_fetch_limit: int,
    ) -> None:
        self._cfg = config
        self._policy = config.runtime.policy
        self._clock = config.runtime.clock
        self._sleep = config.runtime.sleep
        self._check_asgi_24 = _supports_asgi_24_disconnect(config.request)

        started_at = self._clock()
        self._deadline_at = started_at + self._policy.max_duration_seconds
        self._next_heartbeat_at = started_at + self._policy.heartbeat_interval
        self._next_auth_at = started_at + self._policy.auth_recheck_interval
        self._next_poll_at = started_at

        self._cursor = initial_cursor
        self._last_status = str(initial_snapshot.run.status)
        self._conversation_id = initial_snapshot.run.conversation_id
        self._emitted = 0
        self._consecutive_errors = 0
        self._idle_interval = self._policy.idle_poll_interval

        self._pending: RunSnapshot | None = initial_snapshot
        self._last_fetch_limit = initial_fetch_limit
        self._closed = False

    def _end_frame(
        self,
        reason: str,
        *,
        terminal: bool = False,
        reconnect: bool = False,
        code: str | None = None,
    ) -> str:
        """Пометить поток завершённым и собрать кадр `stream.end`."""
        self._closed = True
        return _format_end_frame(
            reason=reason,
            run_id=self._cfg.run_id,
            next_seq=self._cursor,
            status=self._last_status,
            terminal=terminal,
            reconnect=reconnect,
            code=code,
        )

    async def _is_disconnected(self) -> bool:
        """Проверить разрыв клиента в ASGI >= 2.4 и залогировать выход."""
        if not self._check_asgi_24 or not await self._cfg.request.is_disconnected():
            return False
        _log.debug(
            'api: клиент отключился от SSE-потока',
            extra={'run_id': self._cfg.run_id, 'user_id': self._cfg.actor.user_id, 'cursor': self._cursor},
        )
        self._closed = True
        return True

    def _next_poll_delay(self) -> float:
        """Пауза следующего опроса: чаще для `running`, с backoff для ожидания."""
        if self._last_status == 'running':
            return self._policy.active_poll_interval
        return self._idle_interval

    async def _emit_pending_snapshot(self) -> AsyncIterator[str]:
        """Отдать события очередного снимка и обновить расписание опроса."""
        snapshot = self._pending
        if snapshot is None:
            return
        self._pending = None
        self._last_status = str(snapshot.run.status)
        self._conversation_id = snapshot.run.conversation_id

        for record in snapshot.events:
            if await self._is_disconnected():
                return
            self._cursor = max(self._cursor, record.seq)
            self._emitted += 1
            self._next_heartbeat_at = self._clock() + self._policy.heartbeat_interval
            yield _format_event_frame(record, conversation_id=self._conversation_id)
            if self._emitted >= self._policy.max_events_per_stream:
                _log.debug(
                    'api: SSE-поток достиг лимита событий',
                    extra={
                        'run_id': self._cfg.run_id,
                        'user_id': self._cfg.actor.user_id,
                        'reason': 'max_events',
                        'emitted': self._emitted,
                        'cursor': self._cursor,
                    },
                )
                yield self._end_frame('max_events', reconnect=True)
                return

        drained_page = len(snapshot.events) < self._last_fetch_limit
        if snapshot.run.is_terminal and drained_page:
            _log.debug(
                'api: SSE-поток завершён на терминальном запуске',
                extra={
                    'run_id': self._cfg.run_id,
                    'user_id': self._cfg.actor.user_id,
                    'reason': 'terminal',
                    'status': self._last_status,
                    'emitted': self._emitted,
                    'cursor': self._cursor,
                },
            )
            yield self._end_frame('terminal', terminal=True, reconnect=False)
            return

        self._schedule_next_poll(had_events=bool(snapshot.events), drained_page=drained_page)

    def _schedule_next_poll(self, *, had_events: bool, drained_page: bool) -> None:
        """Обновить время следующего чтения журнала с адаптивным backoff."""
        now = self._clock()
        if had_events:
            self._idle_interval = self._policy.idle_poll_interval
            self._next_poll_at = now if not drained_page else now + self._next_poll_delay()
            return
        delay = self._next_poll_delay()
        if self._last_status != 'running':
            self._idle_interval = min(self._idle_interval * 2.0, self._policy.max_poll_interval)
        self._next_poll_at = now + delay

    async def _recheck_auth_frame(self) -> str | None:
        """Выполнить периодическую перепроверку авторизации и вернуть `stream.end` при отказе."""
        outcome = await _recheck_authorization(
            auth_source=self._cfg.auth_source,
            credential=self._cfg.credential,
            expected_user_id=self._cfg.actor.user_id,
        )
        self._next_auth_at = self._clock() + self._policy.auth_recheck_interval
        if outcome == 'ok':
            return None
        if outcome == 'unauthorized':
            _log.warning(
                'api: SSE-поток закрыт после отзыва авторизации',
                extra={
                    'run_id': self._cfg.run_id,
                    'user_id': self._cfg.actor.user_id,
                    'code': 'unauthenticated',
                    'reason': 'unauthorized',
                },
            )
            return self._end_frame('unauthorized', reconnect=False, code='unauthenticated')
        _log.warning(
            'api: SSE-поток закрыт из-за недоступности проверки авторизации',
            extra={
                'run_id': self._cfg.run_id,
                'user_id': self._cfg.actor.user_id,
                'code': 'api_unavailable',
                'reason': 'unavailable',
            },
        )
        return self._end_frame('unavailable', reconnect=True, code='api_unavailable')

    async def _poll_journal_frame(self) -> str | None:
        """Прочитать следующую страницу журнала; вернуть `stream.end`, если поток завершается."""
        remaining_budget = self._policy.max_events_per_stream - self._emitted
        self._last_fetch_limit = min(self._cfg.page_limit, remaining_budget)
        try:
            container = _reads.get_app_container()
            self._pending = await container.get_run_snapshot_query.execute(
                run_id=self._cfg.run_id,
                actor_user_id=self._cfg.actor.user_id,
                after_seq=self._cursor,
                limit=self._last_fetch_limit,
            )
            self._consecutive_errors = 0
            return None
        except NotFoundError, ForbiddenError:
            _log.warning(
                'api: SSE-поток потерял доступ к запуску',
                extra={
                    'run_id': self._cfg.run_id,
                    'user_id': self._cfg.actor.user_id,
                    'code': 'not_found',
                    'reason': 'not_found',
                },
            )
            return self._end_frame('not_found', reconnect=False, code='not_found')
        except ApplicationError as exc:
            if exc.http_status == HTTPStatus.UNAUTHORIZED:
                _log.warning(
                    'api: SSE-поток получил отказ аутентификации',
                    extra={
                        'run_id': self._cfg.run_id,
                        'user_id': self._cfg.actor.user_id,
                        'code': 'unauthenticated',
                        'reason': 'unauthorized',
                    },
                )
                return self._end_frame('unauthorized', reconnect=False, code='unauthenticated')
            return self._record_transient_error(code=exc.code)
        except Exception as exc:  # noqa: BLE001 - контролируемый backoff внутри SSE-цикла
            return self._record_transient_error(error_type=type(exc).__name__)

    def _record_transient_error(
        self,
        *,
        code: str | None = None,
        error_type: str | None = None,
    ) -> str | None:
        """Увеличить счётчик транзиентных ошибок и либо закрыть поток, либо задать backoff."""
        self._consecutive_errors += 1
        extra: dict[str, object] = {
            'run_id': self._cfg.run_id,
            'user_id': self._cfg.actor.user_id,
            'attempt': self._consecutive_errors,
        }
        if code is not None:
            extra['code'] = code
        if error_type is not None:
            extra['error_type'] = error_type
        _log.warning('api: сбой чтения журнала в SSE-потоке', extra=extra)

        if self._consecutive_errors >= self._policy.max_consecutive_errors:
            _log.error(
                'api: SSE-поток закрыт после исчерпания попыток чтения',
                extra={
                    'run_id': self._cfg.run_id,
                    'user_id': self._cfg.actor.user_id,
                    'code': 'api_unavailable',
                    'reason': 'unavailable',
                    'attempts': self._consecutive_errors,
                },
            )
            return self._end_frame('unavailable', reconnect=True, code='api_unavailable')

        backoff = min(self._policy.error_backoff_seconds * self._consecutive_errors, self._policy.max_poll_interval)
        self._next_poll_at = self._clock() + backoff
        return None

    async def _step_timers(self) -> AsyncIterator[str]:
        """Обработать сработавшие таймеры: потолок длительности, auth, heartbeat и опрос."""
        now = self._clock()
        if now >= self._deadline_at:
            _log.debug(
                'api: SSE-поток достиг лимита длительности',
                extra={
                    'run_id': self._cfg.run_id,
                    'user_id': self._cfg.actor.user_id,
                    'reason': 'max_duration',
                    'emitted': self._emitted,
                    'cursor': self._cursor,
                },
            )
            yield self._end_frame('max_duration', reconnect=True)
            return

        if now >= self._next_auth_at:
            end_frame = await self._recheck_auth_frame()
            if end_frame is not None:
                yield end_frame
                return
            now = self._clock()

        if now >= self._next_heartbeat_at:
            self._next_heartbeat_at = now + self._policy.heartbeat_interval
            yield ': heartbeat\n\n'
            now = self._clock()

        if now >= self._next_poll_at:
            end_frame = await self._poll_journal_frame()
            if end_frame is not None:
                yield end_frame
            return

        wake_at = min(self._deadline_at, self._next_auth_at, self._next_heartbeat_at, self._next_poll_at)
        sleep_for = max(0.0, wake_at - now)
        if sleep_for > 0:
            await self._sleep(sleep_for)

    async def iter_frames(self) -> AsyncIterator[str]:
        """Итерировать SSE-кадры до завершения или отключения клиента."""
        try:
            if self._policy.retry_ms > 0:
                yield f'retry: {self._policy.retry_ms}\n\n'

            while not self._closed:
                if self._pending is not None:
                    async for frame in self._emit_pending_snapshot():
                        yield frame
                    if self._closed:
                        return
                if await self._is_disconnected():
                    return
                async for frame in self._step_timers():
                    yield frame
        except asyncio.CancelledError:
            _log.debug(
                'api: SSE-поток отменён клиентом',
                extra={'run_id': self._cfg.run_id, 'user_id': self._cfg.actor.user_id, 'cursor': self._cursor},
            )
            raise
        finally:
            self._cfg.release_slot()


@_stream_guard
async def stream_run_events(request: Request) -> Response:
    """`GET /runs/{run_id}/stream`: owner-scoped SSE-поток событий журнала запуска."""
    actor = principal(request)
    runtime = _runtime_for(request)
    policy = runtime.policy

    run_id = request.path_params['run_id']
    cursor = _parse_cursor(request)
    page_limit = _parse_page_limit(request, default=policy.default_page_size)
    auth_source, credential = _capture_credential(request)

    if not runtime.gate.try_acquire(actor.user_id):
        return _busy_response(
            request,
            retry_after=policy.busy_retry_after_seconds,
            run_id=run_id,
            user_id=actor.user_id,
        )

    released = False

    def release_once() -> None:
        nonlocal released
        if not released:
            released = True
            runtime.gate.release(actor.user_id)

    first_limit = min(page_limit, policy.max_events_per_stream)
    try:
        container = _reads.get_app_container()
        initial_snapshot = await container.get_run_snapshot_query.execute(
            run_id=run_id,
            actor_user_id=actor.user_id,
            after_seq=cursor,
            limit=first_limit,
        )
    except (NotFoundError, ForbiddenError) as exc:
        release_once()
        raise NotFoundError('Запуск не найден.') from exc
    except BaseException:
        release_once()
        raise

    if request.method == 'HEAD':
        release_once()
        return Response(status_code=200, media_type='text/event-stream', headers=_SSE_HEADERS)

    streamer = _RunEventStreamer(
        _StreamConfig(
            request=request,
            actor=actor,
            run_id=run_id,
            page_limit=page_limit,
            auth_source=auth_source,
            credential=credential,
            runtime=runtime,
            release_slot=release_once,
        ),
        initial_snapshot=initial_snapshot,
        initial_cursor=cursor,
        initial_fetch_limit=first_limit,
    )
    return _ManagedStreamingResponse(
        streamer.iter_frames(),
        release_slot=release_once,
        hard_timeout_seconds=policy.max_duration_seconds + policy.hard_timeout_grace_seconds,
        log_extra={'run_id': run_id, 'user_id': actor.user_id},
        headers=_SSE_HEADERS,
        media_type='text/event-stream',
    )
