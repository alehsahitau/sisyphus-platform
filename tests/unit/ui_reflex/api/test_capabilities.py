# mypy: disable-error-code="no-untyped-def,arg-type"
"""`GET /api/v1/capabilities`: версии протокола, лимиты и фичи."""

from __future__ import annotations

from types import SimpleNamespace

from tests.unit.ui_reflex.api.conftest import auth_service

from src.ui_reflex.api import view as view_module


def _container(principal) -> SimpleNamespace:
    return SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))


async def test_capabilities_requires_principal(make_client, principal, auth_headers) -> None:
    """Без principal маршрут закрыт тем же барьером, что остальной `/api/v1`."""
    anonymous = {key: value for key, value in auth_headers.items() if key != 'cookie'}

    async with make_client(_container(principal)) as client:
        response = await client.get('/capabilities', headers=anonymous)

    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'


async def test_capabilities_returns_protocol_and_limits(make_client, principal, auth_headers) -> None:
    """Ответ содержит версии, локали, лимиты и фичи."""
    async with make_client(_container(principal)) as client:
        response = await client.get('/capabilities', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body['ok'] is True
    assert body['protocol_version'] == view_module.PROTOCOL_VERSION
    assert body['view_schema_version'] == view_module.VIEW_SCHEMA_VERSION
    assert body['locales'] == ['ru', 'en']
    assert body['limits']['view_events_max'] == view_module.VIEW_EVENTS_MAX
    assert body['features']['view_models'] is True
    assert body['features']['sse'] is False


async def test_capabilities_does_not_require_locale(make_client, principal, auth_headers) -> None:
    """Capabilities — машинный контракт: `locale` не меняет ответ."""
    async with make_client(_container(principal)) as client:
        plain = await client.get('/capabilities', headers=auth_headers)
        localized = await client.get('/capabilities', params={'locale': 'en'}, headers=auth_headers)

    assert plain.status_code == localized.status_code == 200
    assert plain.json() == localized.json()
