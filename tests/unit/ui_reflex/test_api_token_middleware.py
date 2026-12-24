"""Bearer-барьер `/api/v1`: приоритет над cookie, единый 401 и окно перепроверки.

Тесты идут через ASGI-приложение, а не через сервис: контракт этого среза —
поведение HTTP-границы (статус, тело, заголовки, отсутствие PII в логах).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.errors import TooManyAttemptsError
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.runtime_env import RuntimeEnvConfig
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.auth import bearer as bearer_module
from src.ui_reflex.auth.bearer import (
    API_AUTH_SOURCE_KEY,
    API_PRINCIPAL_KEY,
    ApiTokenAuthMiddleware,
    api_auth_source,
    api_principal,
    reset_api_token_checks,
)

_TOKEN = 'cli-token-' + 'q' * 32
_COOKIE = 'sid-token-' + 'x' * 32

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    """Кэш подтверждений — состояние процесса: каждый тест начинает с пустого."""
    reset_api_token_checks()


@pytest.fixture(autouse=True)
def _isolated_runtime_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Окно перепроверки читается из RuntimeEnvConfig без личного `.env.local`."""
    monkeypatch.setattr(RuntimeEnvConfig, 'env_files', ())
    monkeypatch.delenv('SISYPHUS_API_TOKEN_RECHECK_SECONDS', raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешить тестовый origin в CSRF-проверке cookie-пути."""
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://app.example',))


def _principal(user_id: str = 'u-1') -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id=user_id,
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
    )


class _TokenService:
    """Сервис CLI-токенов: считает вызовы и умеет отказывать как настоящий."""

    def __init__(
        self,
        principal: AuthenticatedSessionDTO | None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._principal = principal
        self._error = error
        self.calls = 0

    async def resolve(self, _token: str) -> AuthenticatedSessionDTO | None:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._principal


def _probe_app() -> Starlette:
    """Мини-приложение с одним защищённым маршрутом: видно только scope-контракт."""

    async def _probe(request: Request) -> JSONResponse:
        principal = api_principal(request)
        return JSONResponse({'user_id': principal.user_id if principal else '', 'source': api_auth_source(request)})

    app = Starlette(routes=[Route('/api/v1/probe', _probe)])
    app.add_middleware(ApiTokenAuthMiddleware)
    return app


def _auth_app() -> Any:
    """Действующее приложение: Bearer обслуживается тем же middleware, что в стенде."""
    from src.ui_reflex.auth.routes import auth_app  # noqa: PLC0415 - модуль монтирует API целиком

    return auth_app


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example')


def _container(token_service: Any, *, session: Any = None) -> SimpleNamespace:
    """Контейнер с сервисом токенов и, при необходимости, сервисом сессий."""
    session_service = SimpleNamespace(resolve=session) if session is not None else SimpleNamespace(resolve=_deny)
    return SimpleNamespace(api_token_auth_service=token_service, auth_service=session_service)


async def _deny(*_: Any, **__: Any) -> None:
    raise AssertionError('cookie-сессия не должна проверяться при Bearer-запросе')


async def test_bearer_principal_reaches_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверенный токен кладёт principal и источник `token` в scope."""
    # Arrange
    service = _TokenService(_principal())
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        response = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert response.status_code == 200
    assert response.json() == {'user_id': 'u-1', 'source': 'token'}
    assert service.calls == 1


async def test_bearer_takes_priority_over_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """R1: невалидный Bearer при живой cookie даёт 401, а cookie не проверяется."""
    # Arrange
    service = _TokenService(None)
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: _container(service))
    monkeypatch.setattr('src.ui_reflex.auth.routes.get_app_container', lambda: _container(service))

    # Act
    async with _client(_auth_app()) as client:
        response = await client.get(
            '/api/v1/me',
            headers={
                'authorization': f'Bearer {_TOKEN}',
                'cookie': f'__Host-sisyphus_sid={_COOKIE}',
                'x-sisyphus-csrf': '1',
                'origin': 'https://app.example',
            },
        )

    # Assert
    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'
    assert service.calls == 1


async def test_unknown_and_revoked_and_expired_share_one_401(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2: отозванный, истёкший и несуществующий токен неотличимы по ответу."""
    # Arrange
    service = _TokenService(None)
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()
    responses: list[tuple[int, dict[str, Any]]] = []

    # Act
    async with _client(app) as client:
        for token in (f'Bearer {_TOKEN}', f'Bearer {_TOKEN}-revoked', f'Bearer {_TOKEN}-expired'):
            reset_api_token_checks()
            response = await client.get('/api/v1/probe', headers={'authorization': token})
            responses.append((response.status_code, response.json()))

    # Assert
    assert {status for status, _ in responses} == {401}
    bodies = {tuple(sorted(body.items())) for _, body in responses}
    assert len(bodies) == 1


async def test_bearer_is_ignored_outside_api_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    """R8: `Authorization` вне `/api/v1` не проверяется и не тратит лимит."""
    # Arrange
    service = _TokenService(None)
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    monkeypatch.setattr('src.ui_reflex.auth.routes.get_app_container', lambda: _container(service))

    # Act
    async with _client(_auth_app()) as client:
        with_bearer = await client.get('/healthz', headers={'authorization': f'Bearer {_TOKEN}'})
        without_bearer = await client.get('/healthz')

    # Assert
    assert with_bearer.status_code == without_bearer.status_code == 200
    assert with_bearer.json() == without_bearer.json()
    assert service.calls == 0


async def test_invalid_scheme_and_oversize_token_are_401_without_db_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужая схема и токен вне границ длины отклоняются до обращения к сервису."""
    # Arrange
    service = _TokenService(_principal())
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()
    headers = (
        {'authorization': f'Basic {_TOKEN}'},
        {'authorization': f'Bearer {_TOKEN}' + 'y' * 500},
        {'authorization': 'Bearer'},
    )

    # Act
    async with _client(app) as client:
        responses = [await client.get('/api/v1/probe', headers=item) for item in headers]

    # Assert
    assert [response.status_code for response in responses] == [401, 401, 401]
    assert service.calls == 0


@pytest.mark.parametrize(
    ('authorization', 'reason'),
    [
        (f'Bearer  {_TOKEN}', 'двойной пробел после схемы'),
        ('Bearer ', 'пустой токен'),
        ('Bearer <to ken>', 'пробел внутри токена'),
    ],
)
async def test_malformed_bearer_shape_is_401_without_db_call(
    monkeypatch: pytest.MonkeyPatch,
    authorization: str,
    reason: str,
) -> None:
    """Кривая форма заголовка отклоняется до сервиса: это не наш credential."""
    # Arrange
    service = _TokenService(_principal())
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        response = await client.get('/api/v1/probe', headers={'authorization': authorization})

    # Assert
    assert response.status_code == 401, reason
    assert response.json()['code'] == 'unauthenticated'
    assert response.headers['www-authenticate'] == 'Bearer'
    assert service.calls == 0, reason


@pytest.mark.parametrize(
    'authorization',
    [
        f'bearer {_TOKEN}',
        f'  Bearer {_TOKEN}  ',
    ],
)
def test_bearer_parser_accepts_one_space_and_scheme_case(authorization: str) -> None:
    """Схема регистронезависима, краевые OWS поля нормализуются, токен возвращается."""
    # Act / Assert
    assert bearer_module._bearer_token(authorization) == _TOKEN


@pytest.mark.parametrize(
    'authorization',
    [
        f'Bearer  {_TOKEN}',
        'Bearer ',
        'Bearer',
        'Bearer <to ken>',
        # Длинный токен с пробелом внутри: длина проходит, форма — нет.
        f'Bearer {_TOKEN[:16]} {_TOKEN[16:]}',
        f'Bearer\t{_TOKEN}',
        f'Bearer{_TOKEN}',
    ],
)
def test_bearer_parser_rejects_any_other_shape(authorization: str) -> None:
    """Двойной пробел, пустое значение, таб и пробел внутри токена — отказ разбора."""
    # Act / Assert
    assert bearer_module._bearer_token(authorization) is None


async def test_throttled_token_returns_429_with_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    """Блокировка throttle уходит 429 с `retry_after_seconds`, а не 401."""
    # Arrange
    service = _TokenService(
        None, error=TooManyAttemptsError('Слишком много попыток.', details={'retry_after_seconds': 42})
    )
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        response = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert response.status_code == 429
    assert response.json()['code'] == 'too_many_attempts'
    assert response.json()['retry_after_seconds'] == 42
    assert response.headers['retry-after'] == '42'


async def test_principal_is_cached_for_recheck_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """В окне перепроверки второй запрос не идёт в сервис; после окна — идёт."""
    # Arrange
    monkeypatch.setenv('SISYPHUS_API_TOKEN_RECHECK_SECONDS', '0.05')
    service = _TokenService(_principal())
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})
        cached = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})
        await asyncio.sleep(0.08)
        refreshed = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert cached.status_code == refreshed.status_code == 200
    assert service.calls == 2


async def test_revocation_visible_after_recheck_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отзыв закрывает доступ не позже окна перепроверки (гарантия как у сессии)."""
    # Arrange
    monkeypatch.setenv('SISYPHUS_API_TOKEN_RECHECK_SECONDS', '0.05')
    service = _TokenService(_principal())
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    async with _client(app) as client:
        allowed = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})
        # Отзыв: сервис перестаёт узнавать токен.
        service._principal = None
        still_cached = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})
        await asyncio.sleep(0.08)

        # Act
        after_window = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert allowed.status_code == 200
    assert still_cached.status_code == 200, 'внутри окна ответ уже выдан — это не заявляется'
    assert after_window.status_code == 401


async def test_infrastructure_error_is_503_not_401(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой БД не объявляет credential мёртвым: CLI не должен удалять рабочий токен."""
    # Arrange
    service = _TokenService(None, error=RuntimeError('pool is closed'))
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        response = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert response.status_code == 503
    assert response.json()['code'] == 'auth_unavailable'


async def test_missing_container_is_503_not_401(monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступный контейнер — тоже 503 с `error_type` в логе, а не отказ токена."""
    # Arrange
    buf, _ = _capture_json_logs()
    clear_log_context()

    def _boom() -> Any:
        raise RuntimeError('container is not initialized')

    monkeypatch.setattr(bearer_module, 'get_app_container', _boom)
    app = _probe_app()

    # Act
    async with _client(app) as client:
        response = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert response.status_code == 503
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'CLI-токен не проверен']
    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['error_type'] == 'RuntimeError'


async def test_rejection_is_not_cached_by_http_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ несёт `no-store` и `WWW-Authenticate`, иначе прокси закрепит 401."""
    # Arrange
    service = _TokenService(None)
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        rejected = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})
        throttled = await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert rejected.headers['cache-control'] == 'no-store'
    assert rejected.headers['www-authenticate'] == 'Bearer'
    assert throttled.headers['cache-control'] == 'no-store'


async def test_token_is_never_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ни успех, ни отказ не печатают токен: только длину и тип ошибки."""
    # Arrange
    buf, _ = _capture_json_logs()
    clear_log_context()
    service = _TokenService(_principal())
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: _container(service))
    app = _probe_app()

    # Act
    async with _client(app) as client:
        await client.get('/api/v1/probe', headers={'authorization': f'Bearer {_TOKEN}'})

    # Assert
    assert _TOKEN not in buf.getvalue()
    assert _TOKEN[:32] not in buf.getvalue()


def test_scope_keys_are_namespaced() -> None:
    """Ключи scope не совпадают с полями cookie-мидлвари и не читаются литералом."""
    # Assert: единственная точка стыка с роутером — именованные константы.
    assert API_PRINCIPAL_KEY == 'sisyphus.api_principal'
    assert API_AUTH_SOURCE_KEY == 'sisyphus.api_auth_source'


def test_api_principal_without_state_is_none() -> None:
    """Нет principal в scope — helper возвращает `None`, а не бросает."""
    # Arrange
    request = Request({'type': 'http', 'headers': [], 'method': 'GET', 'path': '/api/v1/probe'})

    # Act / Assert
    assert api_principal(request) is None
    assert api_auth_source(request) == ''
