"""Доменная модель пользовательских MCP-серверов (connectors).

Пользователь сам добавляет HTTP MCP-сервер и ключ. Ключ **не хранится**: он
живёт в памяти браузерной сессии и передаётся только на время запуска. Домен
поэтому знает лишь адрес сервера, его каталог инструментов и риск-класс.

Инварианты:
    * только HTTPS и публичный хост: `file:`, `localhost` и приватные адреса
      запрещены (SSRF);
    * stdio для пользовательских серверов запрещён (это был бы RCE);
    * инструмент активен только после явного подтверждения пользователем;
    * риск классифицируется нами, а не аннотациями сервера: неизвестное
      считается `write` и требует подтверждения;
    * `schema_hash` фиксирует схему, которую видел пользователь.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from src.domain.net_policy import MAX_URL_CHARS, is_forbidden_host

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'DiscoveredMCPTool',
    'MCPToolRisk',
    'UserMCPServer',
    'UserMCPServerStatus',
    'UserMCPTool',
    'canonical_schema_hash',
    'classify_tool_risk',
    'normalize_server_name',
    'validate_server_url',
]

#: Допустимое имя сервера: попадает в namespace инструментов модели.
_SERVER_NAME = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')

#: Разделитель слов в имени инструмента (snake_case, kebab-case, camelCase).
_WORD_SPLIT = re.compile(r'[^a-z0-9]+')
_CAMEL_SPLIT = re.compile(r'(?<=[a-z0-9])(?=[A-Z])')

_DESTRUCTIVE_WORDS = frozenset(
    {
        'delete',
        'remove',
        'drop',
        'destroy',
        'purge',
        'wipe',
        'erase',
        'revoke',
        'transfer',
        'pay',
        'purchase',
        'refund',
        'withdraw',
        'send',
        'publish',
        'deploy',
        'terminate',
        'cancel',
        'approve',
        'execute',
        'run',
    }
)
_WRITE_WORDS = frozenset(
    {
        'create',
        'update',
        'insert',
        'write',
        'post',
        'put',
        'patch',
        'set',
        'add',
        'edit',
        'upload',
        'move',
        'rename',
        'apply',
        'submit',
        'schedule',
        'book',
        'invite',
        'assign',
        'close',
        'open',
        'archive',
        'enable',
        'disable',
        'start',
        'stop',
        'trigger',
        'modify',
    }
)
_READ_WORDS = frozenset(
    {
        'get',
        'list',
        'search',
        'read',
        'fetch',
        'lookup',
        'find',
        'query',
        'describe',
        'status',
        'count',
        'retrieve',
        'show',
        'view',
        'check',
        'inspect',
        'preview',
    }
)


class MCPToolRisk(StrEnum):
    """Риск инструмента: от чтения до необратимого действия."""

    READ = 'read'
    WRITE = 'write'
    DESTRUCTIVE = 'destructive'


class UserMCPServerStatus(StrEnum):
    """Состояние пользовательского сервера."""

    ACTIVE = 'active'
    DISABLED = 'disabled'
    ERROR = 'error'


@dataclass(frozen=True, slots=True)
class DiscoveredMCPTool:
    """Инструмент, объявленный сервером при discovery (недоверенный текст)."""

    name: str
    description: str = ''
    input_schema: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class UserMCPTool:
    """Подтверждаемый инструмент пользовательского сервера.

    Attributes:
        server_id: Сервер-владелец инструмента.
        user_id: Владелец сервера.
        name: Сырое имя инструмента на сервере.
        description: Описание от сервера (недоверенный текст).
        input_schema: JSON Schema аргументов на момент подтверждения.
        schema_hash: Хэш канонической схемы (защита от подмены).
        risk: Наш риск-класс; `write`/`destructive` требуют HITL.
        enabled: Подтверждён ли инструмент пользователем.
        discovered_at: Когда инструмент впервые/последний раз обнаружен.
    """

    server_id: str
    user_id: str
    name: str
    description: str = ''
    input_schema: dict[str, Any] = field(default_factory=dict)
    schema_hash: str = ''
    risk: MCPToolRisk = MCPToolRisk.WRITE
    enabled: bool = False
    discovered_at: datetime | None = None

    @property
    def requires_approval(self) -> bool:
        """Требует ли вызов подтверждения человеком."""
        return self.risk in {MCPToolRisk.WRITE, MCPToolRisk.DESTRUCTIVE}


@dataclass(frozen=True, slots=True)
class UserMCPServer:
    """Пользовательский MCP-сервер (HTTP).

    Attributes:
        server_id: Стабильный идентификатор.
        user_id: Владелец; чужие серверы невидимы и неисполнимы.
        name: Slug, часть namespace инструментов.
        url: HTTPS-endpoint MCP.
        status: `active`, `disabled` или `error` (discovery не удался).
        revision: Инкремент при любом изменении каталога/настроек.
        allow_data_egress: Разрешено ли отправлять на сервер данные пользователя.
        last_error: Безопасное описание последней ошибки discovery.
        created_at: Время создания.
        updated_at: Время последнего изменения.
    """

    server_id: str
    user_id: str
    name: str
    url: str
    status: UserMCPServerStatus = UserMCPServerStatus.ACTIVE
    revision: int = 1
    allow_data_egress: bool = False
    last_error: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


def normalize_server_name(raw: str) -> str:
    """Проверить и вернуть slug сервера.

    Raises:
        ValueError: Имя не соответствует допустимому шаблону.
    """
    name = raw.strip().casefold()
    if not _SERVER_NAME.match(name):
        raise ValueError('Имя сервера: 1–32 символа, только a-z, 0-9, «_» и «-», начинается с буквы или цифры.')
    return name


def validate_server_url(raw: str) -> str:
    """Проверить URL пользовательского MCP-сервера (HTTPS + публичный хост).

    Проверка адреса — статическая: DNS-разрешение и rebinding остаются
    остаточным риском, поэтому вызов дополнительно ограничен таймаутом и не
    повторяется автоматически.

    Raises:
        ValueError: URL небезопасен или некорректен.
    """
    url = raw.strip()
    if not url:
        raise ValueError('Укажите URL MCP-сервера.')
    if len(url) > MAX_URL_CHARS:
        raise ValueError('URL MCP-сервера слишком длинный.')
    parts = urlsplit(url)
    if parts.scheme != 'https':
        raise ValueError('Пользовательский MCP-сервер должен использовать HTTPS.')
    if not parts.hostname:
        raise ValueError('URL MCP-сервера без хоста.')
    if parts.username or parts.password:
        raise ValueError('URL не должен содержать логин или пароль.')
    if parts.fragment:
        raise ValueError('URL MCP-сервера не должен содержать fragment.')
    host = parts.hostname.rstrip('.').casefold()
    if is_forbidden_host(host):
        raise ValueError('Локальные и внутренние адреса запрещены.')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return url
    if not address.is_global:
        raise ValueError('Приватные, loopback и link-local адреса запрещены.')
    return url


def _tokens(name: str) -> set[str]:
    """Разбить имя инструмента на слова для эвристики риска."""
    spaced = _CAMEL_SPLIT.sub('_', name)
    return {token for token in _WORD_SPLIT.split(spaced.casefold()) if token}


def classify_tool_risk(name: str, description: str = '') -> MCPToolRisk:
    """Классифицировать риск инструмента по имени и описанию.

    Аннотации MCP (`readOnlyHint` и др.) — подсказки сервера, а не политика,
    поэтому не используются. Неизвестный инструмент считается `write`:
    ошибочно требовать подтверждение безопаснее, чем ошибочно его не требовать.
    """
    tokens = _tokens(name) | _tokens(description[:200])
    if tokens & _DESTRUCTIVE_WORDS:
        return MCPToolRisk.DESTRUCTIVE
    if tokens & _WRITE_WORDS:
        return MCPToolRisk.WRITE
    if tokens & _READ_WORDS:
        return MCPToolRisk.READ
    return MCPToolRisk.WRITE


def canonical_schema_hash(schema: dict[str, Any]) -> str:
    """Стабильный хэш JSON Schema (порядок ключей не влияет)."""
    canonical = json.dumps(schema, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return f'sha256:{sha256(canonical.encode("utf-8")).hexdigest()}'
