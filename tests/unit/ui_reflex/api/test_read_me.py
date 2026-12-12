# mypy: disable-error-code="no-untyped-def,arg-type"
"""`GET /api/v1/me`: только серверный principal, без email и сессии."""

from __future__ import annotations

from types import SimpleNamespace

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import TOKEN, auth_service


async def test_me_returns_server_principal_fields(make_client, principal, auth_headers) -> None:
    """Ответ содержит поля principal и версию API."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))

    async with make_client(container) as client:
        response = await client.get('/me', headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body['ok'] is True
    assert body['api_version'] == 'v1'
    assert body['user_id'] == 'u-1'
    assert body['username'] == 'alice'
    assert body['role'] == 'user'
    assert body['onboarding_status'] == 'onboarded'
    assert body['locale'] == 'ru'
    assert body['palette'] is None


async def test_me_never_returns_email_or_session_token(make_client, principal, auth_headers) -> None:
    """Email, пароль и токен сессии не попадают в DTO."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))

    async with make_client(container) as client:
        response = await client.get('/me', headers=auth_headers)

    body = response.json()
    assert 'email' not in body
    assert 'token' not in body
    assert 'session' not in body


async def test_request_is_logged_debug_without_pii(make_client, principal, auth_headers) -> None:
    """Обработанный запрос пишется DEBUG без username и cookie."""
    buf, _ = _capture_json_logs()
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))

    async with make_client(container) as client:
        await client.get('/me', headers=auth_headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос обработан']

    assert records
    assert records[0]['level'] == 'DEBUG'
    assert records[0]['user_id'] == 'u-1'
    assert 'alice' not in buf.getvalue()
    assert TOKEN not in buf.getvalue()
