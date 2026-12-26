"""Разрешение выбора LLM-модели и нейтральный read-model соединения.

Модуль описывает то, что видит прикладной резолвер после объединения
app-соединений из конфигурации установки и пользовательских провайдеров:
источник, протокол, адрес, известные/разрешённые модели и ссылку на источник
ключа. Значения секретов сюда не входят.

Ошибки разрешения типизированы кодом (`unknown_provider`, `forbidden`,
`model_not_allowed`, `missing_credential`, `egress`): вызывающий слой
показывает безопасную причину и не подменяет выбор молчаливым fallback.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.domain.llm_provider import LLMCompatibility

__all__ = [
    'MODEL_ID_PATTERN',
    'MissingModelCredentialError',
    'ModelEgressError',
    'ModelForbiddenError',
    'ModelNotAllowedError',
    'ModelPurpose',
    'ModelResolutionCode',
    'ModelResolutionError',
    'ProviderConnection',
    'ProviderSource',
    'UnknownModelProviderError',
    'validate_model_identifier',
]

#: Допустимый идентификатор модели в выборе; модель может содержать тег Ollama.
MODEL_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$')


class ProviderSource(StrEnum):
    """Откуда пришло соединение провайдера."""

    APP = 'app'
    USER = 'user'


class ModelPurpose(StrEnum):
    """Назначение разрешаемой модели."""

    CHAT = 'chat'
    INTERNAL = 'internal'


class ModelResolutionCode(StrEnum):
    """Машинные коды отказов `ModelResolver`."""

    UNKNOWN_PROVIDER = 'unknown_provider'
    FORBIDDEN = 'forbidden'
    MODEL_NOT_ALLOWED = 'model_not_allowed'
    MISSING_CREDENTIAL = 'missing_credential'
    EGRESS = 'egress'


class ModelResolutionError(ValueError):
    """Типизированный отказ разрешения модели без секретов в тексте.

    Attributes:
        code: Машинный код причины.
        provider: Запрошенный идентификатор провайдера.
        model: Запрошенный идентификатор модели.
    """

    code: ModelResolutionCode = ModelResolutionCode.FORBIDDEN

    def __init__(
        self,
        message: str,
        *,
        provider: str = '',
        model: str = '',
        code: ModelResolutionCode | None = None,
    ) -> None:
        """Зафиксировать безопасное сообщение и контекст выбора."""
        super().__init__(message)
        self.provider = provider
        self.model = model
        if code is not None:
            self.code = code

    def __repr__(self) -> str:
        """Показать только код и безопасный контекст."""
        return f'{type(self).__name__}(code={self.code.value!r}, provider={self.provider!r}, model={self.model!r})'


class UnknownModelProviderError(ModelResolutionError):
    """Провайдер не найден среди app-соединений и провайдеров владельца."""

    code = ModelResolutionCode.UNKNOWN_PROVIDER


class ModelForbiddenError(ModelResolutionError):
    """Соединение недоступно для роли, политики или владельца."""

    code = ModelResolutionCode.FORBIDDEN


class ModelNotAllowedError(ModelResolutionError):
    """Модель не разрешена политикой соединения или не задана/невалидна."""

    code = ModelResolutionCode.MODEL_NOT_ALLOWED


class MissingModelCredentialError(ModelResolutionError):
    """У соединения нет активного ключа, хотя протокол его требует."""

    code = ModelResolutionCode.MISSING_CREDENTIAL


class ModelEgressError(ModelResolutionError):
    """Ключ владельца запрещён для хоста выбранного endpoint."""

    code = ModelResolutionCode.EGRESS


@dataclass(frozen=True, slots=True)
class ProviderConnection:
    """Нейтральное описание соединения провайдера без секретов.

    Attributes:
        provider_id: Идентификатор соединения (`provider:model` до двоеточия).
        source: App-соединение установки или пользовательский провайдер.
        label: Отображаемое имя.
        base_url: Адрес endpoint.
        protocol: Протокол общения (`openai_chat`, `anthropic`, `ollama`, ...).
        default_model: Модель по умолчанию, если выбор не указан явно.
        models: Известные модели для селектора.
        allowed_models: Явный allowlist моделей; пустой кортеж — без ограничения.
        user_selectable: Доступно ли соединение пользовательскому выбору модели.
        enabled: Включено ли соединение.
        requires_api_key: Требует ли протокол ключ доступа.
        allow_private: Разрешена ли приватная сеть (только пользовательский URL).
        no_auth: Соединение явно без аутентификации (локальный llama.cpp).
        credential_ref: Несекретная ссылка на источник ключа (имя env/привязки).
    """

    provider_id: str
    source: ProviderSource
    label: str
    base_url: str
    protocol: LLMCompatibility
    default_model: str = ''
    models: tuple[str, ...] = ()
    allowed_models: tuple[str, ...] = ()
    user_selectable: bool = True
    enabled: bool = True
    requires_api_key: bool = False
    allow_private: bool = False
    no_auth: bool = False
    credential_ref: str = ''

    def known_models(self) -> tuple[str, ...]:
        """Вернуть модели для селектора, включив модель по умолчанию."""
        values = [self.default_model, *self.models]
        return tuple(dict.fromkeys(item.strip() for item in values if item and item.strip()))


def validate_model_identifier(raw: str) -> str:
    """Нормализовать и проверить идентификатор модели.

    Raises:
        ValueError: Идентификатор пуст или содержит недопустимые символы.
    """
    value = raw.strip()
    if not value or not MODEL_ID_PATTERN.match(value):
        raise ValueError(f'Недопустимый идентификатор модели: {raw!r}')
    return value
