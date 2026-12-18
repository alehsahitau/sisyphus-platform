# mypy: disable-error-code="no-untyped-def,arg-type"
"""Write-эндпоинты и барьеры входа: principal, cookie-CSRF и Bearer без CSRF.

Cookie-путь закрывает W2, Bearer — W3. Здесь фиксируется, что write-роуты не
добавляют себе второй барьер и не переопределяют единый отказ: cookie-запрос
без CSRF режется до сценария, а уже проверенный Bearer-principal проходит без
CSRF-заголовка.
"""

from __future__ import annotations

from typing import Any

from httpx import ASGITransport, AsyncClient
from tests.unit.ui_reflex.api.write_support import (
    CONVERSATION,
    CommandUseCase,
    FakeContainer,
    SessionService,
    conversation_page,
    run_record,
    session,
)

from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY
from src.ui_reflex.api.router import build_api_app

_URL = f'/conversations/{CONVERSATION}/turns'
_KEY = 'idempotency-key'


class _BearerPrincipal:
    """Внешний Bearer-middleware W3: кладёт проверенный principal в scope."""

    def __init__(self, app: Any, *, user_id: str) -> None:
        self._app = app
        self._user_id = user_id

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope['type'] == 'http':
            scope.setdefault('state', {})[PRINCIPAL_SCOPE_KEY] = session(self._user_id)
        await self._app(scope, receive, send)


def _container(*, accept: CommandUseCase | None = None, auth: SessionService | None = None) -> FakeContainer:
    """Контейнер с приёмом хода."""
    return FakeContainer(
        auth_service=auth or SessionService(),
        accept_turn_use_case=accept or CommandUseCase(result=run_record()),
        get_conversation_page_query=CommandUseCase(result=conversation_page()),
    )


async def test_write_without_credentials_is_csrf_rejected(make_client) -> None:
    """Без cookie и Bearer cookie-барьер отвечает 403 `csrf_rejected` до сценария."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(_URL, json={'text': 'привет'}, headers={_KEY: 'k-1'})

    # Assert
    assert response.status_code == 403
    assert response.json()['code'] == 'csrf_rejected'
    assert accept.calls == []


async def test_bearer_without_principal_is_unauthenticated(make_client) -> None:
    """`Authorization` без разрешённого principal не откатывается на cookie: 401."""
    # Arrange
    accept = CommandUseCase(result=run_record())

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(
            _URL,
            json={'text': 'привет'},
            headers={'authorization': 'Bearer revoked', _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'
    assert accept.calls == []


async def test_cookie_write_requires_csrf_header(make_client, auth_headers) -> None:
    """Cookie-запрос без `X-Sisyphus-CSRF` — 403 `csrf_rejected` до сценария."""
    # Arrange
    accept = CommandUseCase(result=run_record())
    cookie_only = {'origin': auth_headers['origin'], 'cookie': auth_headers['cookie'], _KEY: 'k-1'}

    # Act
    async with make_client(_container(accept=accept)) as client:
        response = await client.post(_URL, json={'text': 'привет'}, headers=cookie_only)

    # Assert
    assert response.status_code == 403
    assert response.json()['code'] == 'csrf_rejected'
    assert accept.calls == []


async def test_bearer_write_skips_csrf(monkeypatch) -> None:
    """Bearer не ambient credential: principal из внешнего middleware идёт без CSRF."""
    # Arrange
    accept = CommandUseCase(result=run_record())
    container = _container(accept=accept)
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.api.writes.common.get_app_container', lambda: container)
    app = _BearerPrincipal(
        build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False))),
        user_id='u-token',
    )

    # Act
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example') as client:
        response = await client.post(
            _URL,
            json={'text': 'привет'},
            headers={'authorization': 'Bearer token-value', _KEY: 'k-1'},
        )

    # Assert
    assert response.status_code == 200
    assert accept.calls[0].user_id == 'u-token'
