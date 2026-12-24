"""Фабрика backend-классификаторов decision models.

Пакеты `langchain_typesafe`, `langchain_openai` и `langchain_google_genai`
импортируются лениво внутри выбранной ветки: модуль не тянет сетевые SDK при
импорте конфигурации и не создаёт клиентов, пока слой не включён. Сетевые
вызовы не выполняются и при создании классификатора — только проверка
конфигурации; доступность провайдера выясняется на первом рантайм-вызове.

Ошибки импорта и конфигурации переводятся в `DecisionModelConfigError`
(`ProviderConfigError`) с безопасным текстом; ключ не попадает ни в текст
ошибки, ни в лог.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import SecretStr

from src.agent_core.models.errors import ProviderConfigError
from src.infrastructure.config.decision_models import DEFAULT_TYPESAFE_MODEL
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.decisions import BaseDecisionModel

    from src.infrastructure.config.decision_models import DecisionModelsConfig

__all__ = [
    'DEFAULT_TYPESAFE_MODEL',
    'DecisionModelConfigError',
    'build_decision_classifier',
]

_log = get_logger(__name__)


class DecisionModelConfigError(ProviderConfigError):
    """Некорректная или недоступная конфигурация decision models.

    `reason` содержит безопасный текст без ключей и payload и пригоден для
    записи в лог composition root.
    """

    def __init__(self, reason: str) -> None:
        """Запомнить безопасную причину."""
        super().__init__(reason)
        self.reason = reason


def build_decision_classifier(config: DecisionModelsConfig) -> BaseDecisionModel | None:
    """Создать классификатор выбранного backend либо `None` при выключенном слое.

    Args:
        config: Конфигурация decision models.

    Returns:
        Готовый `BaseDecisionModel` выбранного backend или `None`, если
        `enabled=False`.

    Raises:
        DecisionModelConfigError: Инварианты конфига нарушены, пакет backend не
            установлен или SDK отверг параметры.
    """
    try:
        config.check_invariants()
    except ValueError as exc:
        _log.warning(
            'decision models: конфигурация классификатора отклонена',
            extra={
                'code': 'decision_model_config_error',
                'backend': config.backend,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(str(exc)) from exc
    if not config.enabled:
        return None

    backend = config.backend
    try:
        if backend == 'typesafe':
            return _build_typesafe(config)
        if backend == 'openai':
            return _build_openai(config)
        if backend == 'google':
            return _build_google(config)
    except DecisionModelConfigError:
        raise
    except (ImportError, ModuleNotFoundError) as exc:
        _log.warning(
            'decision models: пакет backend недоступен',
            extra={
                'code': 'decision_model_backend_unavailable',
                'backend': backend,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(
            f'decision models: backend={backend} недоступен: не установлен пакет интеграции'
        ) from exc
    except ValueError as exc:
        _log.warning(
            'decision models: backend отверг конфигурацию',
            extra={
                'code': 'decision_model_config_error',
                'backend': backend,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(
            f'decision models: backend={backend} отверг конфигурацию ({type(exc).__name__})'
        ) from exc
    except Exception as exc:
        _log.warning(
            'decision models: не удалось создать классификатор',
            extra={
                'code': 'decision_model_init_failed',
                'backend': backend,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(f'decision models: не удалось создать классификатор backend={backend}') from exc
    raise DecisionModelConfigError(f'decision models: неизвестный backend {backend!r}')


def _build_typesafe(config: DecisionModelsConfig) -> BaseDecisionModel:
    """Создать `TypeSafeClassifier`, включая локальный Jev/llama.cpp endpoint."""
    from langchain_typesafe import TypeSafeClassifier  # noqa: PLC0415 - ленивый импорт backend-пакета

    api_key = config.api_key_value
    if not api_key:
        if not config.has_loopback_base_url:
            raise DecisionModelConfigError('decision models: backend=typesafe требует api_key вне loopback-endpoint')
        api_key = 'local'
    kwargs: dict[str, Any] = {
        'model': config.effective_model,
        'api_key': SecretStr(api_key),
        'timeout': config.timeout_ms / 1000.0,
    }
    base_url = config.base_url.strip()
    if base_url:
        kwargs['base_url'] = base_url
    return TypeSafeClassifier(**kwargs)


def _build_openai(config: DecisionModelsConfig) -> BaseDecisionModel:
    """Создать `OpenAIClassifier` без лишних SDK-ретраев."""
    from langchain_openai.decisions import OpenAIClassifier  # noqa: PLC0415 - ленивый импорт backend-пакета

    kwargs: dict[str, Any] = {
        'model': config.effective_model,
        'api_key': config.api_key,
        'timeout': config.timeout_ms / 1000.0,
        'max_retries': 0,
    }
    base_url = config.base_url.strip()
    if base_url:
        kwargs['base_url'] = base_url
    return OpenAIClassifier(**kwargs)


def _build_google(config: DecisionModelsConfig) -> BaseDecisionModel:
    """Создать `GoogleGenAIClassifier` без лишних SDK-ретраев."""
    from langchain_google_genai.classifier import (  # noqa: PLC0415 - ленивый импорт backend-пакета
        GoogleGenAIClassifier,
    )

    kwargs: dict[str, Any] = {
        'model': config.effective_model,
        'api_key': config.api_key,
        'timeout': config.timeout_ms / 1000.0,
        'max_retries': 1,
    }
    base_url = config.base_url.strip()
    if base_url:
        kwargs['base_url'] = base_url
    return GoogleGenAIClassifier(**kwargs)
