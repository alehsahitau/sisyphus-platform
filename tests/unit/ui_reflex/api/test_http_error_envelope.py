"""Единый JSON-конверт ошибок middleware: код, перевод, длина и запрет кэша."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from httpx import ASGITransport, AsyncClient, Response
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.errors import TooManyAttemptsError
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.limits import MAX_JSON_BODY_BYTES
from src.ui_reflex.auth import bearer as bearer_module
from src.ui_reflex.auth.bearer import ApiTokenAuthMiddleware, reset_api_token_checks
from src.ui_reflex.auth.routes import CSRF_HEADER, auth_app
from src.ui_reflex.i18n import CATALOGS

if TYPE_CHECKING:
    from starlette.requests import Request

_TOKEN = 'cli-token-' + 'q' * 32


@pytest.fixture(autouse=True)
def _clean_token_cache() -> None:
    """Кэш подтверждений Bearer — состояние процесса: изолируем тесты файла."""
    reset_api_token_checks()


def _principal() -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id='u-1',
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
    )


def _assert_envelope(response: Response, *, status: int, code: str) -> None:
    """Проверить общий конверт и его локализованный текст."""
    assert response.status_code == status
    payload = response.json()
    assert payload['ok'] is False
    assert payload['code'] == code
    assert payload['message'] == CATALOGS['en'][f'errors.{code}']
    assert response.headers['content-type'] == 'application/json'
    assert int(response.headers['content-length']) == len(response.content)
    assert response.headers['cache-control'] == 'no-store'


def _bearer_app() -> Starlette:
    """Мини-приложение с защищённым маршрутом для проверки Bearer-барьера."""

    async def _probe(_request: Request) -> JSONResponse:
        return JSONResponse({'ok': True})

    app = Starlette(routes=[Route('/api/v1/probe', _probe)])
    app.add_middleware(ApiTokenAuthMiddleware)
    return app


async def test_bearer_401_uses_localized_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    """401 Bearer отвечает общим конвертом на locale=en с WWW-Authenticate."""
    reset_api_token_checks()

    async def _resolve(_token: str) -> AuthenticatedSessionDTO | None:
        return None

    container = SimpleNamespace(api_token_auth_service=SimpleNamespace(resolve=_resolve))
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: container)

    async with AsyncClient(transport=ASGITransport(app=_bearer_app()), base_url='https://app.example') as client:
        response = await client.get('/api/v1/probe?locale=en', headers={'authorization': f'Bearer {_TOKEN}'})

    _assert_envelope(response, status=401, code='unauthenticated')
    assert response.headers['www-authenticate'] == 'Bearer'


async def test_bearer_throttle_returns_localized_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 Bearer-проверки переводится и несёт Retry-After."""
    reset_api_token_checks()

    async def _resolve(_token: str) -> AuthenticatedSessionDTO | None:
        raise TooManyAttemptsError('Слишком много попыток.', details={'retry_after_seconds': 42})

    container = SimpleNamespace(api_token_auth_service=SimpleNamespace(resolve=_resolve))
    monkeypatch.setattr(bearer_module, 'get_app_container', lambda: container)

    async with AsyncClient(transport=ASGITransport(app=_bearer_app()), base_url='https://app.example') as client:
        response = await client.get('/api/v1/probe?locale=en', headers={'authorization': f'Bearer {_TOKEN}'})

    _assert_envelope(response, status=429, code='too_many_attempts')
    assert response.json()['retry_after_seconds'] == 42
    assert response.headers['retry-after'] == '42'


async def test_cookie_401_403_and_body_413_are_localized(make_client, principal, auth_headers) -> None:
    """Cookie 401/403 и body 413 из API-приложения отвечают единым конвертом на locale=en."""
    settings = ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False))
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(None)))

    async with make_client(container, settings=settings) as client:
        unauthorized = await client.get('/me?locale=en', headers=auth_headers)

    _assert_envelope(unauthorized, status=401, code='unauthenticated')

    async def _deny(_token: str) -> None:
        raise AssertionError('сессия не должна проверяться при CSRF-отказе')

    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=_deny))
    async with make_client(container, settings=settings) as client:
        forbidden = await client.get(
            '/me?locale=en',
            headers={key: value for key, value in auth_headers.items() if key != CSRF_HEADER},
        )

    _assert_envelope(forbidden, status=403, code='csrf_rejected')

    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))
    async with make_client(container, settings=settings) as client:
        oversize = await client.request(
            'GET',
            '/me?locale=en',
            content=b'x' * (MAX_JSON_BODY_BYTES + 1),
            headers={**auth_headers, 'content-length': str(MAX_JSON_BODY_BYTES + 1)},
        )

    _assert_envelope(oversize, status=413, code='payload_too_large')
    assert oversize.headers['connection'] == 'close'


async def test_cookie_rate_limit_middleware_returns_localized_429(make_client, principal, auth_headers) -> None:
    """429 middleware лимита запросов локализован и несёт Retry-After."""
    settings = ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=True, requests=1, window_seconds=60.0))
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))

    async with make_client(container, settings=settings) as client:
        allowed = await client.get('/me?locale=en', headers=auth_headers)
        limited = await client.get('/me?locale=en', headers=auth_headers)

    assert allowed.status_code == 200
    _assert_envelope(limited, status=429, code='too_many_attempts')
    assert limited.headers['retry-after'] == str(limited.json()['retry_after_seconds'])


async def test_auth_route_csrf_rejection_is_localized_in_en() -> None:
    """/auth CSRF-отказ использует тот же каталожный текст на locale=en."""
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='https://app.example') as client:
        response = await client.post('/auth/login?locale=en', json={'username': 'a', 'password': 'b'})

    _assert_envelope(response, status=403, code='csrf_rejected')
