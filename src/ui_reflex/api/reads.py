"""Обработчики read-эндпоинтов `/api/v1`.

Каждый обработчик сначала получает проверенный principal из scope, затем
вызывает прикладной запрос. Единый отказ и формат ошибки — `errors.py`;
unexpected-сбой логируется ERROR и не раскрывает деталей.
"""

from __future__ import annotations

import functools
from http import HTTPStatus
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, Response

from src.application.errors import ApplicationError, InvalidCommandError
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY, principal
from src.ui_reflex.api.dto import (
    serialize_conversation,
    serialize_conversation_summary,
    serialize_event,
    serialize_me,
    serialize_message,
    serialize_proposal,
    serialize_run,
    serialize_state,
)
from src.ui_reflex.api.errors import application_error_response, request_locale
from src.ui_reflex.api.limits import DEFAULT_CONVERSATION_PAGE, DEFAULT_EVENT_PAGE, DEFAULT_RUN_PAGE
from src.ui_reflex.api.view import build_view, capabilities_payload, etag_value, view_locale
from src.ui_reflex.auth.http import error_response

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.requests import Request

__all__ = [
    'get_capabilities',
    'get_conversation_messages',
    'get_conversation_snapshot',
    'get_conversation_state',
    'get_conversation_view',
    'get_me',
    'get_run',
    'get_run_events',
    'list_conversations',
    'list_runs',
]

_log = get_logger(__name__)

#: Порог серверной ошибки: 5xx логируется ERROR, 4xx — WARNING.
_SERVER_ERROR_STATUS = 500

#: Идентификаторы отказа, которые не являются PII и помогают корреляции.
_LOG_IDENTIFIERS = ('conversation_id', 'run_id')


def _log_context(request: Request) -> dict[str, object]:
    """Собрать несекретные идентификаторы для лога отказа.

    `user_id` берётся из проверенного principal в scope, путь — только из
    известных path-параметров; тело, query-string и тексты не логируются.
    """
    context: dict[str, object] = {}
    session = request.scope.get('state', {}).get(PRINCIPAL_SCOPE_KEY)
    if session is not None:
        context['user_id'] = str(getattr(session, 'user_id', ''))
    for name in _LOG_IDENTIFIERS:
        value = request.path_params.get(name)
        if value:
            context[name] = str(value)
    return context


def _read(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    """Перевести `ApplicationError` в единый JSON-ответ и залогировать отказ."""

    @functools.wraps(handler)
    async def wrapper(request: Request) -> Response:
        try:
            return await handler(request)
        except ApplicationError as exc:
            if exc.http_status >= _SERVER_ERROR_STATUS:
                _log.error(
                    'api: сбой обработчика',
                    extra={'code': exc.code, 'error_type': type(exc).__name__, **_log_context(request)},
                    exc_info=True,
                )
            else:
                _log.warning(
                    'api: запрос отклонён',
                    extra={'code': exc.code, 'http_status': exc.http_status, **_log_context(request)},
                )
            return application_error_response(exc, locale=request_locale(request))
        except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
            _log.error(
                'api: непредвиденный сбой',
                extra={'error_type': type(exc).__name__, **_log_context(request)},
                exc_info=True,
            )
            return error_response(500, 'internal', 'Внутренняя ошибка. Попробуйте ещё раз.')

    return wrapper


def _int_param(request: Request, name: str, default: int) -> int:
    """Прочитать целочисленный query-параметр либо вернуть значение по умолчанию."""
    raw = request.query_params.get(name)
    if raw is None or raw == '':
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise InvalidCommandError(
            f'Параметр {name} должен быть целым числом.',
            details={'reason': 'invalid_pagination', name: raw},
        ) from exc


def _optional_int_param(request: Request, name: str) -> int | None:
    """Прочитать необязательный целочисленный query-параметр."""
    raw = request.query_params.get(name)
    if raw is None or raw == '':
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise InvalidCommandError(
            f'Параметр {name} должен быть целым числом.',
            details={'reason': 'invalid_pagination', name: raw},
        ) from exc


@_read
async def get_me(request: Request) -> Response:
    """`GET /me`: поля проверенного principal."""
    return JSONResponse(serialize_me(principal(request)))


@_read
async def get_capabilities(request: Request) -> Response:
    """`GET /capabilities`: версии, лимиты и фичи машинного контракта."""
    principal(request)
    return JSONResponse(capabilities_payload())


@_read
async def get_conversation_view(request: Request) -> Response:
    """`GET /conversations/{id}/view`: готовое к отображению состояние разговора.

    `ETag` равен `view_cursor` в кавычках; совпавший `If-None-Match` даёт `304`
    без тела, поэтому поллинг без изменений не собирает ленту заново.
    """
    conversation_id = request.path_params.get('conversation_id', '')
    actor = principal(request)
    locale = view_locale(request.query_params.get('locale'), actor.locale)
    message_limit = _int_param(request, 'message_limit', DEFAULT_CONVERSATION_PAGE)
    container = get_app_container()
    result = await build_view(
        conversation_id=conversation_id,
        actor_user_id=actor.user_id,
        locale=locale,
        message_limit=message_limit,
        if_none_match=request.headers.get('if-none-match', ''),
        state_query=container.get_conversation_state_query,
        snapshot_query=container.get_conversation_snapshot_query,
        run_query=container.get_conversation_run_query,
        run_snapshot_query=container.get_run_snapshot_query,
    )
    headers = {'ETag': etag_value(result.cursor)}
    if result.status == HTTPStatus.NOT_MODIFIED or result.body is None:
        return Response(status_code=HTTPStatus.NOT_MODIFIED, headers=headers)
    return JSONResponse(result.body, headers=headers)


@_read
async def list_conversations(request: Request) -> Response:
    """`GET /conversations`: последние разговоры с позицией истории."""
    limit = _int_param(request, 'limit', DEFAULT_CONVERSATION_PAGE)
    summaries = await get_app_container().list_conversation_summaries_query.execute(
        actor_user_id=principal(request).user_id,
        limit=limit,
    )
    return JSONResponse(
        {
            'ok': True,
            'limit': limit,
            'conversations': [serialize_conversation_summary(item) for item in summaries],
        }
    )


@_read
async def get_conversation_state(request: Request) -> Response:
    """`GET /conversations/{id}/state`: композитное состояние (W6)."""
    conversation_id = request.path_params.get('conversation_id', '')
    state = await get_app_container().get_conversation_state_query.execute(
        conversation_id=conversation_id,
        actor_user_id=principal(request).user_id,
    )
    return JSONResponse(serialize_state(state))


@_read
async def get_conversation_snapshot(request: Request) -> Response:
    """`GET /conversations/{id}/snapshot`: согласованный снимок разговора."""
    conversation_id = request.path_params.get('conversation_id', '')
    message_limit = _int_param(request, 'message_limit', DEFAULT_CONVERSATION_PAGE)
    event_limit = _int_param(request, 'event_limit', DEFAULT_EVENT_PAGE)
    after_seq = _int_param(request, 'after_seq', -1)
    snapshot = await get_app_container().get_conversation_snapshot_query.execute(
        conversation_id=conversation_id,
        actor_user_id=principal(request).user_id,
        message_limit=message_limit,
        event_limit=event_limit,
        after_seq=after_seq,
    )
    return JSONResponse(
        {
            'ok': True,
            'conversation': serialize_conversation(snapshot.conversation),
            'updated_at': serialize_conversation(snapshot.conversation)['updated_at'],
            'message_seq': snapshot.message_seq,
            'deleted': False,
            'messages': [serialize_message(item) for item in snapshot.messages],
            'messages_page': {
                'limit': message_limit,
                'has_more': snapshot.has_more_messages,
                'next_before_seq': snapshot.next_before_seq,
            },
            'active_run': serialize_run(snapshot.active_run) if snapshot.active_run is not None else None,
            'latest_run': serialize_run(snapshot.latest_run) if snapshot.latest_run is not None else None,
            'events': [
                serialize_event(event, conversation_id=snapshot.conversation.conversation_id)
                for event in snapshot.events
            ],
            'next_seq': snapshot.next_seq,
            'pending_proposals': [serialize_proposal(item) for item in snapshot.pending_proposals],
            'queue_count': snapshot.queue_count,
        }
    )


@_read
async def get_conversation_messages(request: Request) -> Response:
    """`GET /conversations/{id}/messages`: курсорная страница истории."""
    conversation_id = request.path_params.get('conversation_id', '')
    before_seq = _optional_int_param(request, 'before_seq')
    limit = _int_param(request, 'limit', DEFAULT_CONVERSATION_PAGE)
    page = await get_app_container().get_conversation_messages_query.execute(
        conversation_id=conversation_id,
        actor_user_id=principal(request).user_id,
        before_seq=before_seq,
        limit=limit,
    )
    return JSONResponse(
        {
            'ok': True,
            'conversation_id': page.conversation_id,
            'messages': [serialize_message(item) for item in page.messages],
            'messages_page': {
                'limit': limit,
                'has_more': page.has_more,
                'next_before_seq': page.next_before_seq,
            },
            'message_seq': page.message_seq,
        }
    )


@_read
async def list_runs(request: Request) -> Response:
    """`GET /runs`: история запусков пользователя."""
    limit = _int_param(request, 'limit', DEFAULT_RUN_PAGE)
    runs = await get_app_container().list_runs_query.execute(user_id=principal(request).user_id, limit=limit)
    return JSONResponse({'ok': True, 'limit': limit, 'runs': [serialize_run(item) for item in runs]})


@_read
async def get_run(request: Request) -> Response:
    """`GET /runs/{id}`: run-объект владельца."""
    run_id = request.path_params.get('run_id', '')
    run = await get_app_container().get_run_query.execute(
        run_id=run_id,
        actor_user_id=principal(request).user_id,
    )
    return JSONResponse({'ok': True, 'run': serialize_run(run)})


@_read
async def get_run_events(request: Request) -> Response:
    """`GET /runs/{id}/events`: журнал событий владельца с курсором."""
    run_id = request.path_params.get('run_id', '')
    after_seq = _int_param(request, 'after_seq', -1)
    limit = _int_param(request, 'limit', DEFAULT_EVENT_PAGE)
    snapshot = await get_app_container().get_run_snapshot_query.execute(
        run_id=run_id,
        actor_user_id=principal(request).user_id,
        after_seq=after_seq,
        limit=limit,
    )
    return JSONResponse(
        {
            'ok': True,
            'run_id': run_id,
            'events': [
                serialize_event(event, conversation_id=snapshot.run.conversation_id) for event in snapshot.events
            ],
            'next_seq': snapshot.next_seq,
        }
    )
