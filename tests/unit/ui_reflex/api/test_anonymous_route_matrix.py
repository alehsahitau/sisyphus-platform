# mypy: disable-error-code="no-untyped-def,arg-type"
"""Анонимный доступ ко всем маршрутам `/api/v1` и auth-границе: единый 401.

Матрица строится из фактических таблиц `READ_ROUTES`/`WRITE_ROUTES`: новый
маршрут не появится на публичной поверхности незамеченным. Запрос идёт с
доверенным Origin и CSRF-заголовком (как same-origin браузер), но без
credential — барьер обязан ответить `401 unauthenticated` до обработчика.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.ui_reflex.api.conftest import auth_service

from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.router import READ_ROUTES, WRITE_ROUTES, build_api_app
from src.ui_reflex.auth.routes import auth_app

_PATH_PARAM = re.compile(r'\{[^}]+\}')


def _route_cases() -> list[tuple[str, str]]:
    """Все HTTP-методы фактических маршрутов API v1, включая HEAD."""
    cases: list[tuple[str, str]] = []
    for route in (*READ_ROUTES, *WRITE_ROUTES):
        path = _PATH_PARAM.sub('sample', str(route.path))
        for method in sorted(route.methods or ()):
            cases.append((method, path))
    return cases


_ROUTE_CASES = _route_cases()


def _anonymous_headers() -> dict[str, str]:
    """Same-origin заголовки без cookie и без Authorization."""
    return {'origin': 'https://app.example', 'x-sisyphus-csrf': '1'}


def test_route_matrix_is_not_empty_and_covers_writes() -> None:
    """Матрица видит все маршруты, включая токены, ходы и решения."""
    paths = {path for _method, path in _ROUTE_CASES}
    expected = {
        '/me',
        '/capabilities',
        '/conversations',
        '/conversations/sample/state',
        '/conversations/sample/snapshot',
        '/conversations/sample/messages',
        '/conversations/sample/view',
        '/runs',
        '/runs/sample',
        '/runs/sample/events',
        '/tokens',
        '/tokens/sample',
        '/conversations/sample/turns',
        '/runs/sample/messages',
        '/runs/sample/steer',
        '/runs/sample/cancel',
        '/proposals/sample/decision',
    }
    assert expected <= paths
    assert all('{' not in path for _method, path in _ROUTE_CASES)


def test_route_tables_cover_built_application_routes() -> None:
    """Матрица строится из тех же маршрутов, что попадают в приложение."""
    app = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
    table_paths = {str(route.path) for route in (*READ_ROUTES, *WRITE_ROUTES)}
    app_paths = {str(route.path) for route in app.routes if hasattr(route, 'path')}

    assert table_paths == app_paths


@pytest.mark.parametrize(('method', 'path'), _ROUTE_CASES)
async def test_anonymous_request_is_401_for_every_route(
    make_client,
    method: str,
    path: str,
) -> None:
    """Без cookie/Bearer каждый маршрут отвечает 401 и не кэширует отказ."""
    # Arrange: контейнер не должен вызываться до отказа барьера.
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(None)))

    # Act
    async with make_client(container) as client:
        response = await client.request(
            method, path, headers=_anonymous_headers(), json={} if method not in {'GET', 'HEAD'} else None
        )

    # Assert
    assert response.status_code == 401, f'{method} {path}: {response.status_code}'
    assert response.headers['cache-control'] == 'no-store'
    if method != 'HEAD':
        assert response.json()['code'] == 'unauthenticated'


@pytest.mark.parametrize('method', ['HEAD', 'OPTIONS'])
async def test_anonymous_head_and_options_are_rejected_before_router(make_client, method: str) -> None:
    """HEAD/OPTIONS не обходят cookie-барьер и не раскрывают маршрут."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(None)))

    async with make_client(container) as client:
        response = await client.request(method, '/me', headers=_anonymous_headers())

    assert response.status_code == 401
    assert response.headers['cache-control'] == 'no-store'
    if method != 'HEAD':
        assert response.json()['code'] == 'unauthenticated'


async def test_auth_app_mount_keeps_anonymous_401_for_api_and_transcribe(monkeypatch) -> None:
    """Смонтированный `/api/v1` и `/api/transcribe` одинаково закрыты для анонима."""
    # Arrange: обработчик transcribe создаёт контейнер до проверки токена.
    monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', SimpleNamespace)
    monkeypatch.setattr('src.ui_reflex.auth.routes.get_app_container', SimpleNamespace)
    transport = ASGITransport(app=auth_app)

    # Act
    async with AsyncClient(transport=transport, base_url='https://app.example') as client:
        api_me = await client.get('/api/v1/me', headers=_anonymous_headers())
        transcribe = await client.post('/api/transcribe', content=b'audio', headers=_anonymous_headers())

    # Assert
    for response in (api_me, transcribe):
        assert response.status_code == 401
        assert response.json()['code'] == 'unauthenticated'
        assert response.headers['cache-control'] == 'no-store'
