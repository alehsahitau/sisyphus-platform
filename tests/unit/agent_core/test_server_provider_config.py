"""Серверный провайдер по умолчанию: регистрация профиля из env-секции."""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from src.agent_core.models.settings import (
    SERVER_PROVIDER_NAME,
    CustomProviderProfile,
    LLMConfig,
    ServerProviderSection,
)


def _section(**overrides: object) -> ServerProviderSection:
    data: dict[str, object] = {
        'enabled': True,
        'label': 'Zen',
        'base_url': 'https://api.example.com/v1/',
        'model': 'gpt-test',
        'api_key': SecretStr('secret'),
    }
    data.update(overrides)
    return ServerProviderSection(**data)  # ty: ignore[invalid-argument-type]  # динамический payload теста


def test_enabled_server_provider_becomes_profile() -> None:
    """Включённый провайдер доступен рантайму как обычный профиль `server`."""
    # Act
    config = LLMConfig(server_provider=_section())

    # Assert
    assert SERVER_PROVIDER_NAME in config.provider_names()
    profile = config.profile(SERVER_PROVIDER_NAME)
    assert isinstance(profile, CustomProviderProfile)
    assert profile.model == 'gpt-test'
    assert profile.base_url == 'https://api.example.com/v1'
    assert profile.api_key is not None
    assert profile.api_key.get_secret_value() == 'secret'


def test_disabled_server_provider_is_not_registered() -> None:
    """Выключенный провайдер не попадает в каталог моделей."""
    # Act
    config = LLMConfig(server_provider=_section(enabled=False))

    # Assert
    assert SERVER_PROVIDER_NAME not in config.provider_names()


def test_enabled_server_provider_requires_url_and_model() -> None:
    """Без адреса или модели профиль не собрать: конфиг падает явно."""
    with pytest.raises(ValidationError, match='base_url'):
        LLMConfig(server_provider=_section(base_url=''))

    with pytest.raises(ValidationError, match='model'):
        LLMConfig(server_provider=_section(model=''))


def test_request_headers_merge_user_agent_and_custom() -> None:
    """Шлюз получает свой заголовок, а `User-Agent` не выдаёт себя за SDK."""
    section = _section(headers={'x-opencode-session': 'sisyphus'})

    headers = section.request_headers

    assert headers['x-opencode-session'] == 'sisyphus'
    assert headers['User-Agent'] == 'sisyphus'


def test_explicit_user_agent_wins() -> None:
    """Явный `User-Agent` из заголовков не перезаписывается настройкой."""
    section = _section(headers={'User-Agent': 'my-agent/2.0'})

    assert section.request_headers['User-Agent'] == 'my-agent/2.0'


def test_profile_gets_request_headers() -> None:
    """Заголовки доходят до профиля модели, а не теряются в конфиге."""
    config = LLMConfig(server_provider=_section(headers={'x-opencode-session': 'sisyphus'}))

    profile = config.profile(SERVER_PROVIDER_NAME)

    assert isinstance(profile, CustomProviderProfile)
    assert profile.default_headers['x-opencode-session'] == 'sisyphus'
