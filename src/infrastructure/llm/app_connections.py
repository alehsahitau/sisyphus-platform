"""Преобразование `LLMConfig` в нейтральный app-каталог соединений.

Каталог не содержит секретов: только несекретные метаданные профиля и ссылку
на источник ключа (`credential_ref`). Значения ключей разрешает адаптер
credentials на границе сборки клиента.
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from src.agent_core.models.settings import (
    SERVER_PROVIDER_NAME,
    ApiProviderProfile,
    LLMConfig,
    ProviderKind,
    ProviderProfile,
)
from src.domain.llm_provider import LLMCompatibility
from src.domain.llm_resolution import ProviderConnection, ProviderSource
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'app_connection_from_profile',
    'app_connections_from_llm_config',
    'is_loopback_url',
    'protocol_for_kind',
]

_log = get_logger(__name__)

#: Соответствие видов app-профилей закрытому набору протоколов чат-модели.
_PROTOCOLS: dict[ProviderKind, LLMCompatibility] = {
    ProviderKind.OLLAMA: LLMCompatibility.OLLAMA,
    ProviderKind.MISTRALAI: LLMCompatibility.OPENAI_CHAT,
    ProviderKind.OPENAI: LLMCompatibility.OPENAI_CHAT,
    ProviderKind.DEEPSEEK: LLMCompatibility.OPENAI_CHAT,
    ProviderKind.OPENAI_COMPATIBLE: LLMCompatibility.OPENAI_CHAT,
}


def protocol_for_kind(kind: ProviderKind) -> LLMCompatibility:
    """Вернуть протокол чат-клиента для вида app-провайдера."""
    return _PROTOCOLS.get(kind, LLMCompatibility.OPENAI_CHAT)


def is_loopback_url(url: str | None) -> bool:
    """Проверить, что endpoint указывает на loopback-хост."""
    if not url or not url.strip():
        return False
    host = (urlsplit(url.strip()).hostname or '').strip('[]').lower()
    if host in {'localhost', '127.0.0.1', '::1'}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        _log.debug('хост не является IP-адресом', extra={'code': 'llm_host_not_ip'})
        return False


def app_connections_from_llm_config(config: LLMConfig) -> tuple[ProviderConnection, ...]:
    """Собрать app-соединения из существующих профилей `LLMConfig`."""
    connections: list[ProviderConnection] = []
    for name in config.provider_names():
        try:
            profile: Any = config.profile(name)
        except Exception as exc:  # noqa: BLE001 - один профиль не должен скрывать остальные
            _log.warning(
                'app-профиль провайдера не прочитан для каталога',
                extra={'provider': name, 'error_type': type(exc).__name__},
            )
            continue
        connections.append(app_connection_from_profile(name, profile, config=config))
    return tuple(connections)


def app_connection_from_profile(
    name: str,
    profile: ProviderProfile | Any,
    *,
    config: LLMConfig | None = None,
) -> ProviderConnection:
    """Построить безопасное описание app-соединения из профиля."""
    provider_id = name.strip().lower()
    kind = getattr(profile, 'provider_kind', None)
    if not isinstance(kind, ProviderKind):
        raw_kind = getattr(profile, 'kind', None)
        kind = raw_kind if isinstance(raw_kind, ProviderKind) else None
    if kind is None:
        kind = ProviderKind.OLLAMA if provider_id == 'ollama' else ProviderKind.OPENAI_COMPATIBLE
    protocol = protocol_for_kind(kind)
    base_url = _profile_base_url(profile, kind, config=config)
    known_models = _profile_models(profile)
    allowed_models = _normalized_strings(getattr(profile, 'allowed_models', ()) or ())
    label = str(getattr(profile, 'label', '') or '').strip() or provider_id
    no_auth = bool(getattr(profile, 'no_auth', False))
    # Явный no-auth профиль и loopback OpenAI-совместимого endpoint (llama.cpp)
    # не требуют ключа; внешний endpoint без ключа остаётся missing_credential.
    loopback_no_auth = protocol is LLMCompatibility.OPENAI_CHAT and is_loopback_url(base_url)
    requires_api_key = not (kind is ProviderKind.OLLAMA or no_auth or loopback_no_auth)
    credential_ref = ''
    if isinstance(profile, ApiProviderProfile) or hasattr(profile, 'credential_ref'):
        credential_ref = str(getattr(profile, 'credential_ref', '') or '').strip()
    if provider_id == SERVER_PROVIDER_NAME and not credential_ref:
        credential_ref = 'LLM_SERVER_PROVIDER__API_KEY'
    return ProviderConnection(
        provider_id=provider_id,
        source=ProviderSource.APP,
        label=label,
        base_url=base_url,
        protocol=protocol,
        default_model=str(getattr(profile, 'model', '') or '').strip(),
        models=known_models,
        allowed_models=allowed_models,
        user_selectable=bool(getattr(profile, 'user_selectable', True)),
        enabled=True,
        requires_api_key=requires_api_key,
        allow_private=False,
        no_auth=no_auth or loopback_no_auth or kind is ProviderKind.OLLAMA,
        credential_ref=credential_ref,
    )


def _profile_base_url(profile: Any, kind: ProviderKind, *, config: LLMConfig | None) -> str:
    """Определить endpoint профиля с fallback на `base_urls` конфига."""
    explicit = getattr(profile, 'base_url', None)
    if explicit and str(explicit).strip():
        return str(explicit).strip().rstrip('/')
    if config is not None:
        defaults = getattr(config, 'base_urls', None)
        if isinstance(defaults, dict):
            fallback = defaults.get(kind)
            if fallback:
                return str(fallback).strip().rstrip('/')
    return ''


def _profile_models(profile: Any) -> tuple[str, ...]:
    """Собрать известные модели профиля, начиная с модели по умолчанию."""
    raw = getattr(profile, 'models', ()) or ()
    if isinstance(raw, str):
        raw = (raw,)
    values: list[str] = []
    default_model = str(getattr(profile, 'model', '') or '').strip()
    if default_model:
        values.append(default_model)
    values.extend(str(item).strip() for item in raw if str(item).strip())
    return tuple(dict.fromkeys(values))


def _normalized_strings(raw: Sequence[Any] | Any) -> tuple[str, ...]:
    """Нормализовать последовательность строк, сохранив порядок."""
    if isinstance(raw, str):
        raw = (raw,)
    return tuple(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
