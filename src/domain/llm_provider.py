"""Домен пользовательских LLM-провайдеров.

Пользователь сам задаёт endpoint, совместимость и список моделей; ключ хранится
отдельно в Secret Vault, а запуск получает непрозрачную ссылку. Домен знает
адрес и протокол, но не секрет.

Инварианты:
    * база — `http`/`https` без `userinfo` и fragment;
    * по умолчанию запрещены локальные, приватные и metadata-адреса (SSRF);
      пользователь может осознанно разрешить приватную сеть для локальной модели,
      но metadata/link-local остаются запрещены всегда;
    * совместимость — закрытый набор протоколов, а не свободная строка.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from src.domain.net_policy import MAX_URL_CHARS, is_forbidden_target, is_metadata_host

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'PROVIDER_ID_PATTERN',
    'RESERVED_APP_PROVIDER_IDS',
    'LLMCompatibility',
    'UserLLMProvider',
    'is_reserved_app_provider_id',
    'normalize_compatibility',
    'validate_provider_id',
    'validate_user_base_url',
]

#: Допустимый идентификатор провайдера: попадает в `modes.model` и кэш графов.
PROVIDER_ID_PATTERN = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')

#: Идентификаторы app-соединений и их исторических алиасов: пользовательский
#: провайдер не может занять такое имя, иначе выбор смешивал бы два источника.
RESERVED_APP_PROVIDER_IDS: frozenset[str] = frozenset({'ollama', 'mistral', 'openai', 'deepseek', 'server', 'qwen3'})


def is_reserved_app_provider_id(provider_id: str) -> bool:
    """Проверить, зарезервирован ли идентификатор за app-соединением."""
    return provider_id.strip().lower() in RESERVED_APP_PROVIDER_IDS


class LLMCompatibility(StrEnum):
    """Протокол, по которому приложение говорит с провайдером."""

    OPENAI_CHAT = 'openai_chat'
    OPENAI_RESPONSES = 'openai_responses'
    ANTHROPIC = 'anthropic'
    OLLAMA = 'ollama'

    @property
    def requires_api_key(self) -> bool:
        """Нужен ли ключ для этого протокола."""
        return self is not LLMCompatibility.OLLAMA


@dataclass(frozen=True, slots=True)
class UserLLMProvider:
    """Пользовательский провайдер моделей (без секрета).

    Attributes:
        provider_id: Стабильный идентификатор, он же префикс выбора модели.
        user_id: Владелец; чужие провайдеры невидимы.
        label: Отображаемое имя.
        base_url: Endpoint провайдера.
        compatibility: Протокол (`openai_chat`, `anthropic`, ...).
        default_model: Модель по умолчанию, если пользователь не выбрал.
        models: Известные модели для селектора.
        allow_private: Разрешена ли приватная сеть (локальная модель).
        enabled: Включён ли провайдер в селекторе.
        created_at: Время создания.
        updated_at: Время изменения.
    """

    provider_id: str
    user_id: str
    label: str
    base_url: str
    compatibility: LLMCompatibility
    default_model: str = ''
    models: tuple[str, ...] = ()
    allow_private: bool = False
    enabled: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def requires_api_key(self) -> bool:
        """Нужен ли ключ пользователя для запуска."""
        return self.compatibility.requires_api_key

    def model_choices(self) -> tuple[str, ...]:
        """Вернуть известные модели, включая модель по умолчанию."""
        values = [self.default_model, *self.models]
        return tuple(dict.fromkeys(item.strip() for item in values if item.strip()))


def normalize_compatibility(raw: str) -> LLMCompatibility:
    """Привести строку совместимости к закрытому набору.

    Raises:
        ValueError: Значение неизвестно.
    """
    value = raw.strip().lower()
    try:
        return LLMCompatibility(value)
    except ValueError as exc:
        allowed = ', '.join(item.value for item in LLMCompatibility)
        raise ValueError(f'Совместимость {raw!r} неизвестна; допустимо: {allowed}') from exc


def validate_provider_id(raw: str) -> str:
    """Проверить идентификатор провайдера.

    Raises:
        ValueError: Идентификатор не соответствует шаблону.
    """
    value = raw.strip().lower()
    if not PROVIDER_ID_PATTERN.match(value):
        raise ValueError('Идентификатор провайдера: 1–32 символа, a-z, 0-9, «_» и «-».')
    return value


def validate_user_base_url(raw: str, *, allow_private: bool = False) -> str:
    """Проверить URL провайдера с учётом разрешения приватной сети.

    `allow_private` снимает запрет private/loopback, но metadata-хосты,
    link-local и metadata-сети (`fd00:ec2::254`, встроенные IPv4-формы)
    запрещаются при любом значении флага.

    Raises:
        ValueError: URL небезопасен или некорректен.
    """
    value = raw.strip().rstrip('/')
    if not value:
        raise ValueError('Укажите URL провайдера.')
    if len(value) > MAX_URL_CHARS:
        raise ValueError('URL провайдера слишком длинный.')
    parts = urlsplit(value)
    if parts.scheme not in {'http', 'https'}:
        raise ValueError('URL провайдера должен начинаться с http:// или https://.')
    if parts.username or parts.password:
        raise ValueError('URL провайдера не должен содержать логин или пароль.')
    if parts.fragment:
        raise ValueError('URL провайдера не должен содержать fragment.')
    host = (parts.hostname or '').strip().rstrip('.').lower()
    if not host:
        raise ValueError('URL провайдера должен содержать хост.')
    if _forbidden_host(host, allow_private=allow_private):
        if allow_private or is_metadata_host(host):
            raise ValueError('Metadata и link-local адреса запрещены всегда.')
        raise ValueError('Локальные и приватные адреса запрещены без явного разрешения.')
    return value


def _forbidden_host(host: str, *, allow_private: bool = False) -> bool:
    """Проверить хост на локальные, приватные и metadata-адреса.

    Имя нормализуется здесь, а не только у вызывающего: `127.0.0.1.`,
    `localhost.`, `127.1` и `0x7f000001` — тот же внутренний адрес, но
    стандартный `ipaddress` их не принимает, поэтому разбор идёт через общую
    `parse_host_ip` и общий `is_forbidden_target` (NAT64/встроенный IPv4 тоже).
    """
    normalized = host.rstrip('.')
    return is_forbidden_target(normalized, allow_private=allow_private)
