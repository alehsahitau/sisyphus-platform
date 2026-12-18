"""Модульные тесты `rate_limit_rps` (`InMemoryRateLimiter`) и стартовой диагностики `check_default_provider_on_startup`."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.rate_limiters import InMemoryRateLimiter
from pydantic import ValidationError

from src.agent_core.models import (
    LLMConfig,
    LocalProviderProfile,
    MistralProfile,
    ProviderConfigError,
    ProviderHealth,
    ProviderKind,
    check_default_provider_on_startup,
    get_chat_model,
    reset_model_cache,
    reset_rate_limiters,
    resolve_rate_limiter,
)


def test_provider_profile_rate_limit_rps_creates_and_shares_inmemory_rate_limiter() -> None:
    """Профиль с `rate_limit_rps` создаёт общий `InMemoryRateLimiter` на профиль провайдера."""
    reset_model_cache()
    reset_rate_limiters()

    profile_no_limit = LocalProviderProfile(model='qwen3:8b', rate_limit_rps=None)
    assert resolve_rate_limiter(profile_no_limit) is None

    profile_limited_a = LocalProviderProfile(model='qwen3:8b', rate_limit_rps=2.5)
    profile_limited_b = LocalProviderProfile(model='qwen3:8b', rate_limit_rps=2.5)
    limiter_a = resolve_rate_limiter(profile_limited_a)
    limiter_b = resolve_rate_limiter(profile_limited_b)

    assert isinstance(limiter_a, InMemoryRateLimiter)
    assert limiter_a is limiter_b
    assert limiter_a.requests_per_second == 2.5

    cfg = LLMConfig(ollama=profile_limited_a)
    model = get_chat_model('ollama', config=cfg, cache=False)
    assert getattr(model, 'rate_limiter', None) is limiter_a

    with pytest.raises(ValidationError):
        MistralProfile(rate_limit_rps=0.0)


async def test_check_default_provider_on_startup_logs_warnings_and_returns_health() -> None:
    """`check_default_provider_on_startup` возвращает `ProviderHealth` для случаев: недоступен, нет модели, готов."""
    cfg = LLMConfig(default_provider='ollama')

    unavailable_health = ProviderHealth(
        provider='ollama',
        kind=ProviderKind.OLLAMA,
        model='qwen3:8b',
        available=False,
        detail='ConnectError: All connection attempts failed',
    )
    with patch(
        'src.agent_core.models.factory.check_provider',
        new=AsyncMock(return_value=unavailable_health),
    ):
        res_down = await check_default_provider_on_startup(config=cfg)
        assert res_down.available is False

    missing_tag_health = ProviderHealth(
        provider='ollama',
        kind=ProviderKind.OLLAMA,
        model='qwen3:8b',
        available=True,
        model_available=False,
        latency_ms=4.2,
    )
    with patch(
        'src.agent_core.models.factory.check_provider',
        new=AsyncMock(return_value=missing_tag_health),
    ):
        res_missing = await check_default_provider_on_startup(config=cfg)
        assert res_missing.available is True
        assert res_missing.model_available is False

    ready_health = ProviderHealth(
        provider='ollama',
        kind=ProviderKind.OLLAMA,
        model='qwen3:8b',
        available=True,
        model_available=True,
        latency_ms=3.1,
    )
    with patch(
        'src.agent_core.models.factory.check_provider',
        new=AsyncMock(return_value=ready_health),
    ):
        res_ok = await check_default_provider_on_startup(config=cfg)
        assert res_ok.available is True
        assert res_ok.model_available is True


def test_local_provider_model_default_is_empty() -> None:
    """Локальный профиль не скрывает модель Ollama в дефолте класса."""
    assert LocalProviderProfile().model == ''


def test_get_chat_model_rejects_empty_model_with_provider_config_error() -> None:
    """Пустая модель даёт честную ошибку сборки модели, а не запрос в Ollama с пустым тегом."""
    config = LLMConfig(default_provider='ollama', ollama=LocalProviderProfile(model=''))

    with pytest.raises(ProviderConfigError, match='модел'):
        get_chat_model('ollama', config=config, cache=False)


def test_local_provider_reasoning_env_strings_are_normalized() -> None:
    """Env-строки reasoning приводятся к bool; уровни остаются строками."""
    assert LocalProviderProfile(model='qwen3:8b', reasoning='false').reasoning is False
    assert LocalProviderProfile(model='qwen3:8b', reasoning='true').reasoning is True
    assert LocalProviderProfile(model='qwen3:8b', reasoning='high').reasoning == 'high'


def test_model_cache_fingerprint_distinguishes_api_keys() -> None:
    """Кэш моделей не склеивает профили, различающиеся только секретом."""
    from pydantic import SecretStr  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    from src.agent_core.models.factory import _fingerprint  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from src.agent_core.models.settings import ApiProviderProfile  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    first = ApiProviderProfile(model='m', api_key=SecretStr('sk-first'))
    second = ApiProviderProfile(model='m', api_key=SecretStr('sk-second'))

    assert _fingerprint(first) != _fingerprint(second)
    assert 'sk-first' not in _fingerprint(first)
    assert 'sk-second' not in _fingerprint(second)
