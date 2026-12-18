"""HTTP-граница сессии: HttpOnly-cookie и CSRF-барьер.

Почему отдельные роуты, а не state-события: токен сессии не должен попадать в
JS. `rx.Cookie` синхронизируется через state-дельты (`document.cookie`), поэтому
любой XSS читает credential. Здесь токен выдаёт и удаляет только сервер через
`Set-Cookie` с `HttpOnly`, а браузер переподключает Socket.IO после reload —
новый handshake приносит cookie, который читает `self.router.headers.cookie`.

CSRF: `SameSite=Lax` + обязательный кастомный заголовок `X-Sisyphus-CSRF`
(кросс-сайтовый браузер не поставит его без preflight) + сверка `Origin` с тем же
allowlist, что и CORS. Роуты подключены через `api_transformer` и живут на том же
origin, что UI (единственный backend-порт).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from src.application.errors import (
    InvalidEmailError,
    InvalidResetTokenError,
    InvalidUsernameError,
    MailNotConfiguredError,
    RegistrationDisabledError,
    SpeechRejectedError,
    SpeechUnavailableError,
    TooManyAttemptsError,
    UsernameTakenError,
    WeakPasswordError,
)
from src.application.identity.password_reset import safe_next_path
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.api import api_app
from src.ui_reflex.auth.bearer import ApiTokenAuthMiddleware
from src.ui_reflex.auth.body_limit import AuthBodyLimitMiddleware
from src.ui_reflex.auth.http import (
    CSRF_HEADER,
    SESSION_COOKIE,
    SESSION_COOKIE_INSECURE,
    SESSION_MAX_AGE,
    cookie_secure,
    error_response,
    read_session_cookie,
    retry_after,
    same_origin,
    session_cookie_name,
)
from src.ui_reflex.runtime.framework_config import allowed_origins
from src.ui_reflex.runtime.static_cache import StaticCacheMiddleware
from src.ui_reflex.runtime.upload_guard import UploadSizeLimitMiddleware

if TYPE_CHECKING:
    from datetime import datetime

    from starlette.requests import Request

__all__ = ['CSRF_HEADER', 'SESSION_COOKIE', 'auth_app', 'read_session_cookie', 'session_cookie_name']

_log = get_logger(__name__)

#: Последний результат readiness: логируем переход, а не каждый probe.
_LAST_READY: bool | None = None

#: Последнее расхождение версии схемы: пара `(expected, applied)` либо маркер
#: недоступной версии сборки. Нужно, чтобы 30-секундный probe не спамил лог.
_LAST_SCHEMA_MISMATCH: tuple[str | None, str | None] | None = None

#: Совместимые имена: обработчики ниже используют исторические алиасы.
_cookie_secure = cookie_secure
_same_origin = same_origin
_error = error_response
_retry_after = retry_after


async def _json_body(request: Request) -> dict[str, object]:
    """Прочитать JSON-тело без падения на мусоре: дальше работает валидация полей."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - не-JSON тело обрабатывается как пустой ввод
        return {}
    return payload if isinstance(payload, dict) else {}


def _issue_cookie(response: JSONResponse, token: str) -> None:
    """Выдать HttpOnly-cookie с той же политикой, что и вход."""
    response.set_cookie(
        session_cookie_name(),
        token,
        max_age=SESSION_MAX_AGE,
        path='/',
        httponly=True,
        secure=_cookie_secure(),
        samesite='lax',
    )


def _drop_cookie(response: JSONResponse) -> None:
    """Удалить cookie обеих транспортных политик."""
    for name in (SESSION_COOKIE, SESSION_COOKIE_INSECURE):
        response.delete_cookie(name, path='/', httponly=True, secure=_cookie_secure(), samesite='lax')


async def _authenticate_credentials(request: Request) -> Response:
    """Проверить пароль и выдать HttpOnly-cookie с opaque-сессией."""
    if not _same_origin(request):
        _log.warning('auth: вход отклонён CSRF-барьером')
        return _error(403, 'csrf_rejected', 'Запрос отклонён.')
    body = await _json_body(request)
    username = str(body.get('username') or '').strip()
    password = str(body.get('password') or '')
    if not username or not password:
        return _error(400, 'invalid_request', 'Введите логин и пароль.')
    try:
        container = get_app_container()
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        session = await container.auth_service.login(username, password)
    except TooManyAttemptsError as exc:
        return _error(429, exc.code, exc.message, retry_after=_retry_after(exc))
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: вход не выполнен', extra={'error_type': type(exc).__name__})
        return _error(503, 'auth_unavailable', 'Сервис авторизации недоступен. Проверьте PostgreSQL и `.env`.')
    if session is None:
        return _error(401, 'invalid_credentials', 'Неверный логин или пароль.')
    response = JSONResponse({'ok': True, 'expires_at': _isoformat(session.expires_at)})
    _issue_cookie(response, session.token)
    _log.info('auth: сессия выдана', extra={'transport': 'http', 'user_id': session.user.user_id})
    return response


async def _register(request: Request) -> Response:  # noqa: PLR0911 - граница HTTP: свой ответ на каждый класс отказа
    """Создать аккаунт и сразу выдать HttpOnly-сессию."""
    if not _same_origin(request):
        _log.warning('auth: регистрация отклонена CSRF-барьером')
        return _error(403, 'csrf_rejected', 'Запрос отклонён.')
    body = await _json_body(request)
    username = str(body.get('username') or '').strip()
    password = str(body.get('password') or '')
    email = str(body.get('email') or '').strip() or None
    container = get_app_container()
    if not container.register_user_use_case.enabled:
        _log.warning('auth: регистрация отклонена флагом конфигурации')
        return _error(403, 'registration_disabled', 'Регистрация на этом стенде недоступна.')
    try:
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        user = await container.register_user_use_case.execute(username, password, email)
    except TooManyAttemptsError as exc:
        return _error(429, exc.code, exc.message, retry_after=_retry_after(exc))
    except (RegistrationDisabledError, UsernameTakenError, WeakPasswordError, InvalidEmailError) as exc:
        return _error(exc.http_status, exc.code, exc.message)
    except InvalidUsernameError as exc:
        return _error(exc.http_status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: регистрация не выполнена', extra={'error_type': type(exc).__name__})
        return _error(503, 'auth_unavailable', 'Сервис регистрации недоступен. Попробуйте позже.')
    try:
        session = await container.auth_service.issue_session(user)
    except Exception as exc:  # noqa: BLE001 - аккаунт создан, сессия — отдельный шаг
        # Регистрация и сессия не одна транзакция: аккаунт остаётся, вход — паролем.
        _log.warning('auth: сессия после регистрации не выдана', extra={'error_type': type(exc).__name__})
        return _error(503, 'auth_unavailable', 'Аккаунт создан, но войти сейчас не удалось. Войдите паролем.')
    response = JSONResponse({'ok': True, 'expires_at': _isoformat(session.expires_at)}, status_code=201)
    _issue_cookie(response, session.token)
    _log.info('auth: сессия выдана после регистрации', extra={'transport': 'http', 'user_id': session.user.user_id})
    return response


def _canonical_reset_base_url(request: Request) -> str | None:
    """Канонический origin для reset-ссылки, не зависящий от заголовка Host.

    Приоритет — настроенный `UiConfig.brand.public_base_url`. Без него
    принимается только origin запроса, входящий в effective CORS/CSRF
    allowlist: подмена `Host` иначе увела бы ссылку восстановления на чужой
    домен.
    """
    from src.infrastructure.config.ui import UiConfig  # noqa: PLC0415 - конфиг читается на границе запроса

    public = UiConfig.load().brand.public_base_url.strip()
    if public:
        return public
    url = request.url
    candidate = f'{url.scheme}://{url.netloc}'
    return candidate if candidate in allowed_origins() else None


async def _request_password_reset(request: Request) -> Response:  # noqa: PLR0911 - граница HTTP: свой ответ на каждый отказ
    """Запросить ссылку восстановления с единым ответом для любого аккаунта."""
    if not _same_origin(request):
        _log.warning('auth: запрос восстановления отклонён CSRF-барьером')
        return _error(403, 'csrf_rejected', 'Запрос отклонён.')
    base_url = _canonical_reset_base_url(request)
    if base_url is None:
        _log.warning('auth: запрос восстановления отклонён: origin вне allowlist')
        return _error(400, 'invalid_request', 'Некорректный адрес приложения.')
    body = await _json_body(request)
    identifier = str(body.get('identifier') or '').strip()
    next_path = safe_next_path(str(body.get('next') or ''))
    container = get_app_container()
    use_case = container.request_password_reset_use_case
    # Проверка почты до инициализации рантайма: недоступная доставка не должна
    # зависеть от состояния БД и не становится оракулом существования аккаунта.
    if not use_case.mail_available:
        return _error(503, 'mail_not_configured', 'Отправка писем не настроена. Обратитесь к администратору.')
    try:
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        result = await use_case.execute(identifier, base_url=base_url, next_path=next_path)
    except TooManyAttemptsError as exc:
        return _error(429, exc.code, exc.message, retry_after=_retry_after(exc))
    except MailNotConfiguredError as exc:
        return _error(exc.http_status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: запрос восстановления не выполнен', extra={'error_type': type(exc).__name__})
        return _error(503, 'auth_unavailable', 'Сервис восстановления недоступен. Попробуйте позже.')
    payload: dict[str, object] = {'ok': True}
    if result.dev_reset_url is not None:
        # Только стенд без почты: URL содержит токен и не логируется.
        payload['dev_reset_url'] = result.dev_reset_url
    return JSONResponse(payload)


async def _reset_password(request: Request) -> Response:
    """Сменить пароль по одноразовому токену и снять cookie текущей сессии."""
    if not _same_origin(request):
        _log.warning('auth: сброс пароля отклонён CSRF-барьером')
        return _error(403, 'csrf_rejected', 'Запрос отклонён.')
    body = await _json_body(request)
    token = str(body.get('token') or '').strip()
    password = str(body.get('password') or '')
    container = get_app_container()
    try:
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        await container.reset_password_use_case.execute(token, password)
    except TooManyAttemptsError as exc:
        return _error(429, exc.code, exc.message, retry_after=_retry_after(exc))
    except (InvalidResetTokenError, WeakPasswordError) as exc:
        return _error(exc.http_status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: сброс пароля не выполнен', extra={'error_type': type(exc).__name__})
        return _error(503, 'auth_unavailable', 'Сервис восстановления недоступен. Попробуйте позже.')
    response = JSONResponse({'ok': True})
    # Все сессии отозваны на сервере; cookie текущего браузера удаляем, чтобы
    # пользователь вошёл новым паролем, а не остался с мёртвым токеном.
    _drop_cookie(response)
    return response


async def _logout(request: Request) -> Response:
    """Отозвать сессию на сервере и удалить cookie."""
    if not _same_origin(request):
        _log.warning('auth: выход отклонён CSRF-барьером')
        return _error(403, 'csrf_rejected', 'Запрос отклонён.')
    token = read_session_cookie(request.headers.get('cookie') or '')
    user_id = ''
    if token:
        container = get_app_container()
        try:
            # resolve до отзыва даёт owner для INFO и тот же principal, что у
            # остальных роутов; недоступность сервера = отзыв не подтверждён.
            principal = await container.auth_service.resolve(token)
            user_id = principal.user_id if principal is not None else ''
            await container.auth_service.logout(token)
        except Exception as exc:  # noqa: BLE001 - ошибка отзыва не должна выглядеть успехом
            extra = {'error_type': type(exc).__name__}
            if user_id:
                extra['user_id'] = user_id
            _log.warning('auth: сессия не отозвана', extra=extra)
            # Cookie не удаляем: иначе локальный выход расходится с серверной
            # сессией, и другая вкладка продолжит работать без объяснения.
            return _error(503, 'auth_unavailable', 'Не удалось завершить сессию на сервере. Повторите выход.')
    response = JSONResponse({'ok': True})
    _drop_cookie(response)
    _log.info('auth: сессия завершена', extra={'user_id': user_id} if user_id else {})
    return response


def _isoformat(moment: datetime) -> str:
    """ISO-строка без секретов (для UI-подсказки)."""
    return moment.isoformat()


async def _healthz(_request: Request) -> JSONResponse:
    """Процесс отвечает на HTTP (без проверки зависимостей)."""
    return JSONResponse({'status': 'ok'})


@dataclass(frozen=True, slots=True)
class _ReadinessProbe:
    """Результат одного probe без привязки к логированию переходов.

    Attributes:
        ready: Готовность отдавать трафик.
        error: Исключение инфраструктуры/БД (лог с трейсом), либо `None`.
        build_error: Причина недоступности версии сборки (`SchemaVersionError`).
        expected: Ожидаемая версия схемы; заполнена, когда БД и схема живы.
        applied: Фактическая версия ledger.
        schema_mismatch: Версии разошлись — это ошибка выкладки, а не сбой БД.
    """

    ready: bool
    error: BaseException | None = None
    build_error: str | None = None
    expected: str | None = None
    applied: str | None = None
    schema_mismatch: bool = False


async def _probe_readiness() -> _ReadinessProbe:
    """Проверить БД, обязательные таблицы и совпадение версии схемы."""
    try:
        handle = await get_app_container().ensure_runtime_ready(
            check_llm_provider=False,
            run_startup_maintenance=False,
        )
        if not await handle.ping() or not await handle.schema_ready():
            return _ReadinessProbe(ready=False)
        status = await handle.schema_version_status()
    except Exception as exc:  # noqa: BLE001 - probe отвечает статусом, а не трейсом
        return _ReadinessProbe(ready=False, error=exc)
    if status.error is not None:
        return _ReadinessProbe(ready=False, build_error=status.error)
    return _ReadinessProbe(
        ready=status.matches,
        expected=status.expected,
        applied=status.applied,
        schema_mismatch=not status.matches,
    )


def _log_probe_failure(probe: _ReadinessProbe) -> bool:
    """Залогировать отказ БД, сборки или версии схемы; вернуть признак обработки."""
    global _LAST_SCHEMA_MISMATCH  # noqa: PLW0603 - переход состояния процесса, а не запроса
    if probe.error is not None:
        if _LAST_READY is not False:
            _log.error(
                'readiness probe завершился ошибкой',
                extra={'error_type': type(probe.error).__name__},
                exc_info=probe.error,
            )
        _LAST_SCHEMA_MISMATCH = None
        return True
    if probe.build_error is not None:
        build_marker: tuple[str | None, str | None] = ('build_version_unknown', probe.build_error)
        if build_marker != _LAST_SCHEMA_MISMATCH:
            _log.error(
                'readiness: версия схемы сборки не определена',
                extra={'error_type': 'SchemaVersionError', 'detail': probe.build_error},
            )
            _LAST_SCHEMA_MISMATCH = build_marker
        return True
    if probe.schema_mismatch:
        # Миграции применяются расширением схемы до деплоя кода: расхождение
        # версий — ошибка выкладки, пока release не приведёт ledger к сборке.
        schema_marker = (probe.expected, probe.applied)
        if schema_marker != _LAST_SCHEMA_MISMATCH:
            _log.error(
                'readiness: версия схемы БД не совпадает со сборкой',
                extra={'expected': probe.expected, 'applied': probe.applied},
            )
            _LAST_SCHEMA_MISMATCH = schema_marker
        return True
    return False


def _log_readiness(probe: _ReadinessProbe) -> None:
    """Залогировать переходы состояния и запомнить последнее расхождение.

    Probe выполняется каждые 30 секунд, поэтому повтор одного и того же отказа
    не логируется: событие пишется при смене состояния.
    """
    global _LAST_READY, _LAST_SCHEMA_MISMATCH  # noqa: PLW0603 - переход состояния процесса, а не запроса
    if not _log_probe_failure(probe):
        if probe.ready:
            if _LAST_SCHEMA_MISMATCH is not None:
                _log.info('readiness: версия схемы совпала со сборкой')
            _LAST_SCHEMA_MISMATCH = None
            if _LAST_READY is False:
                _log.info('readiness восстановлен')
        else:
            _LAST_SCHEMA_MISMATCH = None
            if _LAST_READY is not False:
                _log.warning('readiness потерян: БД или схема недоступны')
    _LAST_READY = probe.ready


async def _readyz(_request: Request) -> JSONResponse:
    """Готовность: PostgreSQL доступен, схема полна и совпадает со сборкой.

    Проверка не зависит от длины LLM-вызова и не запускает reconcile: probe
    должен отвечать быстро. Первая инициализация контейнера может однократно
    создать bootstrap-пользователя, если он задан в env.
    """
    probe = await _probe_readiness()
    _log_readiness(probe)
    return JSONResponse({'status': 'ready' if probe.ready else 'unavailable'}, status_code=200 if probe.ready else 503)


async def _read_audio_body(request: Request, limit: int) -> bytes:
    """Прочитать тело записи, не доверяя `Content-Length`.

    Стрим обрывается на пределе: иначе клиент без заголовка длины заставил бы
    сервер принять сколько угодно байт до проверки размера.
    """
    declared = request.headers.get('content-length')
    if declared and declared.isdigit() and int(declared) > limit:
        raise SpeechRejectedError('too_large', 'Запись слишком большая.')
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise SpeechRejectedError('too_large', 'Запись слишком большая.')
        chunks.append(chunk)
    return b''.join(chunks)


async def _transcribe(request: Request) -> Response:  # noqa: PLR0911 - граница HTTP: свой ответ на каждый класс отказа
    """Распознать голосовую запись владельца сессии и вернуть текст.

    Роут только читает запись и ничего не пишет: аудио живёт в памяти одного
    запроса, текст попадает в поле ввода и уходит агенту лишь после отправки.
    Инференс блокирует поток, поэтому выполняется в рабочем потоке.
    """
    if not _same_origin(request):
        _log.warning('речь: запрос отклонён CSRF-барьером')
        return _error(403, 'csrf_rejected', 'Запрос отклонён.')
    container = get_app_container()
    token = read_session_cookie(request.headers.get('cookie') or '')
    try:
        principal = await container.auth_service.resolve(token) if token else None
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('речь: сессия не проверена', extra={'error_type': type(exc).__name__})
        return _error(503, 'auth_unavailable', 'Сервис авторизации недоступен. Попробуйте позже.')
    if principal is None:
        _log.warning('речь: запрос без действующей сессии')
        return _error(401, 'unauthenticated', 'Войдите, чтобы использовать голосовой ввод.')
    transcriber = container.transcription_service
    limit = transcriber.config.max_audio_bytes
    try:
        audio = await _read_audio_body(request, limit)
        text = await anyio.to_thread.run_sync(
            functools.partial(transcriber.transcribe, audio, content_type=request.headers.get('content-type') or '')
        )
    except SpeechUnavailableError:
        _log.warning('речь: распознавание недоступно')
        return _error(503, 'speech_unavailable', 'Распознавание речи недоступно.')
    except SpeechRejectedError as exc:
        status = {'unsupported_audio': 415, 'too_large': 413, 'too_long': 413}.get(exc.code, exc.http_status)
        _log.warning(
            'речь: запись отклонена', extra={'code': exc.code, 'content_type': request.headers.get('content-type', '')}
        )
        return _error(status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.error('речь: распознавание не выполнено', extra={'error_type': type(exc).__name__}, exc_info=True)
        return _error(503, 'speech_unavailable', 'Распознавание речи недоступно.')
    response = JSONResponse({'ok': True, 'text': text})
    response.headers['Cache-Control'] = 'no-store'
    return response


#: HTTP-приложение для `rx.App(api_transformer=...)`: те же origin, что UI.
auth_app = Starlette(
    routes=[
        Route('/auth/login', _authenticate_credentials, methods=['POST']),
        Route('/auth/register', _register, methods=['POST']),
        Route('/auth/logout', _logout, methods=['POST']),
        Route('/auth/forgot', _request_password_reset, methods=['POST']),
        Route('/auth/reset', _reset_password, methods=['POST']),
        # Совместимые алиасы: старые клиенты и внешние сценарии не должны
        # ломаться при переименовании пути, семантика и CSRF те же.
        Route('/auth/password/request', _request_password_reset, methods=['POST']),
        Route('/auth/password/reset', _reset_password, methods=['POST']),
        Route('/api/transcribe', _transcribe, methods=['POST']),
        Mount('/api/v1', app=api_app),
        Route('/healthz', _healthz, methods=['GET']),
        Route('/readyz', _readyz, methods=['GET']),
    ],
)
# JSON-тела `/auth/*` ограничиваются отдельным middleware: они маленькие, и
# потоковый лимит не должен зависеть от `_json_body`/обработчиков.
auth_app.add_middleware(AuthBodyLimitMiddleware)
# Лимит тела действует на смонтированный Reflex-backend, включая `/_upload`.
auth_app.add_middleware(UploadSizeLimitMiddleware)
# Политика кэша внешняя по отношению к лимиту: отказ 413 тоже должен уйти
# `no-store`, иначе прокси закрепит негативный ответ загрузки.
auth_app.add_middleware(StaticCacheMiddleware)
# Bearer для `/api/v1` подтверждается до cookie-барьера и до обработчиков:
# при наличии `Authorization` cookie не рассматривается, а отказ ставит
# `no-store`/`WWW-Authenticate` сам — политика кэша ниже уже не выполнится.
auth_app.add_middleware(ApiTokenAuthMiddleware)
