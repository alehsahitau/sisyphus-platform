"""DTO пользовательских LLM-провайдеров (без секретов)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'AddUserLLMProviderCommand',
    'DeleteUserLLMProviderCommand',
    'ModelOptionView',
    'SetUserLLMProviderEnabledCommand',
    'UserLLMProviderView',
]


@dataclass(frozen=True, slots=True)
class ModelOptionView:
    """Модель для селектора.

    Attributes:
        id: `provider:model` — значение, которое уходит в `modes.model`.
        label: Человекочитаемая подпись.
        preferred: Модель выбрана пользователем как основная у своего провайдера;
            селектор чата выбирает её, когда явного выбора ещё нет.
    """

    id: str
    label: str
    preferred: bool = False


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
    created_at: datetime | None = None
