"""Тесты фабрики классификаторов decision models без сети.

Провайдерские классы подменяются monkeypatch'ем на уровне установленных
модулей: тест проверяет выбор backend и переданные параметры, не создавая
HTTP-клиентов и не делая вызовов.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any

import langchain_google_genai.classifier as google_classifier_module
import langchain_openai.decisions as decisions_module
import langchain_typesafe
import pytest
from pydantic import SecretStr

from src.agent_core.models.errors import ProviderConfigError
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.classifier import (
    DEFAULT_TYPESAFE_MODEL,
    DecisionModelConfigError,
    build_decision_classifier,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_LOGGER = 'sisyphus.infrastructure.decision_models.classifier'


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env и кэш конфигов от стенда."""
    for name in list(os.environ):
        if name.startswith('DECISION_MODELS_'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


class _Recorder:
    """Фейковый класс классификатора, записывающий аргументы конструктора."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] | None = None

    def __call__(self, **kwargs: Any) -> object:
        self.kwargs = kwargs
        return object()


def _typesafe_config(
    *, model: str = '', base_url: str = 'http://127.0.0.1:8080', api_key: str = ''
) -> DecisionModelsConfig:
    return DecisionModelsConfig(
        enabled=True,
        backend='typesafe',
        model=model,
        base_url=base_url,
        api_key=SecretStr(api_key),
        timeout_ms=1500,
    )


def test_disabled_config_returns_none_without_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный слой не импортирует backend и возвращает `None`."""
    monkeypatch.setitem(sys.modules, 'langchain_typesafe', None)

    assert build_decision_classifier(DecisionModelsConfig()) is None


def test_typesafe_local_llama_cpp_uses_placeholder_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Локальный Jev по loopback допускается с пустым ключом и дефолтной моделью."""
    recorder = _Recorder()
    monkeypatch.setattr(langchain_typesafe, 'TypeSafeClassifier', recorder)

    classifier = build_decision_classifier(_typesafe_config())

    assert classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['model'] == DEFAULT_TYPESAFE_MODEL
    assert recorder.kwargs['base_url'] == 'http://127.0.0.1:8080'
    assert recorder.kwargs['timeout'] == pytest.approx(1.5)
    api_key = recorder.kwargs['api_key']
    assert isinstance(api_key, SecretStr)
    assert api_key.get_secret_value() == 'local'


def test_typesafe_uses_explicit_key_and_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный ключ и модель передаются в TypeSafe без подмены."""
    recorder = _Recorder()
    monkeypatch.setattr(langchain_typesafe, 'TypeSafeClassifier', recorder)

    build_decision_classifier(
        _typesafe_config(model='jev-fixed', base_url='https://decision.example.com', api_key='typesafe-key')
    )

    assert recorder.kwargs is not None
    assert recorder.kwargs['model'] == 'jev-fixed'
    assert recorder.kwargs['base_url'] == 'https://decision.example.com'
    assert recorder.kwargs['api_key'].get_secret_value() == 'typesafe-key'


def test_typesafe_omits_default_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой `base_url` не передаётся: действует SDK default."""
    recorder = _Recorder()
    monkeypatch.setattr(langchain_typesafe, 'TypeSafeClassifier', recorder)

    build_decision_classifier(
        DecisionModelsConfig(
            enabled=True,
            backend='typesafe',
            api_key=SecretStr('typesafe-key'),
        )
    )

    assert recorder.kwargs is not None
    assert 'base_url' not in recorder.kwargs


def test_openai_passes_model_key_base_url_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """OpenAI получает модель, ключ, endpoint и отключённые ретраи."""
    recorder = _Recorder()
    monkeypatch.setattr(decisions_module, 'OpenAIClassifier', recorder)
    config = DecisionModelsConfig(
        enabled=True,
        backend='openai',
        model='gpt-decision',
        base_url='https://gateway.example/v1',
        api_key=SecretStr('sk-openai-secret'),
        timeout_ms=2500,
    )

    classifier = build_decision_classifier(config)

    assert classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['model'] == 'gpt-decision'
    assert recorder.kwargs['base_url'] == 'https://gateway.example/v1'
    assert recorder.kwargs['timeout'] == pytest.approx(2.5)
    assert recorder.kwargs['max_retries'] == 0
    assert recorder.kwargs['api_key'].get_secret_value() == 'sk-openai-secret'


def test_google_passes_model_key_base_url_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Google получает модель, ключ, endpoint и один attempt без ретраев."""
    recorder = _Recorder()
    monkeypatch.setattr(google_classifier_module, 'GoogleGenAIClassifier', recorder)
    config = DecisionModelsConfig(
        enabled=True,
        backend='google',
        model='gemini-decision-1',
        api_key=SecretStr('google-secret'),
        timeout_ms=4000,
    )

    classifier = build_decision_classifier(config)

    assert classifier is not None
    assert recorder.kwargs is not None
    assert recorder.kwargs['model'] == 'gemini-decision-1'
    assert recorder.kwargs['timeout'] == pytest.approx(4.0)
    assert recorder.kwargs['max_retries'] == 1
    assert 'base_url' not in recorder.kwargs
    assert recorder.kwargs['api_key'].get_secret_value() == 'google-secret'


def test_missing_provider_package_is_typed_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отсутствие пакета backend — `ProviderConfigError` и WARNING без ключа."""
    monkeypatch.setitem(sys.modules, 'langchain_typesafe', None)
    caplog.set_level(logging.WARNING, logger=_LOGGER)

    with pytest.raises(DecisionModelConfigError, match='не установлен пакет'):
        build_decision_classifier(_typesafe_config(api_key='sk-must-not-leak'))

    assert issubclass(DecisionModelConfigError, ProviderConfigError)
    assert any(record.__dict__.get('code') == 'decision_model_backend_unavailable' for record in caplog.records)
    assert 'sk-must-not-leak' not in caplog.text


def test_provider_constructor_error_is_safe(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка SDK не раскрывает ключ и значение payload в тексте и логе."""
    secret = 'sk-openai-secret-42'  # noqa: S105 - тестовый секрет

    def _boom(**kwargs: Any) -> object:
        raise ValueError(f'bad key {secret} payload=SENTINEL-PAYLOAD')

    monkeypatch.setattr(decisions_module, 'OpenAIClassifier', _boom)
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    config = DecisionModelsConfig(
        enabled=True,
        backend='openai',
        model='gpt-decision',
        api_key=SecretStr(secret),
    )

    with pytest.raises(DecisionModelConfigError) as exc_info:
        build_decision_classifier(config)

    assert secret not in str(exc_info.value)
    assert 'SENTINEL-PAYLOAD' not in str(exc_info.value)
    assert secret not in caplog.text
    assert any(record.__dict__.get('code') == 'decision_model_config_error' for record in caplog.records)


def test_invalid_constructed_config_is_and_logged_without_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`check_invariants` фабрики отвергает обход валидации с безопасным текстом."""
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    config = DecisionModelsConfig.model_construct(
        enabled=True,
        backend='typesafe',
        base_url='',
        api_key=SecretStr(''),
        model='',
        timeout_ms=3000,
        max_calls_per_run=20,
        router_enabled=False,
        auto_mode_enabled=False,
        routes={},
    )

    with pytest.raises(DecisionModelConfigError, match='api_key'):
        build_decision_classifier(config)

    assert any(record.__dict__.get('code') == 'decision_model_config_error' for record in caplog.records)
