"""DTO пользовательских LLM-провайдеров (без секретов)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.llm_resolution import ModelPurpose, ProviderConnection, ProviderSource
from src.domain.model_brand import infer_model_brand

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'AUTO_MODEL_ID',
    'DEFAULT_LLM_COMPATIBILITY',
    'LLM_COMPATIBILITY_OPTIONS',
    'AddUserLLMProviderCommand',
    'AppProviderView',
    'DeleteUserLLMProviderCommand',
    'ModelCapability',
    'ModelDescriptor',
    'ModelOptionView',
    'ResolvedModel',
    'SetUserLLMProviderEnabledCommand',
    'UserLLMProviderView',
]

#: Порядок протоколов в форме настроек и протокол по умолчанию; единый владелец —
#: доменный `LLMCompatibility`.
LLM_COMPATIBILITY_OPTIONS: tuple[str, ...] = tuple(item.value for item in LLMCompatibility)
DEFAULT_LLM_COMPATIBILITY = LLMCompatibility.OPENAI_CHAT.value

#: Идентификатор синтетической опции auto-режима CognitiveGearshift в селекторе.
AUTO_MODEL_ID = 'auto'


@dataclass(frozen=True, slots=True)
class ModelCapability:
    """Нормализованные метаданные возможностей модели.

    Attributes:
        context_window: Максимальное входное окно (токены) либо `None` (неизвестно).
        vision: Поддержка изображений на входе: `True`/`False`/`None` (неизвестно).
        tools: Поддержка инструментов: `True`/`False`/`None` (неизвестно).
        reasoning_supported: Поддержка reasoning либо `None` (неизвестно).
        reasoning_levels: Известные уровни; пустой кортеж — не перечислены.
        reasoning_default: Уровень по умолчанию, если известен.
        reasoning_toggle: Можно ли отключить reasoning.
        reasoning_budget: Диапазон thinking-токенов `(min, max)`.
        reasoning_source: Источник метаданных (`manual`, `live_api`,
            `langchain_profile`, `unknown`).
    """

    context_window: int | None = None
    vision: bool | None = None
    tools: bool | None = None
    reasoning_supported: bool | None = None
    reasoning_levels: tuple[str, ...] = ()
    reasoning_default: str | None = None
    reasoning_toggle: bool = False
    reasoning_budget: tuple[int, int] | None = None
    reasoning_source: str = ''


@dataclass(frozen=True, slots=True)
class ModelDescriptor:
    """Модель каталога провайдера вместе с метаданными capability.

    Attributes:
        id: Идентификатор модели в терминах провайдера (без префикса профиля).
        capability: Нормализованные возможности; по умолчанию неизвестны.
    """

    id: str
    capability: ModelCapability = field(default_factory=ModelCapability)


@dataclass(frozen=True, slots=True)
class ModelOptionView:
    """Модель для селектора.

    Attributes:
        id: `provider:model` — значение, которое уходит в `modes.model`.
        label: Человекочитаемая подпись.
        preferred: Модель выбрана пользователем как основная у своего провайдера;
            селектор чата выбирает её, когда явного выбора ещё нет.
        brand: Канонический бренд по идентификатору модели; пусто — не распознан.
        context_window: Максимальное входное окно (токены) либо `None`.
        vision: Поддержка изображений: `True`/`False`/`None` (неизвестно).
        tools: Поддержка инструментов: `True`/`False`/`None` (неизвестно).
        reasoning_supported: Поддержка reasoning либо `None` (неизвестно).
        reasoning_levels: Допустимые уровни reasoning; пустой кортеж — неизвестны.
        reasoning_default: Уровень по умолчанию, если известен.
        reasoning_toggle: Можно ли выключить reasoning.
        reasoning_budget: Диапазон thinking-токенов `(min, max)`.
        reasoning_source: Источник метаданных (или пустая строка, если их нет).
    """

    id: str
    label: str
    preferred: bool = False
    brand: str = ''
    context_window: int | None = None
    vision: bool | None = None
    tools: bool | None = None
    reasoning_supported: bool | None = None
    reasoning_levels: tuple[str, ...] = ()
    reasoning_default: str | None = None
    reasoning_toggle: bool = False
    reasoning_budget: tuple[int, int] | None = None
    reasoning_source: str = ''

    @classmethod
    def from_capability(
        cls,
        *,
        provider: str,
        model: str,
        label: str,
        preferred: bool = False,
        capability: ModelCapability | None = None,
    ) -> ModelOptionView:
        """Собрать опцию селектора с брендом и метаданными модели."""
        cap = capability or ModelCapability()
        return cls(
            id=f'{provider}:{model}',
            label=label,
            preferred=preferred,
            brand=infer_model_brand(model),
            context_window=cap.context_window,
            vision=cap.vision,
            tools=cap.tools,
            reasoning_supported=cap.reasoning_supported,
            reasoning_levels=cap.reasoning_levels,
            reasoning_default=cap.reasoning_default,
            reasoning_toggle=cap.reasoning_toggle,
            reasoning_budget=cap.reasoning_budget,
            reasoning_source=cap.reasoning_source,
        )


@dataclass(frozen=True, slots=True)
class AddUserLLMProviderCommand:
    """Добавить провайдера: адрес, протокол и модели; ключ сюда не входит."""

    user_id: str
    label: str
    base_url: str
    compatibility: str
    default_model: str = ''
    models: tuple[str, ...] = ()
    allow_private: bool = False


@dataclass(frozen=True, slots=True)
class ServerProviderView:
    """Серверный провайдер стенда для настроек и селектора.

    Attributes:
        provider_id: Имя профиля модели (`server`); префикс `provider_id:model`.
        label: Подпись в интерфейсе.
        base_url: Адрес каталога `/models`.
        default_model: Модель, пока каталог не загружен.
        models: Модели из кэша каталога.
    """

    provider_id: str
    label: str
    base_url: str
    default_model: str
    models: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AppProviderView:
    """App-провайдер установки, доступный пользователю для чата (без URL и ключей).

    Attributes:
        provider_id: Идентификатор соединения установки.
        label: Отображаемое имя.
        default_model: Модель по умолчанию у соединения.
        models: Разрешённые модели с учётом allowlist соединения.
    """

    provider_id: str
    label: str
    default_model: str
    models: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolvedModel:
    """Разрешённая цель модели: соединение, модель и владелец без секретов.

    Attributes:
        provider_id: Идентификатор app- или пользовательского соединения.
        model: Итоговый идентификатор модели (после default/allowlist).
        source: Источник соединения (`app`/`user`).
        protocol: Протокол чат-клиента.
        base_url: Endpoint соединения.
        connection: Нейтральное описание соединения без значения ключа.
        purpose: Назначение разрешения (`chat`/`internal`).
        user_id: Владелец для пользовательского соединения; вне логов.
        user_provider: Доменная запись владельца для сборки клиента; вне repr.
    """

    provider_id: str
    model: str
    source: ProviderSource
    protocol: LLMCompatibility
    base_url: str
    connection: ProviderConnection
    purpose: ModelPurpose = ModelPurpose.CHAT
    user_id: str = field(default='', repr=False)
    user_provider: UserLLMProvider | None = field(default=None, repr=False)

    @property
    def requires_api_key(self) -> bool:
        """Требует ли соединение ключ доступа."""
        return self.connection.requires_api_key

    @property
    def no_auth(self) -> bool:
        """Явно ли соединение без аутентификации."""
        return self.connection.no_auth

    @property
    def allow_private(self) -> bool:
        """Разрешена ли приватная сеть пользовательского endpoint."""
        return self.connection.allow_private

    @property
    def credential_ref(self) -> str:
        """Несекретная ссылка на источник ключа."""
        return self.connection.credential_ref


@dataclass(frozen=True, slots=True)
class SetUserLLMProviderEnabledCommand:
    """Включить или выключить провайдера в селекторе."""

    user_id: str
    provider_id: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class DeleteUserLLMProviderCommand:
    """Удалить провайдера вместе с настройками (ключ и так не хранится)."""

    user_id: str
    provider_id: str


@dataclass(frozen=True, slots=True)
class UserLLMProviderView:
    """Безопасное представление для UI.

    Attributes:
        provider_id: Идентификатор выбора модели.
        label: Отображаемое имя.
        base_url: Endpoint.
        compatibility: Протокол.
        default_model: Модель по умолчанию.
        models: Доступные модели.
        allow_private: Разрешена ли приватная сеть.
        enabled: Включён ли провайдер.
        requires_api_key: Нужен ли ключ в сессии.
        key_configured: Сохранён ли активный ключ в Secret Vault.
        key_hint: Короткая маска сохранённого ключа (`***` для коротких).
        created_at: Время создания.
    """

    provider_id: str
    label: str
    base_url: str
    compatibility: str
    default_model: str
    models: tuple[str, ...] = field(default_factory=tuple)
    allow_private: bool = False
    enabled: bool = True
    requires_api_key: bool = True
    key_configured: bool = False
    key_hint: str = ''
    created_at: datetime | None = None
