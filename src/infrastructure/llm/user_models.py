"""Сборка чат-модели для пользовательского провайдера.

Протокол выбирает пользователь, а не имя бренда: `openai_chat`,
`openai_responses`, `anthropic`, `ollama`. Ключ приходит только на время
запуска и не кэшируется вместе с моделью.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from src.agent_core.models.errors import ProviderConfigError
from src.agent_core.models.protocols import ChatProtocol, build_protocol_chat_model
from src.application.errors import SourceUnavailableError
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider, validate_user_base_url
from src.infrastructure.http.http_factory import create_guarded_async_client
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

__all__ = ['build_user_chat_model', 'probe_user_provider']

_log = get_logger(__name__)

#: Таймаут одного запроса модели.
_REQUEST_TIMEOUT = 60.0

#: Таймаут проверки ключа/списка моделей.
_PROBE_TIMEOUT = 10.0

#: С этого кода ответ считается ошибкой.
_HTTP_ERROR = 400

#: Редирект не выполняется guarded-клиентом; для probe это отказ, не успех.
_HTTP_REDIRECT = 300

#: Код «маршрут не реализован»: список моделей недоступен.
_HTTP_NOT_FOUND = 404


def build_user_chat_model(provider: UserLLMProvider, *, model: str, api_key: str) -> BaseChatModel:
    """Собрать модель выбранного протокола.

    Raises:
        ProviderConfigError: Нет ключа, протокол требует отсутствующий пакет
            или base_url нарушает сетевую политику (включая DNS-резолв в
            loopback/private/metadata).
    """
    _validate_provider_endpoint(provider)
    selected = (model or provider.default_model).strip()
    if not selected:
        raise ProviderConfigError('Не выбрана модель пользовательского провайдера.')
    key = api_key.strip()
    if provider.compatibility.requires_api_key and not key:
        raise ProviderConfigError('Не задан ключ пользовательского провайдера.')
    protocol = _protocol_for_compatibility(provider.compatibility)
    return build_protocol_chat_model(
        protocol,
        model=selected,
        base_url=provider.base_url,
        api_key=key or None,
        timeout=_REQUEST_TIMEOUT,
        max_retries=0,
        no_auth=not provider.compatibility.requires_api_key,
        guard_http=True,
        allow_private=provider.allow_private,
    )


def _protocol_for_compatibility(compatibility: LLMCompatibility) -> ChatProtocol:
    """Сопоставить доменный протокол пользователя общему chat-model factory."""
    if compatibility is LLMCompatibility.OPENAI_RESPONSES:
        return ChatProtocol.OPENAI_RESPONSES
    if compatibility is LLMCompatibility.ANTHROPIC:
        return ChatProtocol.ANTHROPIC
    if compatibility is LLMCompatibility.OLLAMA:
        return ChatProtocol.OLLAMA
    return ChatProtocol.OPENAI_CHAT


def _validate_provider_endpoint(provider: UserLLMProvider) -> None:
    """Проверить base_url статически и по реальному DNS-резолву.

    `allow_private` — явное согласие пользователя на локальную модель:
    private/loopback разрешены, но metadata и link-local проверяются и по DNS.
    Синхронный резолв нужен, потому что `build_user_chat_model` вызывается из
    sync-контракта сборки графа.

    Raises:
        ProviderConfigError: URL небезопасен, не резолвится или ведёт внутрь.
    """
    try:
        validate_user_base_url(provider.base_url, allow_private=provider.allow_private)
    except ValueError as exc:
        raise ProviderConfigError(str(exc)) from exc
    try:
        UrlGuard().ensure_provider_host_sync(provider.base_url, allow_private=provider.allow_private)
    except SourceUnavailableError as exc:
        _log.warning(
            'пользовательский провайдер отклонён сетевой политикой',
            extra={'provider_id': provider.provider_id, 'reason': 'unsafe_url'},
        )
        raise ProviderConfigError('URL провайдера указывает на локальный или внутренний адрес.') from exc


async def _probe_endpoint_allowed(provider: UserLLMProvider) -> bool:
    """Проверить URL провайдера до сетевого probe (статика + DNS в потоке)."""
    try:
        validate_user_base_url(provider.base_url, allow_private=provider.allow_private)
    except ValueError:
        _log.warning(
            'проверка пользовательского провайдера отклонена сетевой политикой',
            extra={'provider_id': provider.provider_id, 'reason': 'unsafe_url'},
        )
        return False
    try:
        await UrlGuard().ensure_provider_host(provider.base_url, allow_private=provider.allow_private)
    except SourceUnavailableError:
        _log.warning(
            'проверка пользовательского провайдера отклонена сетевой политикой',
            extra={'provider_id': provider.provider_id, 'reason': 'unsafe_url'},
        )
        return False
    return True


async def probe_user_provider(  # noqa: C901, PLR0911 - у каждого класса отказа свой исход
    provider: UserLLMProvider,
    *,
    api_key: str,
) -> tuple[bool | None, str]:
    """Проверить ключ и доступность, не тратя токены на генерацию.

    Returns:
        `(True, 'answered')` — провайдер ответил; `(False, reason)` — отказ с
        машинной причиной (`missing_key`, `invalid_key`, `request_failed`,
        `connection_failed`); `(None, 'models_unavailable')` — проверка
        невозможна без платного запроса. Текст для пользователя выбирает UI
        по причине и локали аккаунта.
    """
    try:
        validate_user_base_url(provider.base_url, allow_private=provider.allow_private)
    except ValueError:
        _log.warning(
            'проверка пользовательского провайдера отклонена сетевой политикой',
            extra={'provider_id': provider.provider_id, 'reason': 'unsafe_url'},
        )
        return False, 'connection_failed'
    if provider.compatibility is LLMCompatibility.OLLAMA:
        if not await _probe_endpoint_allowed(provider):
            return False, 'connection_failed'
        return await _probe_ollama(provider)
    key = api_key.strip()
    if not key:
        return False, 'missing_key'
    if not await _probe_endpoint_allowed(provider):
        return False, 'connection_failed'
    headers = {'Authorization': f'Bearer {key}'}
    path = '/models'
    if provider.compatibility is LLMCompatibility.ANTHROPIC:
        headers = {'x-api-key': key, 'anthropic-version': '2023-06-01'}
    try:
        async with create_guarded_async_client(
            base_url=provider.base_url,
            timeout=_PROBE_TIMEOUT,
            headers=headers,
        ) as client:
            response = await client.get(path)
    except httpx.HTTPError:
        return False, 'connection_failed'
    if response.status_code in {401, 403}:
        return False, 'invalid_key'
    if response.status_code == _HTTP_NOT_FOUND:
        return None, 'models_unavailable'
    if _HTTP_REDIRECT <= response.status_code < _HTTP_ERROR or response.status_code >= _HTTP_ERROR:
        return False, 'request_failed'
    return True, 'answered'


async def _probe_ollama(provider: UserLLMProvider) -> tuple[bool | None, str]:
    """Проверить локальный Ollama через `/api/tags`."""
    try:
        async with create_guarded_async_client(base_url=provider.base_url, timeout=_PROBE_TIMEOUT) as client:
            response = await client.get('/api/tags')
    except httpx.HTTPError:
        return False, 'connection_failed'
    if response.status_code >= _HTTP_REDIRECT:
        return False, 'request_failed'
    return True, 'answered'


class UserLLMProbe:
    """Адаптер `UserLLMProbePort` поверх дешёвой HTTP-проверки."""

    async def probe(self, provider: UserLLMProvider, *, api_key: str) -> tuple[bool | None, str]:
        """Проверить провайдера без генерации токенов."""
        return await probe_user_provider(provider, api_key=api_key)
