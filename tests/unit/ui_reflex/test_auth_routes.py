"""Тесты HTTP-границы сессии: HttpOnly-cookie и CSRF-барьер."""

from __future__ import annotations

import functools
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.agent_core.persistence.schema_version import expected_schema_head
from src.application.errors import TooManyAttemptsError
from src.application.identity.auth import DEFAULT_SESSION_TTL
from src.application.identity.dto import PasswordResetRequestResult
from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.runtime_env import RuntimeEnvConfig
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.auth import routes as auth_routes
from src.ui_reflex.auth.http import SESSION_MAX_AGE
from src.ui_reflex.auth.routes import (
    CSRF_HEADER,
    SESSION_COOKIE,
    auth_app,
    read_session_cookie,
    session_cookie_name,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

_TOKEN = 'sid-token-' + 'x' * 32

#: Владелец сессии в fake-сервисе; PII (`username`) в лог попадать не должен.
_USER_ID = 'usr-auth'
_USERNAME = 'alice'

_HEADERS = {
    'origin': 'https://app.example',
    CSRF_HEADER: '1',
}


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешить тестовый origin в CSRF-проверке."""
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://app.example',))


@pytest.fixture(autouse=True)
def _isolated_runtime_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Cookie-политика читается из RuntimeEnvConfig без личного `.env.local`."""
    monkeypatch.setattr(RuntimeEnvConfig, 'env_files', ())
    monkeypatch.delenv('SISYPHUS_SESSION_COOKIE_SECURE', raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _container(*, login: Any = None, logout: Any = None, resolve: Any = None) -> Any:
    """Fake-контейнер с сервисом сессий."""

    async def _ready(*_: Any, **__: Any) -> None:
        return None

    async def _deny(*_: Any, **__: Any) -> None:
        raise AssertionError('сервис сессий не должен вызываться')

    async def _no_principal(*_: Any, **__: Any) -> None:
        return None

    return SimpleNamespace(
        ensure_runtime_ready=_ready,
        auth_service=SimpleNamespace(
            login=login or _deny,
            logout=logout or _deny,
            resolve=resolve or _no_principal,
        ),
    )


@asynccontextmanager
async def _client() -> AsyncGenerator[AsyncClient]:
    """HTTP-клиент поверх ASGI-приложения роутов."""
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='https://app.example') as client:
        yield client


def _session() -> Any:
    """Успешный результат входа."""
    return SimpleNamespace(
        token=_TOKEN,
        user=SimpleNamespace(user_id=_USER_ID, username=_USERNAME),
        expires_at=datetime(2026, 11, 8, tzinfo=UTC),
    )


async def test_login_sets_httponly_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """Успешный вход выдаёт HttpOnly+Secure+SameSite cookie и не возвращает токен в теле."""
    # `.env` локального стенда отключает Secure для http://localhost; тест
    # проверяет защищённый режим независимо от окружения.
    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '1')

    async def _login(username: str, password: str) -> Any:
        assert (username, password) == ('alice', 'secret')
        return _session()

    monkeypatch.setattr(auth_routes, 'get_app_container', functools.partial(_container, login=_login))

    async with _client() as client:
        response = await client.post('/auth/login', json={'username': 'alice', 'password': 'secret'}, headers=_HEADERS)

    assert response.status_code == 200
    assert response.json() == {'ok': True, 'expires_at': '2026-11-08T00:00:00+00:00'}
    cookie = response.headers['set-cookie'].lower()
    assert 'httponly' in cookie
    assert 'secure' in cookie
    assert 'samesite=lax' in cookie
    assert 'path=/' in cookie
    assert session_cookie_name().lower() in cookie
    assert _TOKEN not in response.text


async def test_login_info_carries_user_id_without_pii(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFO входа несёт `user_id`, но не username/email."""
    # Arrange: вход успешен; лог пишется в буфер.
    clear_log_context()
    buf, _ = _capture_json_logs()

    async def _login(_username: str, _password: str) -> Any:
        return _session()

    monkeypatch.setattr(auth_routes, 'get_app_container', functools.partial(_container, login=_login))

    # Act
    async with _client() as client:
        response = await client.post('/auth/login', json={'username': 'alice', 'password': 'secret'}, headers=_HEADERS)

    # Assert: событие входа имеет уровень INFO и владельца; PII в записи нет.
    assert response.status_code == 200
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'auth: сессия выдана']
    assert len(records) == 1
    assert records[0]['level'] == 'INFO'
    assert records[0]['user_id'] == _USER_ID
    assert _USERNAME not in str(records[0])


async def test_login_rejects_wrong_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неверный пароль — 401 без cookie."""

    async def _login(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(auth_routes, 'get_app_container', functools.partial(_container, login=_login))

    async with _client() as client:
        response = await client.post('/auth/login', json={'username': 'alice', 'password': 'bad'}, headers=_HEADERS)

    assert response.status_code == 401
    assert 'set-cookie' not in response.headers


async def test_login_without_csrf_header_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без кастомного заголовка запрос не доходит до сервиса сессий."""
    monkeypatch.setattr(auth_routes, 'get_app_container', _container)

    async with _client() as client:
        response = await client.post('/auth/login', json={'username': 'alice', 'password': 'secret'})

    assert response.status_code == 403


async def test_login_with_foreign_origin_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужой Origin отклоняется даже с CSRF-заголовком."""
    monkeypatch.setattr(auth_routes, 'get_app_container', _container)

    async with _client() as client:
        response = await client.post(
            '/auth/login',
            json={'username': 'alice', 'password': 'secret'},
            headers={'origin': 'https://evil.example', CSRF_HEADER: '1'},
        )

    assert response.status_code == 403


async def test_login_surfaces_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Исчерпанный лимит попыток возвращает 429 с паузой."""

    async def _login(*_: Any, **__: Any) -> None:
        raise TooManyAttemptsError('Слишком много попыток входа. Повторите позже.', details={'retry_after_seconds': 42})

    monkeypatch.setattr(auth_routes, 'get_app_container', functools.partial(_container, login=_login))

    async with _client() as client:
        response = await client.post('/auth/login', json={'username': 'alice', 'password': 'secret'}, headers=_HEADERS)

    assert response.status_code == 429
    assert response.json()['retry_after_seconds'] == 42


async def test_login_empty_fields_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустые поля не вызывают сервис."""
    monkeypatch.setattr(auth_routes, 'get_app_container', _container)

    async with _client() as client:
        response = await client.post('/auth/login', json={'username': '', 'password': ''}, headers=_HEADERS)

    assert response.status_code == 400


async def test_logout_revokes_session_and_deletes_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выход отзывает токен из cookie и удаляет cookie."""
    revoked: list[str] = []

    async def _logout(token: str) -> None:
        revoked.append(token)

    monkeypatch.setattr(auth_routes, 'get_app_container', functools.partial(_container, logout=_logout))

    async with _client() as client:
        response = await client.post('/auth/logout', headers={**_HEADERS, 'cookie': f'{SESSION_COOKIE}={_TOKEN}'})

    assert response.status_code == 200
    assert revoked == [_TOKEN]
    assert 'max-age=0' in response.headers['set-cookie'].lower()


async def test_logout_info_carries_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFO выхода несёт `user_id` владельца отозванной сессии."""
    # Arrange: сессия разрешается до отзыва, выход успешен.
    clear_log_context()
    buf, _ = _capture_json_logs()
    revoked: list[str] = []

    async def _logout(token: str) -> None:
        revoked.append(token)

    async def _resolve(_token: str) -> Any:
        return SimpleNamespace(user_id=_USER_ID)

    monkeypatch.setattr(
        auth_routes,
        'get_app_container',
        functools.partial(_container, logout=_logout, resolve=_resolve),
    )

    # Act
    async with _client() as client:
        response = await client.post('/auth/logout', headers={**_HEADERS, 'cookie': f'{SESSION_COOKIE}={_TOKEN}'})

    # Assert: выход выполнен, INFO содержит владельца.
    assert response.status_code == 200
    assert revoked == [_TOKEN]
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'auth: сессия завершена']
    assert len(records) == 1
    assert records[0]['level'] == 'INFO'
    assert records[0]['user_id'] == _USER_ID


async def test_logout_failure_is_not_reported_as_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка server-side revoke не удаляет cookie и не возвращает ok."""

    async def _logout(token: str) -> None:
        del token
        raise RuntimeError('database unavailable')

    monkeypatch.setattr(auth_routes, 'get_app_container', functools.partial(_container, logout=_logout))

    async with _client() as client:
        response = await client.post('/auth/logout', headers={**_HEADERS, 'cookie': f'{SESSION_COOKIE}={_TOKEN}'})

    assert response.status_code == 503
    assert response.json()['ok'] is False
    assert 'set-cookie' not in response.headers


async def test_logout_resolve_failure_reports_503_without_dropping_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступный `resolve` не подтверждает отзыв и не сбрасывает cookie локально."""
    # Arrange: сессию не удалось разрешить, отзыв не должен вызываться.
    resolved: list[str] = []
    revoked: list[str] = []

    async def _resolve(token: str) -> Any:
        resolved.append(token)
        raise RuntimeError('database unavailable')

    async def _logout(token: str) -> None:
        revoked.append(token)

    monkeypatch.setattr(
        auth_routes,
        'get_app_container',
        functools.partial(_container, logout=_logout, resolve=_resolve),
    )

    # Act
    async with _client() as client:
        response = await client.post('/auth/logout', headers={**_HEADERS, 'cookie': f'{SESSION_COOKIE}={_TOKEN}'})

    # Assert: клиент видит ошибку сервера, cookie остаётся, отзыв не выполнялся.
    assert resolved == [_TOKEN]
    assert revoked == []
    assert response.status_code == 503
    assert response.json() == {
        'ok': False,
        'code': 'auth_unavailable',
        'message': 'Не удалось завершить сессию на сервере. Повторите выход.',
    }
    assert 'set-cookie' not in response.headers


async def test_logout_without_csrf_header_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """CSRF-барьер действует и на выход."""
    monkeypatch.setattr(auth_routes, 'get_app_container', _container)

    async with _client() as client:
        response = await client.post('/auth/logout', headers={'cookie': f'{SESSION_COOKIE}={_TOKEN}'})

    assert response.status_code == 403


def test_session_max_age_matches_application_ttl() -> None:
    """`SESSION_MAX_AGE` cookie выводится из TTL сессии, а не дублирует число."""
    assert int(DEFAULT_SESSION_TTL.total_seconds()) == SESSION_MAX_AGE


def test_read_session_cookie_accepts_only_host_cookie_in_secure_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """В защищённом режиме legacy-cookie без `__Host-` отклоняется."""
    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '1')

    assert read_session_cookie(f'{SESSION_COOKIE}={_TOKEN}') == _TOKEN
    assert read_session_cookie(f'sisyphus_sid={_TOKEN}') == ''
    assert read_session_cookie('other=1') == ''
    assert read_session_cookie(f'{SESSION_COOKIE}=short') == ''
    assert read_session_cookie('') == ''


def test_read_session_cookie_parses_both_names_in_insecure_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """На plain-HTTP стенде legacy-имя остаётся допустимым."""
    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '0')

    assert read_session_cookie(f'{SESSION_COOKIE}={_TOKEN}') == _TOKEN
    assert read_session_cookie(f'sisyphus_sid={_TOKEN}') == _TOKEN
    assert read_session_cookie('other=1') == ''
    assert read_session_cookie('sisyphus_sid=short') == ''


def test_unusable_cookie_header_is_logged_as_debug() -> None:
    """Непригодный заголовок `Cookie` не теряет вход молча: имена видны, токен — нет."""
    # Arrange: заголовок с чужим именем и слишком коротким значением сессии.
    clear_log_context()
    buf, _ = _capture_json_logs()
    broken = f'other=1; {SESSION_COOKIE}=short'

    # Act: чтение cookie на handshake.
    token = read_session_cookie(broken)

    # Assert: токена нет, причина видна без значения.
    assert token == ''
    records = [
        item for item in _parse_json_lines(buf) if item['message'] == 'auth: cookie сессии не найдена или непригодна'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'DEBUG'
    assert records[0]['cookie_names'] == sorted(['other', SESSION_COOKIE])
    assert 'short' not in str(records[0])


def test_insecure_cookie_name_switches_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SISYPHUS_SESSION_COOKIE_SECURE=0` переключает имя на вариант без `__Host-`."""
    monkeypatch.setenv('SISYPHUS_SESSION_COOKIE_SECURE', '0')

    assert session_cookie_name() == 'sisyphus_sid'


async def test_healthz_is_liveness_without_container() -> None:
    """/healthz отвечает без обращения к БД и контейнеру."""
    async with _client() as client:
        response = await client.get('/healthz')

    assert response.status_code == 200
    assert response.json() == {'status': 'ok'}


async def test_readyz_checks_db_and_does_not_run_maintenance(monkeypatch: pytest.MonkeyPatch) -> None:
    """/readyz проверяет ping+schema и не запускает startup-maintenance."""
    calls: list[dict[str, Any]] = []

    class _Handle:
        async def ping(self) -> bool:
            return True

        async def schema_ready(self) -> bool:
            return True

        async def schema_version_status(self) -> Any:
            head = expected_schema_head()
            return SimpleNamespace(expected=head, applied=head, error=None, matches=True)

    class _ReadinessContainer:
        async def ensure_runtime_ready(self, **kwargs: Any) -> _Handle:
            calls.append(kwargs)
            return _Handle()

    monkeypatch.setattr(auth_routes, 'get_app_container', _ReadinessContainer)

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 200
    assert response.json() == {'status': 'ready'}
    assert calls == [{'check_llm_provider': False, 'run_startup_maintenance': False}]


async def test_readyz_returns_503_when_schema_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """/readyz честно отдаёт 503, если БД или схема недоступны."""

    class _Handle:
        async def ping(self) -> bool:
            return True

        async def schema_ready(self) -> bool:
            return False

    class _ReadinessContainer:
        async def ensure_runtime_ready(self, **_: Any) -> _Handle:
            return _Handle()

    monkeypatch.setattr(auth_routes, 'get_app_container', _ReadinessContainer)

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 503
    assert response.json() == {'status': 'unavailable'}


async def test_forgot_response_is_uniform_for_any_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тело и статус forgot не различают существующий и несуществующий аккаунт."""

    class _UseCase:
        mail_available = True

        async def execute(self, identifier: str, *, base_url: str, next_path: str = '') -> PasswordResetRequestResult:
            del identifier, base_url, next_path
            return PasswordResetRequestResult()

    class _ForgotContainer:
        request_password_reset_use_case = _UseCase()

        async def ensure_runtime_ready(self, **_: Any) -> None:
            return None

    monkeypatch.setattr(auth_routes, 'get_app_container', _ForgotContainer)
    responses = []
    async with _client() as client:
        for identifier in ('alice', 'nobody'):
            responses.append(await client.post('/auth/forgot', json={'identifier': identifier}, headers=_HEADERS))

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json() == responses[1].json() == {'ok': True}


def _forgot_container(seen: list[str]) -> Any:
    """Контейнер с use case восстановления, записывающим base_url."""

    class _UseCase:
        mail_available = True

        async def execute(self, identifier: str, *, base_url: str, next_path: str = '') -> PasswordResetRequestResult:
            del identifier, next_path
            seen.append(base_url)
            return PasswordResetRequestResult()

    class _Container:
        request_password_reset_use_case = _UseCase()

        async def ensure_runtime_ready(self, **_: Any) -> None:
            return None

    return _Container()


async def test_forgot_ignores_attacker_host_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подмена Host не попадает в ссылку восстановления: запрос отклоняется."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    seen: list[str] = []
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))

    async with _client() as client:
        response = await client.post(
            '/auth/forgot',
            json={'identifier': 'alice'},
            headers={**_HEADERS, 'host': 'attacker.example'},
        )

    assert response.status_code == 400
    assert response.json()['code'] == 'invalid_request'
    assert seen == []
    assert 'attacker.example' not in response.text
    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'auth: запрос восстановления отклонён: origin вне allowlist'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert 'attacker.example' not in str(records[0])


async def test_forgot_uses_allowed_origin_as_reset_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешённый origin запроса становится базой reset-ссылки без Host-инъекции."""
    seen: list[str] = []
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))

    async with _client() as client:
        response = await client.post('/auth/forgot', json={'identifier': 'alice'}, headers=_HEADERS)

    assert response.status_code == 200
    assert seen == ['https://app.example']


async def test_forgot_prefers_configured_public_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Настроенный public_base_url главнее заголовка Host."""
    seen: list[str] = []
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))

    class _FakeUiConfig:
        @staticmethod
        def load() -> Any:
            return SimpleNamespace(brand=SimpleNamespace(public_base_url='https://canonical.example'))

    monkeypatch.setattr('src.infrastructure.config.ui.UiConfig', _FakeUiConfig)

    async with _client() as client:
        response = await client.post(
            '/auth/forgot',
            json={'identifier': 'alice'},
            headers={**_HEADERS, 'host': 'attacker.example'},
        )

    assert response.status_code == 200
    assert seen == ['https://canonical.example']


def _empty_ui_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зафиксировать пустой `public_base_url` независимо от env стенда."""

    class _EmptyUiConfig:
        @staticmethod
        def load() -> Any:
            return SimpleNamespace(brand=SimpleNamespace(public_base_url=''))

    monkeypatch.setattr('src.infrastructure.config.ui.UiConfig', _EmptyUiConfig)


async def test_forgot_resolves_origin_behind_proxy_without_host_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prod-like proxy: `Host: localhost` без порта + `X-Forwarded-Proto: https` даёт разрешённый origin."""
    # Arrange: nginx срезает порт в Host, публичный origin в allowlist — `https://localhost:8443`.
    seen: list[str] = []
    _empty_ui_config(monkeypatch)
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://localhost:8443',))
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))
    transport = ASGITransport(app=auth_app)

    # Act: Origin браузера разрешён; схема и порт восстанавливаются из allowlist.
    async with AsyncClient(transport=transport, base_url='http://localhost') as client:
        response = await client.post(
            '/auth/forgot',
            json={'identifier': 'alice'},
            headers={
                CSRF_HEADER: '1',
                'origin': 'https://localhost:8443',
                'x-forwarded-proto': 'https',
            },
        )

    # Assert
    assert response.status_code == 200
    assert seen == ['https://localhost:8443']


async def test_forgot_uses_forwarded_proto_when_origin_header_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без браузерного Origin схема берётся из X-Forwarded-Proto, порт — из allowlist."""
    # Arrange
    seen: list[str] = []
    _empty_ui_config(monkeypatch)
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://localhost:8443',))
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))

    # Act
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='http://localhost') as client:
        response = await client.post(
            '/auth/forgot',
            json={'identifier': 'alice'},
            headers={CSRF_HEADER: '1', 'x-forwarded-proto': 'https'},
        )

    # Assert
    assert response.status_code == 200
    assert seen == ['https://localhost:8443']


async def test_forgot_rejects_foreign_origin_behind_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Чужой Origin отклоняется до резолвера и не попадает в reset-ссылку."""
    # Arrange
    seen: list[str] = []
    _empty_ui_config(monkeypatch)
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://localhost:8443',))
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))

    # Act
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='http://localhost') as client:
        response = await client.post(
            '/auth/forgot',
            json={'identifier': 'alice'},
            headers={
                CSRF_HEADER: '1',
                'origin': 'https://evil.example',
                'x-forwarded-proto': 'https',
            },
        )

    # Assert
    assert response.status_code == 403
    assert response.json()['code'] == 'csrf_rejected'
    assert response.headers['cache-control'] == 'no-store'
    assert seen == []


async def test_forgot_rejects_ambiguous_allowed_ports_without_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два разрешённых порта на тот же хост без Origin — отказ, а не догадка."""
    # Arrange
    seen: list[str] = []
    _empty_ui_config(monkeypatch)
    monkeypatch.setattr(
        'src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS',
        ('https://localhost:8443', 'https://localhost:9443'),
    )
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _forgot_container(seen))

    # Act
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='http://localhost') as client:
        response = await client.post(
            '/auth/forgot',
            json={'identifier': 'alice'},
            headers={CSRF_HEADER: '1', 'x-forwarded-proto': 'https'},
        )

    # Assert
    assert response.status_code == 400
    assert response.json()['code'] == 'invalid_request'
    assert seen == []


_AUTH_CSRF_PATHS = (
    '/auth/login',
    '/auth/register',
    '/auth/logout',
    '/auth/forgot',
    '/auth/reset',
    '/auth/password/request',
    '/auth/password/reset',
    '/api/transcribe',
)


@pytest.mark.parametrize('path', _AUTH_CSRF_PATHS)
@pytest.mark.parametrize(
    'headers',
    [
        {'origin': 'https://app.example'},  # нет X-Sisyphus-CSRF
        {'origin': 'https://evil.example', CSRF_HEADER: '1'},  # чужой Origin
    ],
    ids=['missing_csrf', 'foreign_origin'],
)
async def test_auth_mutating_routes_share_csrf_guard(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    headers: dict[str, str],
) -> None:
    """Все mutating auth-роуты отклоняют запрос до сценария единым 403 no-store."""
    # Arrange: контейнер не должен вызываться вообще.
    called = False

    def _deny_container() -> Any:
        nonlocal called
        called = True
        raise AssertionError('контейнер не должен вызываться при CSRF-отказе')

    monkeypatch.setattr(auth_routes, 'get_app_container', _deny_container)

    # Act
    async with _client() as client:
        response = await client.post(path, json={'identifier': 'alice'}, headers=headers)

    # Assert
    assert response.status_code == 403
    assert response.json()['code'] == 'csrf_rejected'
    assert response.headers['cache-control'] == 'no-store'
    assert called is False
