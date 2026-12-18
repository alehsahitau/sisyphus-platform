"""Роуты управления CLI-токенами: R3 (cookie-only создание) и ownership A/B.

Сценарии идут по HTTP поверх собранного `api_app`: проверяется контракт
эндпоинтов, а не только прикладной слой. Ошибки cookie-барьера (CSRF) здесь не
дублируются — их закрывает W2.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.routing import Mount
from tests.support.storage import InMemoryApiTokenRepository, InMemoryUserRepository

from src.application.identity.api_tokens import (
    ApiTokenAuthService,
    CreateApiTokenUseCase,
    ListApiTokensQuery,
    RevokeApiTokenUseCase,
)
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.infrastructure.security.login_throttle import InMemoryLoginThrottle
from src.ui_reflex.api.router import build_api_app
from src.ui_reflex.auth.bearer import ApiTokenAuthMiddleware, reset_api_token_checks

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_OWNER = 'u-owner'
_STRANGER = 'u-stranger'
_COOKIE = 'sid-token-' + 'x' * 32

_COOKIE_HEADERS = {
    'origin': 'https://app.example',
    'x-sisyphus-csrf': '1',
    'cookie': f'__Host-sisyphus_sid={_COOKIE}',
}


@pytest.fixture(autouse=True)
def _clean_checks() -> None:
    """Модульный кэш подтверждений живёт процесс: тест начинает с пустого."""
    reset_api_token_checks()


class _Stack:
    """Собранные адаптеры и сценарии CLI-токенов на тестовых двойниках."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.users = InMemoryUserRepository()
        self.users.register_user(user_id=_OWNER, username='owner', password='secret-owner')  # noqa: S106 - тестовый пароль
        self.users.register_user(user_id=_STRANGER, username='stranger', password='secret-stranger')  # noqa: S106 - тестовый пароль
        self.tokens = InMemoryApiTokenRepository()
        self.throttle = InMemoryLoginThrottle()
        self.auth_service = ApiTokenAuthService(users=self.users, tokens=self.tokens, throttle=self.throttle)
        self.create = CreateApiTokenUseCase(tokens=self.tokens)
        self.list = ListApiTokensQuery(tokens=self.tokens)
        self.revoke = RevokeApiTokenUseCase(tokens=self.tokens)
        self.container = SimpleContainer(
            api_token_auth_service=self.auth_service,
            create_api_token_use_case=self.create,
            list_api_tokens_query=self.list,
            revoke_api_token_use_case=self.revoke,
            resolved_user_id=_OWNER,
        )
        for target in (
            'src.ui_reflex.auth.bearer.get_app_container',
            'src.ui_reflex.api.auth.get_app_container',
            'src.ui_reflex.api.tokens_routes.get_app_container',
        ):
            monkeypatch.setattr(target, lambda: self.container)

    def client(self) -> AsyncClient:
        # Та же композиция, что в стенде: API смонтирован под `/api/v1`, а
        # Bearer-барьер стоит снаружи монтирования и режет путь по префиксу.
        inner = build_api_app(ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
        app = Starlette(routes=[Mount('/api/v1', app=inner)])
        app.add_middleware(ApiTokenAuthMiddleware)
        return AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example')

    async def issue(self, user_id: str, name: str = 'CLI') -> Any:
        return await CreateApiTokenUseCase(tokens=self.tokens).execute(user_id=user_id, name=name)


class SimpleContainer:
    """Контейнер-заглушка: только прикладная поверхность, нужная роутам."""

    def __init__(self, *, resolved_user_id: str, **fields: Any) -> None:
        self.__dict__.update(fields)
        self.auth_service = _SessionService(resolved_user_id)


class _SessionService:
    """Cookie-сессия владельца: роуты получают principal без Reflex-состояния."""

    def __init__(self, user_id: str) -> None:
        self._user_id = user_id
        self.calls = 0

    async def resolve(self, _token: str) -> AuthenticatedSessionDTO:
        self.calls += 1
        return AuthenticatedSessionDTO(
            user_id=self._user_id,
            username='owner',
            role='user',
            onboarding_status=OnboardingStatus.ONBOARDED,
            locale='ru',
        )


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> _Stack:
    """Изолированный набор адаптеров и подменённый контейнер."""
    return _Stack(monkeypatch)


@pytest.fixture
async def client(stack: _Stack) -> AsyncIterator[AsyncClient]:
    """ASGI-клиент поверх собранного API."""
    async with stack.client() as async_client:
        yield async_client


async def test_create_requires_cookie_session(stack: _Stack, client: AsyncClient) -> None:
    """R3: Bearer не выпускает новые credential — 403 `cookie_required` и ни одной строки."""
    # Arrange
    issued = await stack.issue(_OWNER, 'старый')

    # Act
    response = await client.post(
        '/api/v1/tokens',
        json={'name': 'из CLI'},
        headers={'authorization': f'Bearer {issued.token}'},
    )

    # Assert
    assert response.status_code == 403
    assert response.json()['code'] == 'cookie_required'
    assert len(await stack.tokens.list_for_user(_OWNER)) == 1


async def test_create_returns_raw_token_once(stack: _Stack, client: AsyncClient) -> None:
    """201 отдаёт сырой токен один раз, список его не повторяет."""
    # Arrange / Act
    created = await client.post('/api/v1/tokens', json={'name': 'ноутбук'}, headers=_COOKIE_HEADERS)
    listed = await client.get('/api/v1/tokens', headers=_COOKIE_HEADERS)

    # Assert
    assert created.status_code == 201
    body = created.json()
    assert body['ok'] is True
    assert body['name'] == 'ноутбук'
    assert body['token'].startswith(body['token_prefix'])
    assert body['expires_at'] is None
    assert created.headers['cache-control'] == 'no-store'
    assert listed.status_code == 200
    rows = listed.json()['tokens']
    assert [row['token_id'] for row in rows] == [body['token_id']]
    assert body['token'] not in listed.text
    assert 'token_hash' not in listed.text


async def test_token_error_message_follows_request_locale(stack: _Stack, client: AsyncClient) -> None:
    """Ошибки `/api/v1/tokens` локализуются по языку запроса, код остаётся машинным."""
    from src.ui_reflex.i18n import CATALOGS  # noqa: PLC0415 - нужен только этой проверке

    response = await client.post(
        '/api/v1/tokens',
        params={'locale': 'en'},
        json={'name': '  '},
        headers=_COOKIE_HEADERS,
    )

    body = response.json()
    assert response.status_code == 422
    assert body['code'] == 'invalid_command'
    assert body['message'] == CATALOGS['en']['errors.invalid_command']


async def test_list_returns_only_owner_tokens(stack: _Stack, client: AsyncClient) -> None:
    """Владелец A видит свои строки и ни одной строки B."""
    # Arrange
    await stack.issue(_OWNER, 'A')
    await stack.issue(_STRANGER, 'B')

    # Act
    response = await client.get('/api/v1/tokens', headers=_COOKIE_HEADERS)

    # Assert
    assert response.status_code == 200
    names = [row['name'] for row in response.json()['tokens']]
    assert names == ['A']


async def test_revoke_foreign_token_is_same_404_and_leaves_row(stack: _Stack, client: AsyncClient) -> None:
    """Чужой токен: 404 как у несуществующего, строка владельца не меняется."""
    # Arrange
    foreign = await stack.issue(_STRANGER, 'B')

    # Act
    response = await client.delete(f'/api/v1/tokens/{foreign.summary.token_id}', headers=_COOKIE_HEADERS)

    # Assert
    assert response.status_code == 404
    assert response.json()['code'] == 'not_found'
    stored = await stack.tokens.list_for_user(_STRANGER)
    assert stored[0].revoked_at is None


async def test_delete_with_bearer_needs_no_csrf(stack: _Stack, client: AsyncClient) -> None:
    """R4: Bearer не ambient credential, поэтому отзыв идёт без CSRF-заголовка."""
    # Arrange
    issued = await stack.issue(_OWNER, 'CLI')

    # Act
    response = await client.delete(
        f'/api/v1/tokens/{issued.summary.token_id}',
        headers={'authorization': f'Bearer {issued.token}'},
    )

    # Assert
    assert response.status_code == 200
    assert response.json() == {'ok': True}
    stored = await stack.tokens.list_for_user(_OWNER)
    assert stored[0].revoked_at is not None


async def test_get_with_bearer_lists_tokens(stack: _Stack, client: AsyncClient) -> None:
    """Список доступен и по Bearer: `sisyphus logout` не требует cookie."""
    # Arrange
    issued = await stack.issue(_OWNER, 'CLI')
    await stack.issue(_OWNER, 'второй')

    # Act
    response = await client.get('/api/v1/tokens', headers={'authorization': f'Bearer {issued.token}'})

    # Assert
    assert response.status_code == 200
    assert {row['name'] for row in response.json()['tokens']} == {'CLI', 'второй'}


async def test_revoked_bearer_is_rejected_on_next_check(stack: _Stack, client: AsyncClient) -> None:
    """После отзыва тот же Bearer получает единый 401, а не список."""
    # Arrange
    issued = await stack.issue(_OWNER, 'CLI')
    await stack.revoke.execute(user_id=_OWNER, token_id=issued.summary.token_id)

    # Act
    response = await client.get('/api/v1/tokens', headers={'authorization': f'Bearer {issued.token}'})

    # Assert
    assert response.status_code == 401
    assert response.json()['code'] == 'unauthenticated'


async def test_empty_name_is_422_without_row(stack: _Stack, client: AsyncClient) -> None:
    """Пустое имя — отказ сценария, а не 500 и не пустая строка в списке."""
    # Act
    response = await client.post('/api/v1/tokens', json={'name': '  '}, headers=_COOKIE_HEADERS)

    # Assert
    assert response.status_code == 422
    assert response.json()['code'] == 'invalid_command'
    assert await stack.tokens.list_for_user(_OWNER) == ()
