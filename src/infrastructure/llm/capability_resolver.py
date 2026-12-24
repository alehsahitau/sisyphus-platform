"""Единый адаптер разрешения возможностей модели для application-слоя.

Оборачивает `ReasoningCapabilityService` (manual > live API > model.profile >
unknown) и переводит результат в плоский `ModelCapability`. В каталоге моделей
используется только `resolve_offline`: сетевых запросов на открытие селектора
нет, а live-метаданные `/models` передаются из кэша каталога.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.agent_core.models.capabilities import ReasoningCapability, ReasoningCapabilityService
from src.agent_core.models.settings import LLMConfig
from src.application.llm.dto import ModelCapability
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx
    from langchain_core.language_models import BaseChatModel

__all__ = ['ModelCapabilityResolver', 'to_model_capability']

_log = get_logger(__name__)


class ModelCapabilityResolver:
    """Адаптер `ModelCapabilityResolverPort` поверх `ReasoningCapabilityService`."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        service: ReasoningCapabilityService | None = None,
        model_factory: Callable[[str, str], BaseChatModel | None] | None = None,
        timeout_sec: float = 5.0,
        ttl_sec: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Собрать адаптер.

        Args:
            config: Конфигурация LLM; при `None` берётся из сервиса или `LLMConfig.load()`.
            service: Готовый `ReasoningCapabilityService` (тесты/переиспользование).
            model_factory: Безопасная сборка модели для чтения `model.profile`;
                по умолчанию `get_chat_model` для профилей конфигурации.
            timeout_sec: Таймаут live-запроса capability.
            ttl_sec: TTL кэша live-capability.
            transport: httpx-транспорт для тестов.
        """
        resolved_config = config or (service.config if service is not None else LLMConfig.load())
        self._config = resolved_config
        self._service = service or ReasoningCapabilityService(
            resolved_config,
            timeout_sec=timeout_sec,
            ttl_sec=ttl_sec,
            transport=transport,
        )
        self._model_factory = model_factory
        self._instances: dict[tuple[str, str], BaseChatModel | None] = {}

    def resolve_offline(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
    ) -> ModelCapability:
        """Разрешить capability без сети: manual > live (кэш) > profile > unknown."""
        norm_provider = provider.strip().lower()
        norm_model = model.strip()
        instance = self._model_instance(norm_provider, norm_model)
        capability = self._service.resolve_offline(
            norm_provider,
            norm_model,
            model_instance=instance,
            live=_to_reasoning_capability(live),
        )
        return to_model_capability(capability)

    async def resolve(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
        refresh: bool = False,
    ) -> ModelCapability:
        """Разрешить capability через единый сервис (live API с TTL-кэшем)."""
        norm_provider = provider.strip().lower()
        norm_model = model.strip()
        # Неизвестный профиль (например, пользовательский провайдер) не имеет
        # endpoint/ключа в LLMConfig: live-скан невозможен, остаётся unknown.
        if norm_provider not in self._config.provider_names():
            return self.resolve_offline(provider=norm_provider, model=norm_model, live=live)
        # Ручная секция и уже полученные live-данные сильнее сети: сеть не трогаем.
        if live is not None or self._config.capability_override(norm_provider, norm_model) is not None:
            return self.resolve_offline(provider=norm_provider, model=norm_model, live=live)
        instance = self._model_instance(norm_provider, norm_model)
        capability = await self._service.resolve(
            norm_provider,
            norm_model,
            model_instance=instance,
            refresh=refresh,
        )
        return to_model_capability(capability)

    def resolve_cached(self, *, provider: str, model: str) -> ModelCapability | None:
        """Вернуть свежее значение TTL-кэша без сети либо `None`."""
        cached = self._service.resolve_cached(provider, model)
        return to_model_capability(cached) if cached is not None else None

    def _model_instance(self, provider: str, model: str) -> BaseChatModel | None:
        """Вернуть собранную модель (или `None`) с кэшем на процесс."""
        key = (provider, model)
        if key in self._instances:
            return self._instances[key]
        instance = self._build_instance(provider, model)
        self._instances[key] = instance
        return instance

    def _build_instance(self, provider: str, model: str) -> BaseChatModel | None:
        """Безопасно собрать модель для чтения `model.profile`; ошибки не роняют каталог."""
        try:
            if self._model_factory is not None:
                return self._model_factory(provider, model)
            if provider not in self._config.provider_names():
                return None
            from src.agent_core.models.factory import get_chat_model  # noqa: PLC0415 - тяжёлая сборка по требованию

            return get_chat_model(provider, config=self._config, model=model)
        except Exception as exc:  # noqa: BLE001 - отсутствие ключа/пакета не мешает fallback
            _log.warning(
                'capability: model.profile недоступен',
                extra={'provider': provider, 'model': model, 'error_type': type(exc).__name__},
            )
            return None


def to_model_capability(capability: ReasoningCapability | None) -> ModelCapability:
    """Перевести нормализованную capability в плоский DTO для UI/каталога."""
    if capability is None:
        return ModelCapability()
    return ModelCapability(
        context_window=capability.context_window,
        vision=capability.vision,
        tools=capability.tools,
        reasoning_supported=capability.supported if capability.reasoning_known else None,
        reasoning_levels=tuple(capability.levels),
        reasoning_default=capability.default,
        reasoning_toggle=capability.toggle,
        reasoning_budget=capability.budget,
        reasoning_source=capability.source,
    )


def _has_known_capability(capability: ModelCapability) -> bool:
    """Есть ли в DTO хотя бы одно известное поле метаданных."""
    return (
        capability.context_window is not None
        or capability.vision is not None
        or capability.tools is not None
        or capability.reasoning_supported is not None
        or bool(capability.reasoning_levels)
        or capability.reasoning_default is not None
        or capability.reasoning_toggle
        or capability.reasoning_budget is not None
    )


def _to_reasoning_capability(capability: ModelCapability | None) -> ReasoningCapability | None:
    """Перевести live-метаданные из кэша каталога в слой capability."""
    if capability is None or not _has_known_capability(capability):
        return None
    levels = tuple(capability.reasoning_levels)
    reasoning_known = capability.reasoning_supported is not None or bool(levels)
    supported = capability.reasoning_supported if capability.reasoning_supported is not None else bool(levels)
    return ReasoningCapability(
        supported=supported,
        reasoning_known=reasoning_known,
        levels=levels if supported else (),
        default=capability.reasoning_default if supported else None,
        toggle=capability.reasoning_toggle if supported else False,
        budget=capability.reasoning_budget if supported else None,
        source='live_api',
        source_ref='models',
        context_window=capability.context_window,
        vision=capability.vision,
        tools=capability.tools,
    )
