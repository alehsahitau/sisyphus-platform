"""Decision models: адресация app-соединения, loopback/no-auth и отказы без fallback."""

from __future__ import annotations

import logging
from typing import Any

import langchain_openai.decisions as decisions_module
import pytest
from pydantic import SecretStr, ValidationError

from src.application.llm.catalog import ProviderCatalog
from src.application.llm.resolver import ModelResolver
from src.bootstrap.factories.decision_models import build_decision_models
from src.domain.llm_provider import LLMCompatibility
from src.domain.llm_resolution import ProviderConnection, ProviderSource
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.classifier import (
    DecisionModelConfigError,
    build_decision_classifier,
    legacy_endpoint,
)

_SECRET = 'sk-decision-secret-42'  # noqa: S105 - тестовый секрет


class _Recorder:
    """Фейковый класс классификатора, записывающий kwargs."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] | None = None

    def __call__(self, **kwargs: Any) -> object:
        self.kwargs = kwargs
        return object()


class _AppCredentials:
    """Фейковый адаптер ключа app-соединения."""

    def __init__(self, value: str | None = None) -> None:
        self.value = value

    def has_credential(self, connection: ProviderConnection) -> bool:
        del connection
        return self.value is not None

    def resolve(self, connection: ProviderConnection) -> str | None:
        del connection
        return self.value


def _connection(
    *,
    provider_id: str,
    base_url: str,
    protocol: LLMCompatibility = LLMCompatibility.OPENAI_CHAT,
    requires_api_key: bool = False,
    no_auth: bool = False,
    allowed_models: tuple[str, ...] = ('m1',),
    default_model: str = 'm1',
) -> ProviderConnection:
    return ProviderConnection(
        provider_id=provider_id,
        source=ProviderSource.APP,
        label=provider_id,
        base_url=base_url,
        protocol=protocol,
        default_model=default_model,
        models=allowed_models,
        allowed_models=allowed_models,
        requires_api_key=requires_api_key,
        no_auth=no_auth,
        credential_ref='DECISION_KEY',
    )


def _resolver(
    *connections: ProviderConnection,
    credentials: _AppCredentials | None = None,
) -> ModelResolver:
    return ModelResolver(
        catalog=ProviderCatalog(app_connections=connections),
        app_credentials=credentials,
    )


def test_provider_addressing_uses_connection_endpoint_and_resolved_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """provider+model+driver берут endpoint/ключ из каталога, без полей config."""
    recorder = _Recorder()
    monkeypatch.setattr(decisions_module, 'OpenAIClassifier', recorder)
    config = DecisionModelsConfig(
        enabled=True,
        provider='decision-openai',
        driver='openai',
        model='m1',
        timeout_ms=1500,
    )
    resolver = _resolver(
        _connection(
            provider_id='decision-openai',
            base_url='https://decisions.example/v1',
            requires_api_key=True,
        ),
        credentials=_AppCredentials(_SECRET),
    )

    classifier = build_decision_classifier(config, resolver=resolver)

    assert classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['model'] == 'm1'
    assert recorder.kwargs['base_url'] == 'https://decisions.example/v1'
    assert recorder.kwargs['timeout'] == pytest.approx(1.5)
    assert recorder.kwargs['max_retries'] == 0
    assert recorder.kwargs['api_key'].get_secret_value() == _SECRET
    assert _SECRET not in repr(config)
    assert _SECRET not in repr(classifier)


def test_provider_addressing_loopback_llama_cpp_uses_placeholder_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loopback/no-auth OpenAI-совместимое app-соединение не требует ключ."""
    recorder = _Recorder()
    monkeypatch.setattr(decisions_module, 'OpenAIClassifier', recorder)
    config = DecisionModelsConfig(
        enabled=True,
        provider='local-llama',
        driver='openai',
        model='qwen3',
    )
    resolver = _resolver(
        _connection(
            provider_id='local-llama',
            base_url='http://127.0.0.1:8080/v1',
            allowed_models=('qwen3',),
            default_model='qwen3',
        )
    )

    classifier = build_decision_classifier(config, resolver=resolver)

    assert classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['base_url'] == 'http://127.0.0.1:8080/v1'
    assert recorder.kwargs['api_key'].get_secret_value() == 'local'


def test_legacy_loopback_openai_allows_missing_key_with_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy-поля мапятся на синтетический loopback/no-auth endpoint."""
    recorder = _Recorder()
    monkeypatch.setattr(decisions_module, 'OpenAIClassifier', recorder)
    config = DecisionModelsConfig(
        enabled=True,
        backend='openai',
        model='qwen3',
        base_url='http://127.0.0.1:9000',
    )

    endpoint = legacy_endpoint(config)
    classifier = build_decision_classifier(config)

    assert endpoint.driver == 'openai'
    assert endpoint.model == 'qwen3'
    assert endpoint.auth_required is False
    assert classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['api_key'].get_secret_value() == 'local'
    assert recorder.kwargs['base_url'] == 'http://127.0.0.1:9000'


def test_legacy_external_openai_without_key_is_typed_refusal() -> None:
    """Внешний legacy endpoint без ключа отклоняется до сборки клиента."""
    with pytest.raises(ValueError, match='требует api_key'):
        DecisionModelsConfig(
            enabled=True,
            backend='openai',
            model='gpt-decision',
            base_url='https://decisions.example/v1',
        )


def test_provider_addressing_rejects_duplicated_base_url_and_api_key() -> None:
    """provider не дублирует base_url/api_key в legacy-полях."""
    with pytest.raises(ValueError, match='не сочетается'):
        DecisionModelsConfig(
            enabled=True,
            provider='decision-openai',
            driver='openai',
            model='m1',
            base_url='https://decisions.example/v1',
        )

    with pytest.raises(ValueError, match='не сочетается'):
        DecisionModelsConfig(
            enabled=True,
            provider='decision-openai',
            driver='openai',
            model='m1',
            api_key=SecretStr(_SECRET),
        )


def test_provider_protocol_mismatch_is_typed_config_error() -> None:
    """Драйвер openai требует openai_chat-соединение, а не anthropic/ollama."""
    config = DecisionModelsConfig(
        enabled=True,
        provider='anthropic-conn',
        driver='openai',
        model='m1',
    )
    resolver = _resolver(
        _connection(
            provider_id='anthropic-conn',
            base_url='https://anthropic.example/v1',
            protocol=LLMCompatibility.ANTHROPIC,
        )
    )

    with pytest.raises(DecisionModelConfigError, match='openai_chat'):
        build_decision_classifier(config, resolver=resolver)


def test_provider_google_driver_rejects_app_connection() -> None:
    """Google-драйвер не принимает OpenAI-совместимое app-соединение молча."""
    config = DecisionModelsConfig(
        enabled=True,
        provider='decision-openai',
        driver='google',
        model='m1',
    )
    resolver = _resolver(_connection(provider_id='decision-openai', base_url='https://decisions.example/v1'))

    with pytest.raises(DecisionModelConfigError, match='google'):
        build_decision_classifier(config, resolver=resolver)


def test_invalid_driver_is_rejected_by_config() -> None:
    """Неизвестный driver отклоняется валидацией, а не трактуется как legacy."""
    with pytest.raises(ValidationError):
        DecisionModelsConfig.model_validate(
            {'enabled': True, 'provider': 'decision-openai', 'driver': 'magic', 'model': 'm1'}
        )


def test_missing_external_credential_disables_layer_without_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Внешний endpoint без ключа даёт WARNING и `None`, без раскрытия ключа."""
    config = DecisionModelsConfig(
        enabled=True,
        provider='external',
        driver='openai',
        model='m1',
    )
    resolver = _resolver(
        _connection(
            provider_id='external',
            base_url='https://external.example/v1',
            requires_api_key=True,
        ),
        credentials=_AppCredentials(None),
    )

    with caplog.at_level(logging.WARNING, logger='sisyphus.bootstrap.factories.decision_models'):
        bundle = build_decision_models(config, resolver=resolver)

    assert bundle is None
    assert any(
        record.__dict__.get('code') == 'decision_models_disabled_misconfigured'
        and 'missing_credential' in str(record.__dict__.get('reason', ''))
        for record in caplog.records
    )
    assert _SECRET not in caplog.text


def test_build_decision_models_with_resolver_builds_provider_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`build_decision_models` получает классификатор через resolver, а не get_chat_model."""
    recorder = _Recorder()
    monkeypatch.setattr(decisions_module, 'OpenAIClassifier', recorder)
    config = DecisionModelsConfig(
        enabled=True,
        provider='local-llama',
        driver='openai',
        model='qwen3',
    )
    resolver = _resolver(
        _connection(
            provider_id='local-llama',
            base_url='http://127.0.0.1:8080/v1',
            allowed_models=('qwen3',),
            default_model='qwen3',
        )
    )

    bundle = build_decision_models(config, resolver=resolver)

    assert bundle is not None
    assert bundle.classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['api_key'].get_secret_value() == 'local'
