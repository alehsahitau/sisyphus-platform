"""Тонкие помощники write-слоя: тело, `Idempotency-Key` и единый отказ.

Аутентификация и формат ошибки не переопределяются: principal приходит из
`api.auth`, а `ApplicationError` сериализуется `api.errors.serialize_write_error`.
Здесь только то, что специфично для POST: обязательный заголовок ключа,
JSON-объект и запрет служебных полей в теле (владелец — только principal,
секреты через API v1 не принимаются).
"""

from __future__ import annotations

import functools
import json
import re
from typing import TYPE_CHECKING, Any

from starlette.responses import JSONResponse

from src.application.errors import ApplicationError
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.api.dto import iso_datetime
from src.ui_reflex.api.errors import request_locale, serialize_write_error
from src.ui_reflex.api.writes.limits import MAX_IDEMPOTENCY_KEY_CHARS, MAX_WRITE_FIELD_CHARS
from src.ui_reflex.auth.http import error_response
from src.ui_reflex.i18n import translate_error

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from starlette.requests import Request
    from starlette.responses import Response

    from src.bootstrap import AppContainer

__all__ = [
    'FORBIDDEN_BODY_FIELDS',
    'IDEMPOTENCY_KEY_PATTERN',
    'WriteRejectionError',
    'app_container',
    'iso_datetime',
    'log_context',
    'optional_string_field',
    'read_idempotency_key',
    'read_json_object',
    'read_optional_json_object',
    'reject_unknown_fields',
    'required_text_field',
    'run_status_value',
    'write_endpoint',
    'write_response',
]

_log = get_logger(__name__)

_NO_STORE = {'Cache-Control': 'no-store'}

#: Порог серверной ошибки: 5xx логируется ERROR, 4xx — WARNING.
_SERVER_ERROR_STATUS = 500

#: Допустимые символы ключа идемпотентности: заголовок должен быть безопасен
#: для логов транспорта и повторной доставки.
IDEMPOTENCY_KEY_PATTERN = re.compile(r'^[A-Za-z0-9._:-]+$')

#: Поля, которые нельзя принимать в теле ни при каких условиях: владелец,
#: контекст графа и кратковременные секреты задаёт сервер.
FORBIDDEN_BODY_FIELDS: frozenset[str] = frozenset({'user_id', 'thread_id', 'run_secrets', 'secrets', 'idempotency_key'})

#: Идентификаторы отказа, которые не являются PII и помогают корреляции.
_LOG_IDENTIFIERS = ('conversation_id', 'run_id', 'proposal_id')


class WriteRejectionError(Exception):
    """Отказ write-границы до вызова сценария либо с подмешанными деталями.

    Отдельный тип нужен там, где HTTP-слой обязан ответить своим кодом
    (`missing_idempotency_key`, `invalid_json`, `busy` при гонке флагов), а не
    поднимать исключение прикладного слоя ради статуса.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        params: dict[str, object] | None = None,
    ) -> None:
        """Зафиксировать статус, машинный код и безопасные параметры отказа."""
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.params = dict(params or {})


def app_container() -> AppContainer:
    """Вернуть контейнер приложения; единственная точка подмены в тестах write-слоя."""
    return get_app_container()


def log_context(request: Request) -> dict[str, object]:
    """Собрать несекретные идентификаторы для лога отказа.

    `user_id` берётся из проверенного principal в scope, путь — только из
    известных path-параметров; тело и ключ идемпотентности не логируются.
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


def write_endpoint(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    """Перевести отказ в единый JSON-ответ и записать событие по уровню."""

    @functools.wraps(handler)
    async def wrapper(request: Request) -> Response:
        locale = request_locale(request)
        try:
            return await handler(request)
        except WriteRejectionError as exc:
            _log.warning(
                'api: запрос отклонён',
                extra={'code': exc.code, 'http_status': exc.status, **log_context(request)},
            )
            return error_response(
                exc.status,
                exc.code,
                translate_error(exc.code, locale),
                params=exc.params or None,
            )
        except ApplicationError as exc:
            if exc.http_status >= _SERVER_ERROR_STATUS:
                _log.error(
                    'api: сбой обработчика',
                    extra={'code': exc.code, 'error_type': type(exc).__name__, **log_context(request)},
                    exc_info=True,
                )
            else:
                _log.warning(
                    'api: запрос отклонён',
                    extra={'code': exc.code, 'http_status': exc.http_status, **log_context(request)},
                )
            return serialize_write_error(exc, locale=locale)
        except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
            _log.error(
                'api: непредвиденный сбой',
                extra={'error_type': type(exc).__name__, **log_context(request)},
                exc_info=True,
            )
            return error_response(500, 'internal', translate_error('internal', locale))

    return wrapper


def write_response(payload: dict[str, Any], *, status_code: int = 200) -> JSONResponse:
    """Ответить JSON-объектом без кэширования: данные принадлежат одному запросу."""
    return JSONResponse(payload, status_code=status_code, headers=_NO_STORE)


async def run_status_value(container: AppContainer, *, user_id: str, run_id: str) -> str | None:
    """Прочитать фактический статус запуска; сбой чтения не ломает ответ.

    Статус — справочное поле ответа: решение/отмена уже зафиксированы durable,
    поэтому отказ чтения даёт `None`, а не 5xx.
    """
    try:
        snapshot = await container.get_run_snapshot_query.execute(
            run_id=run_id,
            actor_user_id=user_id,
            after_seq=-1,
            limit=1,
        )
    except ApplicationError as exc:
        _log.warning(
            'api: статус запуска не прочитан',
            extra={'run_id': run_id, 'user_id': user_id, 'code': exc.code},
        )
        return None
    except Exception as exc:  # noqa: BLE001 - справочное поле не должно ломать write-ответ
        _log.warning(
            'api: статус запуска не прочитан',
            extra={'run_id': run_id, 'user_id': user_id, 'error_type': type(exc).__name__},
        )
        return None
    return snapshot.run.status.value


def read_idempotency_key(request: Request) -> str:
    """Прочитать обязательный `Idempotency-Key` и проверить его форму.

    Raises:
        WriteRejectionError: Ключ отсутствует (400 `missing_idempotency_key`) либо выходит
            за пределы длины/алфавита (400 `invalid_idempotency_key`).
    """
    key = request.headers.get('idempotency-key', '')
    if not key:
        raise WriteRejectionError(400, 'missing_idempotency_key', 'Требуется заголовок Idempotency-Key.')
    if len(key) > MAX_IDEMPOTENCY_KEY_CHARS or IDEMPOTENCY_KEY_PATTERN.fullmatch(key) is None:
        raise WriteRejectionError(
            400,
            'invalid_idempotency_key',
            f'Idempotency-Key: 1–{MAX_IDEMPOTENCY_KEY_CHARS} символов из набора A–Z, a–z, 0–9, . _ : -.',
        )
    return key


async def read_json_object(request: Request) -> dict[str, Any]:
    """Прочитать тело как JSON-объект.

    Raises:
        WriteRejectionError: Тело пустое, не JSON или не объект (400 `invalid_json`).
    """
    raw = await request.body()
    if not raw.strip():
        raise WriteRejectionError(400, 'invalid_json', 'Тело запроса должно быть JSON-объектом.')
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise WriteRejectionError(400, 'invalid_json', 'Тело запроса должно быть JSON-объектом.') from exc
    if not isinstance(payload, dict):
        raise WriteRejectionError(400, 'invalid_json', 'Тело запроса должно быть JSON-объектом.')
    return payload


async def read_optional_json_object(request: Request) -> dict[str, Any]:
    """Прочитать тело, если оно есть: пустое тело — пустой объект, а не отказ."""
    if not (await request.body()).strip():
        return {}
    return await read_json_object(request)


def reject_unknown_fields(payload: dict[str, Any], allowed: Collection[str]) -> None:
    """Отклонить поля вне allow-list и служебные поля тела.

    Raises:
        WriteRejectionError: 422 `invalid_command`, `params.reason='unsupported_field'`
            и список полей.
    """
    unknown = sorted((set(payload) - set(allowed)) | (set(payload) & FORBIDDEN_BODY_FIELDS))
    if unknown:
        raise WriteRejectionError(
            422,
            'invalid_command',
            'Тело содержит неподдерживаемые поля.',
            params={'reason': 'unsupported_field', 'fields': unknown},
        )


def required_text_field(payload: dict[str, Any], name: str, *, limit: int) -> str:
    """Вернуть обязательный текст без правки содержимого.

    Пустой текст и превышение формы — отказ до сценария: серверная проверка
    повторяет ту же границу, поэтому клиент получает один и тот же код.

    Raises:
        WriteRejectionError: 422 `invalid_command` с `reason` `empty_text`/`text_too_long`.
    """
    raw = payload.get(name)
    if not isinstance(raw, str) or not raw.strip():
        raise WriteRejectionError(
            422,
            'invalid_command',
            f'Поле {name} обязательно и не может быть пустым.',
            params={'reason': 'empty_text', 'field': name},
        )
    if len(raw) > limit:
        raise WriteRejectionError(
            422,
            'invalid_command',
            f'Поле {name} длиннее {limit} символов: сократите его.',
            params={'reason': 'text_too_long', 'field': name, 'limit': limit},
        )
    return raw


def optional_string_field(
    payload: dict[str, Any],
    name: str,
    *,
    limit: int = MAX_WRITE_FIELD_CHARS,
) -> str:
    """Вернуть необязательную строку тела без окружающих пробелов.

    Raises:
        WriteRejectionError: 422 `invalid_command` с `reason` `invalid_field` (не строка)
            или `text_too_long` (длиннее `limit`).
    """
    raw = payload.get(name)
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise WriteRejectionError(
            422,
            'invalid_command',
            f'Поле {name} должно быть строкой.',
            params={'reason': 'invalid_field', 'field': name},
        )
    value = raw.strip()
    if len(value) > limit:
        raise WriteRejectionError(
            422,
            'invalid_command',
            f'Поле {name} длиннее {limit} символов.',
            params={'reason': 'text_too_long', 'field': name, 'limit': limit},
        )
    return value
