"""Общие фикстуры unit-тестов HTTP API v1 (`/api/v1`).

Клиент строится поверх `build_api_app` без Reflex-процесса; контейнер
подменяется лямбдой, поэтому cookie-сессия и прикладные запросы проверяются
изолированно.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient

from src.application.identity.auth import reset_session_checks
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.ui_reflex.api.router import build_api_app

if TYPE_CHECKING:
    from collections.abc import Callable

#: Действительный opaque-токен cookie (длина как у `token_urlsafe(32)`).
TOKEN = 'sid-token-' + 'x' * 32


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешить тестовый origin в CSRF-проверке."""
    monkeypatch.setattr('src.ui_reflex.runtime.framework_config._EFFECTIVE_ORIGINS', ('https://app.example',))


@pytest.fixture(autouse=True)
def _reset_session_cache() -> None:
    """Кэш подтверждения сессии модульный: изолируем тесты API друг от друга."""
    reset_session_checks()


@pytest.fixture
def principal() -> AuthenticatedSessionDTO:
    """Проверенный principal владельца."""
    return AuthenticatedSessionDTO(
        user_id='u-1',
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale='ru',
        palette=None,
    )


@pytest.fixture
def auth_headers() -> dict[str, str]:
    """Заголовки cookie-запроса с валидным CSRF и Origin."""
    return {
        'origin': 'https://app.example',
        'x-sisyphus-csrf': '1',
        'cookie': f'__Host-sisyphus_sid={TOKEN}',
    }


@pytest.fixture
def make_client(monkeypatch: pytest.MonkeyPatch) -> Callable[..., AsyncClient]:
    """Фабрика ASGI-клиента с подменённым контейнером и мягким лимитом."""

    def _make(container: Any, *, settings: ApiSettings | None = None) -> AsyncClient:
        monkeypatch.setattr('src.ui_reflex.api.auth.get_app_container', lambda: container)
        monkeypatch.setattr('src.ui_reflex.api.reads.get_app_container', lambda: container)
        monkeypatch.setattr('src.ui_reflex.api.writes.common.get_app_container', lambda: container)
        app = build_api_app(settings or ApiSettings.load(rate_limit=ApiRateLimitSection(enabled=False)))
        return AsyncClient(transport=ASGITransport(app=app), base_url='https://app.example')

    return _make


def auth_service(principal: AuthenticatedSessionDTO | None, *, error: Exception | None = None) -> Any:
    """Fake-сервис сессий: вернуть principal либо поднять ошибку инфраструктуры."""

    async def _resolve(_token: str) -> AuthenticatedSessionDTO | None:
        if error is not None:
            raise error
        return principal

    return _resolve
