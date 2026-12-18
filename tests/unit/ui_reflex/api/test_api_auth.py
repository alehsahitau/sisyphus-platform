# mypy: disable-error-code="no-untyped-def,arg-type"
"""Cookie-барьер `/api/v1`: CSRF, Origin, сессия и Bearer-задел."""

from __future__ import annotations

from types import SimpleNamespace

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.api.conftest import auth_service

from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus


def _principal() -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id='u-1',
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
    )


class _Resolver:
    """Сервис сессий, считающий вызовы и умеющий отказывать."""

    def __init__(self, principal: AuthenticatedSessionDTO | None, *, error: Exception | None = None) -> None:
        self._principal = principal
        self._error = error
        self.calls = 0

    async def resolve(self, _token: str) -> AuthenticatedSessionDTO | None:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._principal


async def test_cookie_request_without_csrf_is_403(make_client, principal, auth_headers) -> None:
    """Cookie-запрос без `X-Sisyphus-CSRF` отклоняется до чтения сессии."""
    resolver = _Resolver(principal)
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolver.resolve))
    headers = {key: value for key, value in auth_headers.items() if key != 'x-sisyphus-csrf'}

    async with make_client(container) as client:
        response = await client.get('/me', headers=headers)

    assert response.status_code == 403
    assert response.json()['code'] == 'csrf_rejected'
    assert resolver.calls == 0


async def test_cookie_request_from_foreign_origin_is_403(make_client, principal, auth_headers) -> None:
    """Чужой Origin отклоняется тем же 403."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=_Resolver(principal).resolve))
    headers = {**auth_headers, 'origin': 'https://evil.example'}

    async with make_client(container) as client:
        response = await client.get('/me', headers=headers)

    assert response.status_code == 403
    assert response.json()['code'] == 'csrf_rejected'


async def test_missing_session_is_401(make_client, auth_headers) -> None:
    """Без действующей сессии — 401 `unauthenticated`."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=_Resolver(None).resolve))

    async with make_client(container) as client:
        response = await client.get('/me', headers=auth_headers)

    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'


async def test_authorization_header_without_principal_does_not_fall_back_to_cookie(
    make_client, principal, auth_headers
) -> None:
    """Явный `Authorization` без principal не откатывается на cookie."""
    resolver = _Resolver(principal)
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolver.resolve))
    headers = {**auth_headers, 'authorization': 'Bearer unknown'}

    async with make_client(container) as client:
        response = await client.get('/me', headers=headers)

    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'
    assert resolver.calls == 0


async def test_session_error_is_503(make_client, auth_headers) -> None:
    """Сбой проверки сессии — 503, а не 401."""
    container = SimpleNamespace(
        auth_service=SimpleNamespace(resolve=_Resolver(None, error=RuntimeError('db down')).resolve)
    )

    async with make_client(container) as client:
        response = await client.get('/me', headers=auth_headers)

    assert response.status_code == 503
    assert response.json()['code'] == 'api_unavailable'


async def test_cookie_principal_is_cached_for_recheck_window(make_client, principal, auth_headers, monkeypatch) -> None:
    """В окне перепроверки повторный запрос не ходит в auth_service.resolve."""
    # Arrange
    now = [100.0]
    monkeypatch.setattr('src.application.identity.auth._monotonic', lambda: now[0])
    resolver = _Resolver(principal)
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolver.resolve))

    # Act
    async with make_client(container) as client:
        first = await client.get('/me', headers=auth_headers)
        cached = await client.get('/me', headers=auth_headers)
        now[0] = 105.1
        refreshed = await client.get('/me', headers=auth_headers)

    # Assert
    assert first.status_code == cached.status_code == refreshed.status_code == 200
    assert resolver.calls == 2


async def test_cookie_revocation_visible_after_recheck_window(
    make_client, principal, auth_headers, monkeypatch
) -> None:
    """Отзыв закрывает доступ не позже окна перепроверки, как у UI-сессии."""
    # Arrange
    now = [200.0]
    monkeypatch.setattr('src.application.identity.auth._monotonic', lambda: now[0])
    resolver = _Resolver(principal)
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolver.resolve))

    # Act
    async with make_client(container) as client:
        allowed = await client.get('/me', headers=auth_headers)
        resolver._principal = None
        still_cached = await client.get('/me', headers=auth_headers)
        now[0] = 205.1
        after_window = await client.get('/me', headers=auth_headers)

    # Assert
    assert allowed.status_code == still_cached.status_code == 200
    assert after_window.status_code == 401
    assert after_window.json()['code'] == 'unauthenticated'


async def test_principal_is_propagated_to_handler(make_client, principal, auth_headers) -> None:
    """Проверенный principal доходит до обработчика."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))

    async with make_client(container) as client:
        response = await client.get('/me', headers=auth_headers)

    assert response.json()['user_id'] == 'u-1'


async def test_body_over_limit_is_413_without_reading_stream(make_client, principal, auth_headers) -> None:
    """Тело больше 64 КиБ отклоняется 413 `payload_too_large`."""
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=auth_service(principal)))

    async with make_client(container) as client:
        response = await client.request(
            'GET',
            '/me',
            content=b'x' * (64 * 1024 + 1),
            headers={**auth_headers, 'content-length': str(64 * 1024 + 1)},
        )

    assert response.status_code == 413
    assert response.json()['code'] == 'payload_too_large'


async def test_csrf_rejection_logs_warning_with_code(make_client, principal, auth_headers) -> None:
    """403 cookie-барьера пишется WARNING с `code`."""
    buf, _ = _capture_json_logs()
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=_Resolver(principal).resolve))
    headers = {key: value for key, value in auth_headers.items() if key != 'x-sisyphus-csrf'}

    async with make_client(container) as client:
        await client.get('/me', headers=headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']

    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'csrf_rejected'
    assert records[0]['http_status'] == 403


async def test_missing_session_logs_warning_with_code(make_client, auth_headers) -> None:
    """401 без сессии пишется WARNING с `code`."""
    buf, _ = _capture_json_logs()
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=_Resolver(None).resolve))

    async with make_client(container) as client:
        await client.get('/me', headers=auth_headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']

    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'unauthenticated'
    assert records[0]['http_status'] == 401


async def test_bearer_without_principal_logs_warning_with_reason(make_client, principal, auth_headers) -> None:
    """Явный `Authorization` без principal логирует причину отказа."""
    buf, _ = _capture_json_logs()
    resolver = _Resolver(principal)
    container = SimpleNamespace(auth_service=SimpleNamespace(resolve=resolver.resolve))
    headers = {**auth_headers, 'authorization': 'Bearer unknown'}

    async with make_client(container) as client:
        await client.get('/me', headers=headers)

    records = [item for item in _parse_json_lines(buf) if item['message'] == 'api: запрос отклонён']

    assert records
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'unauthenticated'
    assert records[0]['reason'] == 'bearer_without_principal'
    assert resolver.calls == 0
