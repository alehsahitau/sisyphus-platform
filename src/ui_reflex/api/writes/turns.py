"""`POST /conversations/{id}/turns`: приём хода с обязательным `Idempotency-Key`.

Приём синхронен: запуск и вход фиксируются до ответа, поэтому состояния
«в обработке» нет и `425` не эмитится — повтор ключа возвращает тот же запуск.
HTTP-слой проверяет только форму и пределы; агент, провайдер и ACL разрешает
`ResolveAgentSelectionUseCase` внутри сценария приёма.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.errors import ApplicationError
from src.application.llm.capabilities import ALLOWED_REASONING_EFFORTS, normalize_reasoning_level
from src.application.shared.dto import SubmitTurnCommand
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import principal
from src.ui_reflex.api.writes.common import (
    WriteRejectionError,
    app_container,
    optional_string_field,
    read_idempotency_key,
    read_json_object,
    reject_unknown_fields,
    required_text_field,
    write_endpoint,
    write_response,
)
from src.ui_reflex.api.writes.limits import MAX_TURN_PROMPT_CHARS

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

    from src.application.runs.dto import RunRecord

__all__ = ['post_turn']

_log = get_logger(__name__)

#: Разрешённые поля тела хода; `user_id`/`thread_id`/секреты задаёт сервер.
_ALLOWED_FIELDS = frozenset({'text', 'model', 'agent', 'reasoning', 'command'})

#: Сколько последних сообщений читать ради `message_id` приёма.
_ACCEPTED_MESSAGE_PAGE = 20


@write_endpoint
async def post_turn(request: Request) -> Response:
    """Принять ход в разговор из пути и вернуть факт приёма."""
    session = principal(request)
    key = read_idempotency_key(request)
    payload = await read_json_object(request)
    reject_unknown_fields(payload, _ALLOWED_FIELDS)
    text = required_text_field(payload, 'text', limit=MAX_TURN_PROMPT_CHARS)
    conversation_id = str(request.path_params.get('conversation_id') or '')
    # thread_id равен conversation_id: серверный инвариант, клиент его не задаёт.
    command = SubmitTurnCommand(
        user_id=session.user_id,
        user_role=session.role,
        conversation_id=conversation_id,
        thread_id=conversation_id,
        prompt=text,
        command=optional_string_field(payload, 'command') or None,
        modes=_modes(payload) or None,
        idempotency_key=key,
    )
    container = app_container()
    record = await container.accept_turn_use_case.execute(command)
    message_id = await _accepted_message_id(record, user_id=session.user_id)
    return write_response(
        {
            'ok': True,
            'conversation_id': record.conversation_id,
            'run_id': record.run_id,
            'message_id': message_id,
            'status': record.status.value,
            'required_credentials': list(record.required_credentials),
        }
    )


def _modes(payload: dict[str, object]) -> dict[str, str]:
    """Собрать клиентские пикеры, оставив только непустые значения."""
    modes: dict[str, str] = {}
    for name in ('model', 'agent'):
        value = optional_string_field(payload, name)
        if value:
            modes[name] = value
    reasoning = normalize_reasoning_level(optional_string_field(payload, 'reasoning'))
    if reasoning:
        if reasoning not in ALLOWED_REASONING_EFFORTS:
            raise WriteRejectionError(
                422,
                'invalid_command',
                'Уровень reasoning: auto, none, minimal, low, medium, high, xhigh или max.',
                params={'reason': 'invalid_field', 'field': 'reasoning'},
            )
        modes['reasoning'] = reasoning
    return modes


async def _accepted_message_id(record: RunRecord, *, user_id: str) -> str | None:
    """Найти id пользовательского сообщения, записанного транзакцией приёма.

    `RunRecord` не несёт `message_id` (сообщение принадлежит истории, а не
    запуску), поэтому id читается одной страницей сразу после приёма. Сбой
    чтения не отменяет приём: поле остаётся `None` и клиент возьмёт историю.
    """
    container = app_container()
    try:
        page = await container.get_conversation_page_query.execute(
            user_id=user_id,
            conversation_id=record.conversation_id,
            limit=_ACCEPTED_MESSAGE_PAGE,
        )
    except ApplicationError as exc:
        _log.warning(
            'api: сообщение хода не прочитано',
            extra={
                'run_id': record.run_id,
                'conversation_id': record.conversation_id,
                'code': exc.code,
            },
        )
        return None
    except Exception as exc:  # noqa: BLE001 - справочное поле не отменяет приём
        _log.warning(
            'api: сообщение хода не прочитано',
            extra={
                'run_id': record.run_id,
                'conversation_id': record.conversation_id,
                'error_type': type(exc).__name__,
            },
        )
        return None
    for message in reversed(page.messages):
        if message.role == 'user' and message.run_id == record.run_id:
            return message.message_id
    _log.warning(
        'api: сообщение хода не найдено в странице истории',
        extra={'run_id': record.run_id, 'conversation_id': record.conversation_id},
    )
    return None
