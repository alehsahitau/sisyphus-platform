"""Фабрика decision-классификаторов по драйверу (`typesafe`/`openai`/`google`).

Пакеты `langchain_typesafe`, `langchain_openai` и `langchain_google_genai`
импортируются лениво внутри выбранной ветки: модуль не тянет сетевые SDK при
импорте конфигурации и не создаёт клиентов, пока слой не включён.

Фабрика получает уже разрешённый endpoint (`driver`, `model`, `base_url`,
credential, `auth_required`) из `ModelResolver`/app-каталога либо из
legacy-полей `DecisionModelsConfig` (синтетическое соединение-алиас). Она не
принимает `BaseChatModel` и не делает собственного fallback на чат-модель.

Ошибки импорта и конфигурации переводятся в `DecisionModelConfigError`
(`ProviderConfigError`) с безопасным текстом; ключ не попадает ни в текст
ошибки, ни в лог.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import SecretStr

from src.agent_core.models.errors import ProviderConfigError
from src.infrastructure.config.decision_models import (
    DECISION_DRIVERS,
    DEFAULT_TYPESAFE_MODEL,
    DecisionModelsConfig,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.decisions import BaseDecisionModel

    from src.application.llm.dto import ResolvedModel
    from src.application.llm.resolver import ModelResolver

__all__ = [
    'DEFAULT_TYPESAFE_MODEL',
    'DecisionModelConfigError',
    'DecisionModelEndpoint',
    'build_decision_classifier',
    'build_endpoint_from_resolved',
    'legacy_endpoint',
]

_log = get_logger(__name__)

#: Placeholder для no-auth OpenAI-совместимого драйвера; не хранится в секретах.
_NO_AUTH_PLACEHOLDER = 'local'

type DecisionDriver = Literal['typesafe', 'openai', 'google']


class DecisionModelConfigError(ProviderConfigError):
    """Некорректная или недоступная конфигурация decision models.

    `reason` содержит безопасный текст без ключей и payload и пригоден для
    записи в лог composition root.
    """

    def __init__(self, reason: str) -> None:
        """Запомнить безопасную причину."""
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True, repr=False)
class DecisionModelEndpoint:
    """Разрешённый endpoint для одного driver классификатора.

    Attributes:
        driver: Драйвер (`typesafe`, `openai`, `google`).
        model: Идентификатор модели; непустой.
        base_url: Endpoint; пусто — дефолт SDK.
        api_key: Ключ (или placeholder для no-auth) только на границе SDK.
        auth_required: Требует ли endpoint непустой ключ.
        timeout_ms: Таймаут вызова в миллисекундах.
    """

    driver: DecisionDriver
    model: str
    base_url: str = ''
    api_key: SecretStr | None = None
    auth_required: bool = True
    timeout_ms: int = 3000

    def __repr__(self) -> str:
        """Не раскрывать ключ в отладочном выводе."""
        return (
            f'DecisionModelEndpoint(driver={self.driver!r}, model={self.model!r}, '
            f'base_url={self.base_url!r}, auth_required={self.auth_required})'
        )


def build_decision_classifier(
    config: DecisionModelsConfig,
    *,
    endpoint: DecisionModelEndpoint | None = None,
    resolver: ModelResolver | None = None,
) -> BaseDecisionModel | None:
    """Создать классификатор выбранного драйвера либо `None` при выключенном слое.

    Args:
        config: Конфигурация decision models.
        endpoint: Готовый разрешённый endpoint; при `None` строится из
            `config.provider` через `resolver` либо legacy-полей.
        resolver: Единый `ModelResolver` для адресации app-соединения.

    Returns:
        Готовый `BaseDecisionModel` выбранного драйвера или `None`, если
        `enabled=False`.

    Raises:
        DecisionModelConfigError: Инварианты конфига нарушены, соединение/модель
            не разрешены, пакет драйвера не установлен или SDK отверг параметры.
    """
    try:
        config.check_invariants()
    except ValueError as exc:
        _log.warning(
            'decision models: конфигурация классификатора отклонена',
            extra={
                'code': 'decision_model_config_error',
                'backend': getattr(config, 'backend', ''),
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(str(exc)) from exc
    if not config.enabled:
        return None

    resolved_endpoint = endpoint or _resolve_endpoint(config, resolver=resolver)
    driver = resolved_endpoint.driver
    if driver not in DECISION_DRIVERS:
        raise DecisionModelConfigError(f'decision models: неизвестный driver {driver!r}')
    if not resolved_endpoint.model.strip():
        raise DecisionModelConfigError(f'decision models: driver={driver} требует model')
    return _build_for_driver(resolved_endpoint)


def _build_for_driver(endpoint: DecisionModelEndpoint) -> BaseDecisionModel:
    """Собрать классификатор выбранного driver с безопасным переводом ошибок."""
    driver = endpoint.driver
    try:
        if driver == 'typesafe':
            return _build_typesafe(endpoint)
        if driver == 'openai':
            return _build_openai(endpoint)
        if driver == 'google':
            return _build_google(endpoint)
    except DecisionModelConfigError:
        raise
    except (ImportError, ModuleNotFoundError) as exc:
        _log.warning(
            'decision models: пакет backend недоступен',
            extra={
                'code': 'decision_model_backend_unavailable',
                'backend': driver,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(
            f'decision models: backend={driver} недоступен: не установлен пакет интеграции'
        ) from exc
    except ValueError as exc:
        _log.warning(
            'decision models: backend отверг конфигурацию',
            extra={
                'code': 'decision_model_config_error',
                'backend': driver,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(
            f'decision models: backend={driver} отверг конфигурацию ({type(exc).__name__})'
        ) from exc
    except Exception as exc:
        _log.warning(
            'decision models: не удалось создать классификатор',
            extra={
                'code': 'decision_model_init_failed',
                'backend': driver,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(f'decision models: не удалось создать классификатор backend={driver}') from exc
    raise DecisionModelConfigError(f'decision models: неизвестный backend {driver!r}')


def _resolve_endpoint(
    config: DecisionModelsConfig,
    *,
    resolver: ModelResolver | None,
) -> DecisionModelEndpoint:
    """Получить endpoint из app-каталога или legacy-полей конфигурации."""
    if not config.has_provider_addressing:
        return legacy_endpoint(config)
    if resolver is None:
        raise DecisionModelConfigError('decision models: provider требует resolver каталога app-соединений')
    try:
        resolved = resolver.resolve_internal(provider=config.provider, model=config.effective_model)
        credential = resolver.resolve_credential_sync(resolved)
    except ProviderConfigError:
        raise
    except Exception as exc:
        code = str(getattr(getattr(exc, 'code', None), 'value', '') or getattr(exc, 'code', '') or 'resolution_failed')
        _log.warning(
            'decision models: соединение или модель не разрешены',
            extra={
                'code': 'decision_model_config_error',
                'backend': config.effective_driver,
                'reason': code,
                'error_type': type(exc).__name__,
            },
        )
        raise DecisionModelConfigError(f'decision models: соединение не разрешено ({code})') from exc
    return build_endpoint_from_resolved(config, resolved, credential=credential)


def build_endpoint_from_resolved(
    config: DecisionModelsConfig,
    resolved: ResolvedModel,
    *,
    credential: Any | None = None,
) -> DecisionModelEndpoint:
    """Собрать endpoint классификатора из разрешённого app-соединения."""
    driver = config.effective_driver
    if driver not in DECISION_DRIVERS:
        raise DecisionModelConfigError(f'decision models: неизвестный driver {driver!r}')
    protocol = resolved.protocol
    if driver in {'typesafe', 'openai'}:
        if protocol.value != 'openai_chat':
            raise DecisionModelConfigError(
                f'decision models: driver={driver} требует openai_chat-соединение, получен {protocol.value}'
            )
    elif driver == 'google':
        raise DecisionModelConfigError('decision models: driver=google не поддерживает app-соединение')
    model = resolved.model.strip()
    if not model:
        raise DecisionModelConfigError(f'decision models: driver={driver} требует model')
    key = credential.reveal() if credential is not None else ''
    base_url = resolved.base_url.strip()
    auth_required = _auth_required(
        requires_api_key=resolved.requires_api_key,
        no_auth=resolved.no_auth,
        base_url=base_url,
        driver=driver,
    )
    if auth_required and not key:
        raise DecisionModelConfigError(f'decision models: driver={driver} требует api_key для внешнего endpoint')
    api_key = SecretStr(key) if key else None
    return DecisionModelEndpoint(
        driver=cast('DecisionDriver', driver),
        model=model,
        base_url=base_url,
        api_key=api_key,
        auth_required=auth_required,
        timeout_ms=config.timeout_ms,
    )


def legacy_endpoint(config: DecisionModelsConfig) -> DecisionModelEndpoint:
    """Сопоставить старые `backend/base_url/api_key/model` синтетическому соединению."""
    driver = config.effective_driver
    if driver not in DECISION_DRIVERS:
        raise DecisionModelConfigError(f'decision models: неизвестный driver {driver!r}')
    model = config.effective_model.strip()
    if not model:
        raise DecisionModelConfigError(f'decision models: driver={driver} требует model')
    base_url = config.base_url.strip()
    key = config.api_key_value
    no_auth = bool(getattr(config, 'no_auth', False))
    loopback_no_auth = driver in {'typesafe', 'openai'} and config.has_loopback_base_url
    auth_required = not key and not no_auth and not loopback_no_auth
    if driver == 'google':
        auth_required = not bool(key)
    if auth_required and not key and driver == 'google':
        raise DecisionModelConfigError('decision models: backend=google требует api_key')
    api_key = SecretStr(key) if key else None
    return DecisionModelEndpoint(
        driver=cast('DecisionDriver', driver),
        model=model,
        base_url=base_url,
        api_key=api_key,
        auth_required=auth_required,
        timeout_ms=config.timeout_ms,
    )


def _auth_required(*, requires_api_key: bool, no_auth: bool, base_url: str, driver: str) -> bool:
    """Определить, требует ли драйвер ключ для этого endpoint."""
    if driver == 'google':
        return True
    if not requires_api_key or no_auth:
        return False
    return not (driver in {'typesafe', 'openai'} and _is_loopback_url(base_url))


def _is_loopback_url(url: str) -> bool:
    """Проверить loopback-хост endpoint без сетевого резолва."""
    from src.infrastructure.config.decision_models import _is_loopback_host  # noqa: PLC0415 - общий предикат

    if not url.strip():
        return False
    from urllib.parse import urlparse  # noqa: PLC0415 - локальный импорт для предиката

    parsed = urlparse(url.strip())
    return parsed.scheme in {'http', 'https'} and _is_loopback_host((parsed.hostname or '').lower())


def _resolved_api_key(endpoint: DecisionModelEndpoint, *, driver: str) -> SecretStr:
    """Вернуть ключ либо placeholder для явного no-auth OpenAI-совместимого endpoint."""
    if endpoint.api_key is not None:
        raw = endpoint.api_key.get_secret_value().strip()
        if raw:
            return endpoint.api_key
    if not endpoint.auth_required:
        return SecretStr(_NO_AUTH_PLACEHOLDER)
    raise DecisionModelConfigError(f'decision models: driver={driver} требует api_key')


def _build_typesafe(endpoint: DecisionModelEndpoint) -> BaseDecisionModel:
    """Создать `TypeSafeClassifier`, включая локальный Jev/llama.cpp endpoint."""
    from langchain_typesafe import TypeSafeClassifier  # noqa: PLC0415 - ленивый импорт backend-пакета

    kwargs: dict[str, Any] = {
        'model': endpoint.model,
        'api_key': _resolved_api_key(endpoint, driver='typesafe'),
        'timeout': endpoint.timeout_ms / 1000.0,
    }
    if endpoint.base_url:
        kwargs['base_url'] = endpoint.base_url
    return TypeSafeClassifier(**kwargs)


def _build_openai(endpoint: DecisionModelEndpoint) -> BaseDecisionModel:
    """Создать `OpenAIClassifier` без лишних SDK-ретраев."""
    from langchain_openai.decisions import OpenAIClassifier  # noqa: PLC0415 - ленивый импорт backend-пакета

    kwargs: dict[str, Any] = {
        'model': endpoint.model,
        'api_key': _resolved_api_key(endpoint, driver='openai'),
        'timeout': endpoint.timeout_ms / 1000.0,
        'max_retries': 0,
    }
    if endpoint.base_url:
        kwargs['base_url'] = endpoint.base_url
    return OpenAIClassifier(**kwargs)


def _build_google(endpoint: DecisionModelEndpoint) -> BaseDecisionModel:
    """Создать `GoogleGenAIClassifier` без лишних SDK-ретраев."""
    from langchain_google_genai.classifier import (  # noqa: PLC0415 - ленивый импорт backend-пакета
        GoogleGenAIClassifier,
    )

    if endpoint.api_key is None or not endpoint.api_key.get_secret_value().strip():
        raise DecisionModelConfigError('decision models: backend=google требует api_key')
    kwargs: dict[str, Any] = {
        'model': endpoint.model,
        'api_key': endpoint.api_key,
        'timeout': endpoint.timeout_ms / 1000.0,
        'max_retries': 1,
    }
    if endpoint.base_url:
        kwargs['base_url'] = endpoint.base_url
    return GoogleGenAIClassifier(**kwargs)
