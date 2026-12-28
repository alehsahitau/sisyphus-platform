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
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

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
from src.application.runs.policy import WORKER_LOCK_KEY
from src.application.speech.service import (
    DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS,
    TranscriptionAdmissionGate,
)
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger, log_context
from src.ui_reflex.api.router import get_api_app
from src.ui_reflex.auth.bearer import ApiTokenAuthMiddleware
from src.ui_reflex.auth.body_limit import MAX_AUTH_BODY_BYTES, auth_body_limit_policy
from src.ui_reflex.auth.http import (
    CSRF_HEADER,
    SESSION_COOKIE,
    SESSION_COOKIE_INSECURE,
    SESSION_MAX_AGE,
    cookie_secure,
    csrf_protected,
    error_response,
    json_body,
    localized_error_response,
    read_session_cookie,
    retry_after_seconds,
    session_cookie_name,
)
from src.ui_reflex.runtime.body_limit import (
    BodyLimitMiddleware,
    PayloadTooLargeError,
    read_request_body_limited,
)
from src.ui_reflex.runtime.framework_config import allowed_origins
from src.ui_reflex.runtime.static_cache import StaticCacheMiddleware
from src.ui_reflex.runtime.upload_guard import upload_body_limit_policy

if TYPE_CHECKING:
    from starlette.requests import Request

    # Ленивый атрибут через module-level `__getattr__`; объявление нужно статике.
    auth_app: Starlette

__all__ = [
    'CSRF_HEADER',
    'SESSION_COOKIE',
    'auth_app',
    'build_auth_app',
    'get_auth_app',
    'read_session_cookie',
    'reset_auth_app',
    'session_cookie_name',
]

_log = get_logger(__name__)

#: Последний результат readiness: логируем переход, а не каждый probe.
_LAST_READY: bool | None = None

#: Последнее расхождение версии схемы: пара `(expected, applied)` либо маркер
#: недоступной версии сборки. Нужно, чтобы 30-секундный probe не спамил лог.
_LAST_SCHEMA_MISMATCH: tuple[str | None, str | None] | None = None

#: Последняя причина отказа worker-проверки: probe логирует переход, а не каждый тик.
_LAST_WORKER_REASON: str | None = None

#: Readiness worker-а: ожидание в очереди, просроченные lease и наличие advisory lock.
_WORKER_HEALTH_SQL = """
WITH active_runs AS (
    SELECT user_id, count(*) AS active
      FROM app.runs
     WHERE status = 'running'
     GROUP BY user_id
),
waiting AS (
    SELECT r.created_at
      FROM app.runs AS r
      LEFT JOIN active_runs AS a ON a.user_id = r.user_id
     WHERE r.status = 'accepted'
       AND (
             r.resume_payload IS NOT NULL
             OR EXISTS (SELECT 1 FROM app.run_inputs AS i WHERE i.run_id = r.run_id)
           )
       AND (%s::integer IS NULL OR COALESCE(a.active, 0) < %s)
)
SELECT
    (SELECT count(*) FROM waiting) AS queue_depth,
    (SELECT COALESCE(EXTRACT(EPOCH FROM (%s - min(created_at))), 0) FROM waiting) AS oldest_queue_age_sec,
    (SELECT count(*)
       FROM app.runs
      WHERE status = 'running'
        AND lease_expires_at IS NOT NULL
        AND lease_expires_at < %s) AS expired_leases,
    (SELECT COALESCE(EXTRACT(EPOCH FROM (%s - min(lease_expires_at))), 0)
       FROM app.runs
      WHERE status = 'running'
        AND lease_expires_at IS NOT NULL
        AND lease_expires_at < %s) AS max_lease_expired_sec,
    (SELECT count(*)
       FROM app.runs
      WHERE status = 'running'
        AND lease_expires_at IS NOT NULL
        AND lease_expires_at >= %s) AS live_leases,
    EXISTS (
        SELECT 1
          FROM pg_locks AS l
         WHERE l.locktype = 'advisory'
           AND l.granted
           AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
           AND l.classid::bigint = %s
           AND l.objid::bigint = %s
           AND l.objsubid = 2
    ) AS worker_lock_held
"""


def _auth_log_context(user_id: str) -> Any:
    """Привязать `user_id` к логам обработчика; значение приходит из серверной сессии."""
    # Контрактная проверка UI ищет `user_id=` в вызовах как признак передачи identity use case.
    return log_context(**{'user_id': user_id})  # noqa: PIE804 - это лог-контекст, не вызов сценария


def _issue_cookie(response: JSONResponse, token: str) -> None:
    """Выдать HttpOnly-cookie с той же политикой, что и вход."""
    response.set_cookie(
        session_cookie_name(),
        token,
        max_age=SESSION_MAX_AGE,
        path='/',
        httponly=True,
        secure=cookie_secure(),
        samesite='lax',
    )


def _drop_cookie(response: JSONResponse) -> None:
    """Удалить cookie обеих транспортных политик."""
    for name in (SESSION_COOKIE, SESSION_COOKIE_INSECURE):
        response.delete_cookie(name, path='/', httponly=True, secure=cookie_secure(), samesite='lax')


@csrf_protected
async def _authenticate_credentials(request: Request) -> Response:
    """Проверить пароль и выдать HttpOnly-cookie с opaque-сессией."""
    body = await json_body(request)
    username = str(body.get('username') or '').strip()
    password = str(body.get('password') or '')
    if not username or not password:
        return error_response(400, 'invalid_request', 'Введите логин и пароль.')
    try:
        container = get_app_container()
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        session = await container.auth_service.login(username, password)
    except TooManyAttemptsError as exc:
        return error_response(429, exc.code, exc.message, retry_after=retry_after_seconds(exc))
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: вход не выполнен', extra={'error_type': type(exc).__name__})
        return error_response(503, 'auth_unavailable', 'Сервис авторизации недоступен. Проверьте PostgreSQL и `.env`.')
    if session is None:
        return localized_error_response(request.scope, 401, 'invalid_credentials')
    response = JSONResponse({'ok': True, 'expires_at': _isoformat(session.expires_at)})
    _issue_cookie(response, session.token)
    with _auth_log_context(session.user.user_id):
        _log.info('auth: сессия выдана', extra={'transport': 'http'})
    return response


@csrf_protected
async def _register(request: Request) -> Response:  # noqa: PLR0911 - граница HTTP: свой ответ на каждый класс отказа
    """Создать аккаунт и сразу выдать HttpOnly-сессию."""
    body = await json_body(request)
    username = str(body.get('username') or '').strip()
    password = str(body.get('password') or '')
    email = str(body.get('email') or '').strip() or None
    container = get_app_container()
    if not container.register_user_use_case.enabled:
        _log.warning('auth: регистрация отклонена флагом конфигурации')
        return error_response(403, 'registration_disabled', 'Регистрация на этом стенде недоступна.')
    try:
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        user = await container.register_user_use_case.execute(username, password, email)
    except TooManyAttemptsError as exc:
        return error_response(429, exc.code, exc.message, retry_after=retry_after_seconds(exc))
    except (RegistrationDisabledError, UsernameTakenError, WeakPasswordError, InvalidEmailError) as exc:
        return error_response(exc.http_status, exc.code, exc.message)
    except InvalidUsernameError as exc:
        return error_response(exc.http_status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: регистрация не выполнена', extra={'error_type': type(exc).__name__})
        return error_response(503, 'auth_unavailable', 'Сервис регистрации недоступен. Попробуйте позже.')
    try:
        with _auth_log_context(user.id):
            session = await container.auth_service.issue_session(user)
    except Exception as exc:  # noqa: BLE001 - аккаунт создан, сессия — отдельный шаг
        # Регистрация и сессия не одна транзакция: аккаунт остаётся, вход — паролем.
        _log.warning('auth: сессия после регистрации не выдана', extra={'error_type': type(exc).__name__})
        return error_response(503, 'auth_unavailable', 'Аккаунт создан, но войти сейчас не удалось. Войдите паролем.')
    response = JSONResponse({'ok': True, 'expires_at': _isoformat(session.expires_at)}, status_code=201)
    _issue_cookie(response, session.token)
    with _auth_log_context(session.user.user_id):
        _log.info('auth: сессия выдана после регистрации', extra={'transport': 'http'})
    return response


def _normalized_origin(origin: str) -> tuple[str, str, int] | None:
    """Разобрать разрешённый origin в `(scheme, host, port)` с дефолтным портом."""
    parts = urlsplit(origin.strip())
    host = (parts.hostname or '').rstrip('.').casefold()
    if parts.scheme not in {'http', 'https'} or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 443 if parts.scheme == 'https' else 80
    return (parts.scheme, host, port)


def _matching_allowed_origin(
    allowed: frozenset[str],
    *,
    scheme: str,
    host: str,
    port: int | None,
) -> str | None:
    """Найти единственный разрешённый origin по схеме и хосту запроса.

    Порт из `Host` сверяется явно; если reverse proxy его срезал (`Host $host`),
    порт восстанавливается из allowlist только при однозначном совпадении.
    Несколько разрешённых портов на тот же хост — отказ, а не догадка.
    """
    matches: list[str] = []
    for origin in sorted(allowed):
        parsed = _normalized_origin(origin)
        if parsed is None:
            continue
        allowed_scheme, allowed_host, allowed_port = parsed
        if allowed_scheme != scheme or allowed_host != host:
            continue
        if port is not None and allowed_port != port:
            continue
        matches.append(origin)
    return matches[0] if len(matches) == 1 else None


def _forwarded_allowed_origin(request: Request, allowed: frozenset[str], host: str) -> str | None:
    """Восстановить origin за reverse proxy, срезающим порт в `Host`."""
    forwarded_proto = (request.headers.get('x-forwarded-proto') or '').split(',', 1)[0].strip().lower()
    forwarded_scheme = forwarded_proto if forwarded_proto in {'http', 'https'} else ''
    try:
        explicit_port = request.url.port
    except ValueError:
        return None
    if not forwarded_scheme and explicit_port is None:
        # Без сигнала доверенного прокси порт не угадываем: точный origin уже проверен.
        return None
    scheme = forwarded_scheme or request.url.scheme
    return _matching_allowed_origin(allowed, scheme=scheme, host=host, port=explicit_port)


def _canonical_reset_base_url(request: Request) -> str | None:
    """Канонический origin для reset-ссылки, не зависящий от подменённого `Host`.

    Приоритет — настроенный `UiConfig.brand.public_base_url`. Без него
    принимаются только origin'ы из effective `allowed_origins()`: точный origin
    запроса, затем проверенный браузерный `Origin` с тем же хостом. За reverse
    proxy, который срезает порт в `Host`, схема берётся из `X-Forwarded-Proto`,
    а порт — из единственного разрешённого origin с тем же хостом; чужой `Host`
    или неоднозначный allowlist дают `None`.
    """
    from src.infrastructure.config.ui import UiConfig  # noqa: PLC0415 - конфиг читается на границе запроса

    public = UiConfig.load().brand.public_base_url.strip()
    if public:
        return public
    allowed = allowed_origins()
    url = request.url
    host = (url.hostname or '').rstrip('.').casefold()
    if not host:
        return None
    direct = f'{url.scheme}://{url.netloc}'
    if direct in allowed:
        return direct
    origin = (request.headers.get('origin') or '').strip()
    if origin in allowed and (urlsplit(origin).hostname or '').rstrip('.').casefold() == host:
        return origin
    return _forwarded_allowed_origin(request, allowed, host)


@csrf_protected
async def _request_password_reset(request: Request) -> Response:
    """Запросить ссылку восстановления с единым ответом для любого аккаунта."""
    base_url = _canonical_reset_base_url(request)
    if base_url is None:
        _log.warning('auth: запрос восстановления отклонён: origin вне allowlist')
        return error_response(400, 'invalid_request', 'Некорректный адрес приложения.')
    body = await json_body(request)
    identifier = str(body.get('identifier') or '').strip()
    next_path = safe_next_path(str(body.get('next') or ''))
    container = get_app_container()
    use_case = container.request_password_reset_use_case
    # Проверка почты до инициализации рантайма: недоступная доставка не должна
    # зависеть от состояния БД и не становится оракулом существования аккаунта.
    if not use_case.mail_available:
        return error_response(503, 'mail_not_configured', 'Отправка писем не настроена. Обратитесь к администратору.')
    try:
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        result = await use_case.execute(identifier, base_url=base_url, next_path=next_path)
    except TooManyAttemptsError as exc:
        return error_response(429, exc.code, exc.message, retry_after=retry_after_seconds(exc))
    except MailNotConfiguredError as exc:
        return error_response(exc.http_status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: запрос восстановления не выполнен', extra={'error_type': type(exc).__name__})
        return error_response(503, 'auth_unavailable', 'Сервис восстановления недоступен. Попробуйте позже.')
    payload: dict[str, object] = {'ok': True}
    if result.dev_reset_url is not None:
        # Только стенд без почты: URL содержит токен и не логируется.
        payload['dev_reset_url'] = result.dev_reset_url
    return JSONResponse(payload)


@csrf_protected
async def _reset_password(request: Request) -> Response:
    """Сменить пароль по одноразовому токену и снять cookie текущей сессии."""
    body = await json_body(request)
    token = str(body.get('token') or '').strip()
    password = str(body.get('password') or '')
    container = get_app_container()
    try:
        await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        await container.reset_password_use_case.execute(token, password)
    except TooManyAttemptsError as exc:
        return error_response(429, exc.code, exc.message, retry_after=retry_after_seconds(exc))
    except (InvalidResetTokenError, WeakPasswordError) as exc:
        return error_response(exc.http_status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('auth: сброс пароля не выполнен', extra={'error_type': type(exc).__name__})
        return error_response(503, 'auth_unavailable', 'Сервис восстановления недоступен. Попробуйте позже.')
    response = JSONResponse({'ok': True})
    # Все сессии отозваны на сервере; cookie текущего браузера удаляем, чтобы
    # пользователь вошёл новым паролем, а не остался с мёртвым токеном.
    _drop_cookie(response)
    return response


@csrf_protected
async def _logout(request: Request) -> Response:
    """Отозвать сессию на сервере и удалить cookie."""
    token = read_session_cookie(request.headers.get('cookie') or '')
    user_id = ''
    if token:
        container = get_app_container()
        try:
            # resolve до отзыва даёт owner для INFO и тот же principal, что у
            # остальных роутов; недоступность сервера = отзыв не подтверждён.
            principal = await container.auth_service.resolve(token)
            user_id = principal.user_id if principal is not None else ''
            with _auth_log_context(user_id):
                await container.auth_service.logout(token)
        except Exception as exc:  # noqa: BLE001 - ошибка отзыва не должна выглядеть успехом
            with _auth_log_context(user_id):
                _log.warning('auth: сессия не отозвана', extra={'error_type': type(exc).__name__})
            # Cookie не удаляем: иначе локальный выход расходится с серверной
            # сессией, и другая вкладка продолжит работать без объяснения.
            return error_response(503, 'auth_unavailable', 'Не удалось завершить сессию на сервере. Повторите выход.')
    response = JSONResponse({'ok': True})
    _drop_cookie(response)
    with _auth_log_context(user_id):
        _log.info('auth: сессия завершена')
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
        worker_reason: Машинная причина недоступности worker-контура.
        worker_details: Счётчики probe worker-а без секретов.
    """

    ready: bool
    error: BaseException | None = None
    build_error: str | None = None
    expected: str | None = None
    applied: str | None = None
    schema_mismatch: bool = False
    worker_reason: str | None = None
    worker_details: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class _WorkerHealth:
    """Результат проверки worker-контура для readiness.

    Attributes:
        healthy: Worker жив, lease свежие, очередь не застряла.
        reason: Машинная причина отказа либо `None`.
        details: Наблюдаемые счётчики для лога без PII.
    """

    healthy: bool = True
    reason: str | None = None
    details: dict[str, object] = field(default_factory=dict)


def _as_int(value: object) -> int:
    """Привести значение счётчика из строки БД к неотрицательному int."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    return 0


def _as_float(value: object) -> float:
    """Привести значение интервала из строки БД к неотрицательному float."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    return 0.0


def _evaluate_worker_health(
    row: Mapping[str, Any] | None,
    *,
    allow_multiple: bool,
    lease_seconds: float,
) -> _WorkerHealth:
    """Оценить здоровье worker-а по строке запроса `app.runs`/`pg_locks`."""
    if row is None:
        return _WorkerHealth(healthy=False, reason='worker_probe_empty')
    details: dict[str, object] = {
        'queue_depth': _as_int(row.get('queue_depth')),
        'oldest_queue_age_sec': round(_as_float(row.get('oldest_queue_age_sec')), 3),
        'expired_leases': _as_int(row.get('expired_leases')),
        'max_lease_expired_sec': round(_as_float(row.get('max_lease_expired_sec')), 3),
        'live_leases': _as_int(row.get('live_leases')),
        'worker_lock_held': bool(row.get('worker_lock_held')),
    }
    grace = max(1.0, lease_seconds)
    if _as_float(row.get('max_lease_expired_sec')) > grace:
        return _WorkerHealth(healthy=False, reason='lease_expired', details=details)
    if not allow_multiple and not bool(row.get('worker_lock_held')):
        return _WorkerHealth(healthy=False, reason='worker_not_running', details=details)
    if (
        allow_multiple
        and _as_int(row.get('queue_depth')) > 0
        and _as_float(row.get('oldest_queue_age_sec')) > grace
        and _as_int(row.get('live_leases')) == 0
    ):
        return _WorkerHealth(healthy=False, reason='queue_stalled', details=details)
    return _WorkerHealth(healthy=True, details=details)


async def _probe_worker_health(handle: Any) -> _WorkerHealth:
    """Проверить worker-контур через пул персистентности; вне PostgreSQL — пропуск."""
    from src.infrastructure.config.runs import RunExecutionConfig  # noqa: PLC0415 - конфиг читается на границе запроса

    runtime = getattr(handle, 'postgres_runtime', None)
    pool = getattr(runtime, 'pool', None)
    if pool is None:
        return _WorkerHealth()
    config = RunExecutionConfig.load()
    if config.mode != 'worker':
        return _WorkerHealth()
    now = datetime.now(tz=UTC)
    per_user_limit = config.worker_max_active_runs_per_user
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            _WORKER_HEALTH_SQL,
            (
                per_user_limit,
                per_user_limit,
                now,
                now,
                now,
                now,
                now,
                WORKER_LOCK_KEY[0],
                WORKER_LOCK_KEY[1],
            ),
        )
        row = await cur.fetchone()
    return _evaluate_worker_health(
        row if isinstance(row, Mapping) else None,
        allow_multiple=config.worker_allow_multiple,
        lease_seconds=config.worker_lease_seconds,
    )


async def _probe_readiness() -> _ReadinessProbe:  # noqa: PLR0911 - явные ветки отказа readiness
    """Проверить БД, схему, версию сборки и worker-контур."""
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
    base = _ReadinessProbe(
        ready=status.matches,
        expected=status.expected,
        applied=status.applied,
        schema_mismatch=not status.matches,
    )
    if not status.matches:
        return base
    try:
        worker = await _probe_worker_health(handle)
    except Exception as exc:  # noqa: BLE001 - сбой probe worker-а не должен ронять HTTP-ответ
        return _ReadinessProbe(ready=False, error=exc, expected=status.expected, applied=status.applied)
    if not worker.healthy:
        return _ReadinessProbe(
            ready=False,
            expected=status.expected,
            applied=status.applied,
            worker_reason=worker.reason,
            worker_details=worker.details,
        )
    return base


def _log_probe_failure(probe: _ReadinessProbe) -> bool:
    """Залогировать отказ БД, сборки, версии схемы или worker-а; вернуть признак обработки."""
    global _LAST_SCHEMA_MISMATCH, _LAST_WORKER_REASON  # noqa: PLW0603 - переход состояния процесса, а не запроса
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
    if probe.worker_reason is not None:
        if probe.worker_reason != _LAST_WORKER_REASON:
            _log.warning(
                'readiness: worker недоступен',
                extra={'reason': probe.worker_reason, **(probe.worker_details or {})},
            )
            _LAST_WORKER_REASON = probe.worker_reason
        return True
    return False


def _log_readiness(probe: _ReadinessProbe) -> None:
    """Залогировать переходы состояния и запомнить последнее расхождение.

    Probe выполняется каждые 30 секунд, поэтому повтор одного и того же отказа
    не логируется: событие пишется при смене состояния.
    """
    global _LAST_READY, _LAST_SCHEMA_MISMATCH, _LAST_WORKER_REASON  # noqa: PLW0603 - переход состояния процесса, а не запроса
    if not _log_probe_failure(probe):
        if probe.ready:
            if _LAST_SCHEMA_MISMATCH is not None:
                _log.info('readiness: версия схемы совпала со сборкой')
            _LAST_SCHEMA_MISMATCH = None
            _LAST_WORKER_REASON = None
            if _LAST_READY is False:
                _log.info('readiness восстановлен')
        else:
            _LAST_SCHEMA_MISMATCH = None
            if _LAST_READY is not False:
                _log.warning('readiness потерян: БД или схема недоступны')
    _LAST_READY = probe.ready


async def _readyz(_request: Request) -> JSONResponse:
    """Готовность: PostgreSQL и схема совпадают со сборкой, worker-контур жив.

    Проверка не зависит от длины LLM-вызова и не запускает reconcile: probe
    должен отвечать быстро. Первая инициализация контейнера может однократно
    создать bootstrap-пользователя, если он задан в env.
    """
    probe = await _probe_readiness()
    _log_readiness(probe)
    return JSONResponse({'status': 'ready' if probe.ready else 'unavailable'}, status_code=200 if probe.ready else 503)


async def _read_audio_body(request: Request, limit: int) -> bytes:
    """Прочитать тело записи через общий потоковый лимит."""
    return await read_request_body_limited(
        request,
        max_bytes=limit,
        log=_log,
        invalid_length_event='речь: Content-Length не число',
    )


def _transcription_gate(request: Request) -> TranscriptionAdmissionGate:
    """Вернуть слот распознавания экземпляра приложения."""
    gate = getattr(request.app.state, 'transcription_gate', None)
    if isinstance(gate, TranscriptionAdmissionGate):
        return gate
    # Приложение собрано в обход `build_auth_app`: слот создаётся лениво один раз.
    gate = TranscriptionAdmissionGate(max_concurrent=DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS)
    request.app.state.transcription_gate = gate
    return gate


@csrf_protected
async def _transcribe(request: Request) -> Response:  # noqa: PLR0911 - у каждого класса отказа свой HTTP-статус
    """Распознать голосовую запись владельца сессии и вернуть текст.

    Роут только читает запись и ничего не пишет: аудио живёт в памяти одного
    запроса, текст попадает в поле ввода и уходит агенту лишь после отправки.
    Инференс блокирует поток, поэтому выполняется в рабочем потоке. Занятый
    слот распознавания отклоняет запрос до чтения тела, чтобы в памяти не
    копились многомегабайтные буферы и потоки в очереди.
    """
    container = get_app_container()
    token = read_session_cookie(request.headers.get('cookie') or '')
    try:
        principal = await container.auth_service.resolve(token) if token else None
    except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
        _log.warning('речь: сессия не проверена', extra={'error_type': type(exc).__name__})
        return localized_error_response(request.scope, 503, 'auth_unavailable')
    if principal is None:
        _log.warning('речь: запрос без действующей сессии')
        return localized_error_response(request.scope, 401, 'unauthenticated')
    locale = str(getattr(principal, 'locale', '') or '')
    gate = _transcription_gate(request)
    with _auth_log_context(principal.user_id):
        transcriber = container.transcription_service
        limit = transcriber.max_audio_bytes
        if not gate.try_acquire():
            retry_after = gate.busy_retry_after_seconds
            _log.warning(
                'речь: распознавание уже выполняется',
                extra={
                    'code': 'too_many_attempts',
                    'http_status': 429,
                    'retry_after_seconds': retry_after,
                },
            )
            # Тело не прочитано: закрываем соединение, чтобы его байты не
            # остались в keep-alive и не заняли память после отказа.
            return localized_error_response(
                request.scope,
                429,
                'too_many_attempts',
                retry_after=retry_after,
                connection_close=True,
                principal_locale=locale,
            )
        try:
            try:
                audio = await _read_audio_body(request, limit)
                text = await anyio.to_thread.run_sync(
                    functools.partial(
                        transcriber.transcribe,
                        audio,
                        content_type=request.headers.get('content-type') or '',
                    )
                )
            except PayloadTooLargeError as exc:
                _log.warning(
                    'речь: запись превысила лимит',
                    extra={
                        'code': 'too_large',
                        'http_status': 413,
                        'stage': exc.stage,
                        'size_bytes': exc.size,
                        'content_type': request.headers.get('content-type', ''),
                    },
                )
                return localized_error_response(
                    request.scope,
                    413,
                    'too_large',
                    connection_close=True,
                    principal_locale=locale,
                )
            except SpeechUnavailableError:
                _log.warning('речь: распознавание недоступно')
                return localized_error_response(
                    request.scope,
                    503,
                    'speech_unavailable',
                    principal_locale=locale,
                )
            except SpeechRejectedError as exc:
                # Статус отказа задаёт контракт исключения (IO-блок заполняет
                # instance `http_status` по коду записи), локальной карты нет.
                status = int(getattr(exc, 'http_status', 422))
                _log.warning(
                    'речь: запись отклонена',
                    extra={'code': exc.code, 'content_type': request.headers.get('content-type', '')},
                )
                return localized_error_response(
                    request.scope,
                    status,
                    exc.code,
                    principal_locale=locale,
                )
            except Exception as exc:  # noqa: BLE001 - граница HTTP-адаптера
                _log.error('речь: распознавание не выполнено', extra={'error_type': type(exc).__name__}, exc_info=True)
                return localized_error_response(
                    request.scope,
                    503,
                    'speech_unavailable',
                    principal_locale=locale,
                )
        finally:
            gate.release()
    response = JSONResponse({'ok': True, 'text': text})
    response.headers['Cache-Control'] = 'no-store'
    return response


def build_auth_app(*, api_app: Starlette | None = None) -> Starlette:
    """Собрать HTTP-приложение auth/API/health с фиксированным порядком middleware.

    Args:
        api_app: Готовое API-приложение для `Mount('/api/v1')`; при `None`
            берётся ленивый singleton `get_api_app()`.
    """
    mounted_api = api_app if api_app is not None else get_api_app()
    app = Starlette(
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
            Mount('/api/v1', app=mounted_api),
            Route('/healthz', _healthz, methods=['GET']),
            Route('/readyz', _readyz, methods=['GET']),
        ],
    )
    app.state.transcription_gate = TranscriptionAdmissionGate(max_concurrent=DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS)
    # Единая таблица лимитов: JSON `/auth/*` читается заранее, `/_upload`
    # ограничивается транзитом до парсинга multipart.
    app.add_middleware(
        BodyLimitMiddleware,
        policies=(
            auth_body_limit_policy(max_bytes=MAX_AUTH_BODY_BYTES),
            upload_body_limit_policy(),
        ),
    )
    # Политика кэша внешняя по отношению к лимиту: отказ 413 тоже должен уйти
    # `no-store`, иначе прокси закрепит негативный ответ загрузки.
    app.add_middleware(StaticCacheMiddleware)
    # Bearer для `/api/v1` подтверждается до cookie-барьера и до обработчиков:
    # при наличии `Authorization` cookie не рассматривается, а отказ ставит
    # `no-store`/`WWW-Authenticate` сам — политика кэша ниже уже не выполнится.
    app.add_middleware(ApiTokenAuthMiddleware)
    return app


@functools.lru_cache(maxsize=1)
def _singleton_auth_app() -> Starlette:
    """Собрать процессный singleton `auth_app` отложенно."""
    return build_auth_app()


def get_auth_app() -> Starlette:
    """Вернуть `auth_app`, создав его при первом обращении."""
    return _singleton_auth_app()


def reset_auth_app() -> None:
    """Сбросить singleton `auth_app` (тесты и смена настроек)."""
    _singleton_auth_app.cache_clear()


def __getattr__(name: str) -> Any:
    """Ленивый `auth_app`: импорт модуля не создаёт приложение и не читает настройки."""
    if name == 'auth_app':
        return get_auth_app()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
