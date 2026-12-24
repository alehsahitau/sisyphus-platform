"""Тесты конфигурации decision models (`DECISION_MODELS_`): флаги и инварианты."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Literal

import pytest
from pydantic import SecretStr, ValidationError

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.decision_models import (
    DEFAULT_TYPESAFE_MODEL,
    DecisionModelsConfig,
    DecisionRouteSection,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env, dotenv и кэш экземпляров конфига."""
    for name in list(os.environ):
        if name.startswith('DECISION_MODELS_'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def test_disabled_by_default() -> None:
    """Слой выключен и не тянет провайдеров, пока стенд его не включит."""
    config = DecisionModelsConfig.load()

    assert config.enabled is False
    assert config.backend == 'typesafe'
    assert config.model == ''
    assert config.base_url == ''
    assert config.timeout_ms == 3000
    assert config.max_calls_per_run == 20
    assert config.router_enabled is False
    assert config.auto_mode_enabled is False
    assert config.routes == {}


def test_secret_not_exposed_in_repr_and_safe_dump() -> None:
    """Ключ не попадает в repr, str и safe_dump конфига."""
    secret = 'sk-decision-secret-42'  # noqa: S105 - тестовый секрет
    config = DecisionModelsConfig(
        enabled=True,
        backend='openai',
        model='gpt-decision',
        api_key=SecretStr(secret),
    )

    assert secret not in repr(config)
    assert secret not in str(config)
    assert secret not in str(config.safe_dump())
    assert config.api_key_value == secret


@pytest.mark.parametrize('overrides', [{'router_enabled': True}, {'auto_mode_enabled': True}])
def test_subflags_require_master_switch(overrides: dict[str, Any]) -> None:
    """Подфлаг без мастер-флага — противоречивая конфигурация."""
    with pytest.raises(ValueError, match='требует enabled=true'):
        DecisionModelsConfig.model_validate(overrides)


def test_router_requires_routes_and_route_target() -> None:
    """Включённый роутер требует маршруты с provider или model."""
    with pytest.raises(ValueError, match='непустые routes'):
        DecisionModelsConfig(
            enabled=True,
            base_url='http://127.0.0.1:8080',
            router_enabled=True,
        )

    with pytest.raises(ValueError, match='требует provider или model'):
        DecisionModelsConfig(
            enabled=True,
            base_url='http://127.0.0.1:8080',
            router_enabled=True,
            routes={'fast': DecisionRouteSection()},
        )

    config = DecisionModelsConfig(
        enabled=True,
        base_url='http://127.0.0.1:8080',
        router_enabled=True,
        routes={'fast': DecisionRouteSection(provider='ollama', model='qwen3', criteria='простые задачи')},
    )
    assert config.routes['fast'].provider == 'ollama'


@pytest.mark.parametrize(
    ('base_url', 'match'),
    [
        ('http://decision.example.com', 'только для loopback'),
        ('ftp://decision.example.com', 'http(s)'),
        ('not-a-url', 'http(s)'),
    ],
)
def test_base_url_rejects_unsafe_scheme(base_url: str, match: str) -> None:
    """Внешний HTTP и мусорный адрес отвергаются."""
    with pytest.raises(ValueError, match=match):
        DecisionModelsConfig(backend='typesafe', base_url=base_url)


@pytest.mark.parametrize(
    'base_url',
    ['http://127.0.0.1:8080', 'http://localhost:8080', 'http://[::1]:8080', 'https://decision.example.com'],
)
def test_loopback_http_and_https_are_allowed(base_url: str) -> None:
    """Loopback HTTP разрешён, внешний endpoint требует HTTPS."""
    config = DecisionModelsConfig(
        enabled=True,
        backend='typesafe',
        base_url=base_url,
        api_key=SecretStr('only-when-external'),
    )

    assert config.base_url == base_url


def test_typesafe_default_model_and_key_rules() -> None:
    """TypeSafe подставляет `jev-latest`, а ключ обязателен вне loopback."""
    local = DecisionModelsConfig(enabled=True, backend='typesafe', base_url='http://127.0.0.1:8080')
    assert local.effective_model == DEFAULT_TYPESAFE_MODEL
    assert local.has_loopback_base_url is True

    with pytest.raises(ValueError, match='api_key вне loopback'):
        DecisionModelsConfig(enabled=True, backend='typesafe')

    with pytest.raises(ValueError, match='api_key вне loopback'):
        DecisionModelsConfig(enabled=True, backend='typesafe', base_url='https://decision.example.com')

    with pytest.raises(ValueError, match='api_key вне loopback'):
        DecisionModelsConfig(backend='typesafe', base_url='https://decision.example.com')

    external = DecisionModelsConfig(
        enabled=True,
        backend='typesafe',
        base_url='https://decision.example.com',
        model='jev-fixed',
        api_key=SecretStr('typesafe-key'),
    )
    assert external.effective_model == 'jev-fixed'


@pytest.mark.parametrize('backend', ['openai', 'google'])
def test_openai_and_google_require_model_and_key(backend: Literal['openai', 'google']) -> None:
    """OpenAI/Google требуют модель и ключ при включённом слое."""
    with pytest.raises(ValueError, match='требует model'):
        DecisionModelsConfig(enabled=True, backend=backend, api_key=SecretStr('key'))

    with pytest.raises(ValueError, match='требует model'):
        DecisionModelsConfig(backend=backend)

    with pytest.raises(ValueError, match='требует api_key'):
        DecisionModelsConfig(enabled=True, backend=backend, model='decision-model')

    config = DecisionModelsConfig(enabled=True, backend=backend, model='decision-model', api_key=SecretStr('key'))
    assert config.effective_model == 'decision-model'


def test_limits_are_bounded() -> None:
    """Таймаут и бюджет вызовов ограничены сверху и снизу."""
    with pytest.raises(ValidationError):
        DecisionModelsConfig(timeout_ms=0)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(timeout_ms=60_001)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(max_calls_per_run=0)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(max_calls_per_run=1001)


def test_env_nested_routes_and_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаги и вложенные маршруты читаются из env."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    monkeypatch.setenv('DECISION_MODELS_ROUTER_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__PROVIDER', 'ollama')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__MODEL', 'qwen3')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__CRITERIA', 'простые задачи')
    clear_config_cache()

    config = DecisionModelsConfig.load()

    assert config.enabled is True
    assert config.router_enabled is True
    assert config.routes['fast'].provider == 'ollama'
    assert config.routes['fast'].model == 'qwen3'
    assert config.routes['fast'].criteria == 'простые задачи'
