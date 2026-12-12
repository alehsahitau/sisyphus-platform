"""Сборка чат-модели для пользовательского провайдера.

Протокол выбирает пользователь, а не имя бренда: `openai_chat`,
`openai_responses`, `anthropic`, `ollama`. Ключ приходит только на время
запуска и не кэшируется вместе с моделью.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
from pydantic import SecretStr

from src.agent_core.models.errors import ProviderConfigError
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

__all__ = ['build_user_chat_model', 'probe_user_provider']

#: Таймаут одного запроса модели.
_REQUEST_TIMEOUT = 60.0

#: Таймаут проверки ключа/списка моделей.
_PROBE_TIMEOUT = 10.0

#: С этого кода ответ считается ошибкой.
_HTTP_ERROR = 400

#: Код «маршрут не реализован»: список моделей недоступен.
_HTTP_NOT_FOUND = 404


def build_user_chat_model(provider: UserLLMProvider, *, model: str, api_key: str) -> BaseChatModel:
    """Собрать модель выбранного протокола.

    Raises:
        ProviderConfigError: Нет ключа или протокол требует отсутствующий пакет.
    """
    selected = (model or provider.default_model).strip()
    if not selected:
        raise ProviderConfigError('Не выбрана модель пользовательского провайдера.')
    key = api_key.strip()
    if provider.compatibility.requires_api_key and not key:
        raise ProviderConfigError('Не задан ключ пользовательского провайдера.')
    if provider.compatibility is LLMCompatibility.OLLAMA:
        return _build_ollama(provider, selected)
    if provider.compatibility is LLMCompatibility.ANTHROPIC:
        return _build_anthropic(provider, selected, key)
    return _build_openai(provider, selected, key, responses=provider.compatibility is LLMCompatibility.OPENAI_RESPONSES)


def _build_openai(provider: UserLLMProvider, model: str, api_key: str, *, responses: bool) -> BaseChatModel:
    """Собрать `ChatOpenAI` для chat/completions или responses."""
    try:
        from langchain_openai import ChatOpenAI  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:  # pragma: no cover - защита от неполной установки
        raise ProviderConfigError('Не установлен langchain-openai.') from exc
    kwargs: dict[str, Any] = {
        'model': model,
        'api_key': SecretStr(api_key) if api_key else SecretStr('not-needed'),
        'base_url': provider.base_url,
        'timeout': _REQUEST_TIMEOUT,
        'max_retries': 0,
    }
    if responses:
        kwargs['use_responses_api'] = True
        # Без серверного хранения reasoning-блоки возвращаются только с
        # encrypted_content; иначе следующий ход молча потеряет reasoning.
        kwargs['store'] = False
        kwargs['include'] = ['reasoning.encrypted_content']
    return ChatOpenAI(**kwargs)


def _build_anthropic(provider: UserLLMProvider, model: str, api_key: str) -> BaseChatModel:
    """Собрать нативный клиент Anthropic."""
    try:
        from langchain_anthropic import ChatAnthropic  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:  # pragma: no cover - защита от неполной установки
        raise ProviderConfigError('Не установлен langchain-anthropic.') from exc
    kwargs: dict[str, Any] = {
        'model': model,
        'anthropic_api_key': SecretStr(api_key),
        'anthropic_api_url': provider.base_url,
        'default_request_timeout': _REQUEST_TIMEOUT,
        'max_retries': 0,
    }
    return ChatAnthropic(**kwargs)


def _build_ollama(provider: UserLLMProvider, model: str) -> BaseChatModel:
    """Собрать локальный клиент Ollama."""
    try:
        from langchain_ollama import ChatOllama  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:  # pragma: no cover - защита от неполной установки
        raise ProviderConfigError('Не установлен langchain-ollama.') from exc
    return ChatOllama(
        model=model,
        base_url=provider.base_url,
        client_kwargs={'timeout': _REQUEST_TIMEOUT},
    )


async def probe_user_provider(  # noqa: PLR0911 - у каждого класса отказа свой исход
    provider: UserLLMProvider,
    *,
    api_key: str,
) -> tuple[bool | None, str]:
    """Проверить ключ и доступность, не тратя токены на генерацию.

    Returns:
        `(True, ...)` — провайдер ответил; `(False, ...)` — отказ;
        `(None, ...)` — проверка невозможна без платного запроса.
    """
    if provider.compatibility is LLMCompatibility.OLLAMA:
        return await _probe_ollama(provider)
    key = api_key.strip()
    if not key:
        return False, 'Ключ не задан.'
    headers = {'Authorization': f'Bearer {key}'}
    path = '/models'
    if provider.compatibility is LLMCompatibility.ANTHROPIC:
        headers = {'x-api-key': key, 'anthropic-version': '2023-06-01'}
    try:
        async with httpx.AsyncClient(
            base_url=provider.base_url,
            timeout=_PROBE_TIMEOUT,
            headers=headers,
            trust_env=False,
        ) as client:
            response = await client.get(path)
    except httpx.HTTPError as exc:
        return False, f'Провайдер недоступен: {type(exc).__name__}.'
    if response.status_code in {401, 403}:
        return False, 'Ключ отклонён провайдером.'
    if response.status_code == _HTTP_NOT_FOUND:
        return None, 'Список моделей недоступен; ключ не проверен.'
    if response.status_code >= _HTTP_ERROR:
        return False, f'Провайдер вернул HTTP {response.status_code}.'
    return True, 'Провайдер ответил.'


async def _probe_ollama(provider: UserLLMProvider) -> tuple[bool | None, str]:
    """Проверить локальный Ollama через `/api/tags`."""
    try:
        async with httpx.AsyncClient(base_url=provider.base_url, timeout=_PROBE_TIMEOUT, trust_env=False) as client:
            response = await client.get('/api/tags')
    except httpx.HTTPError as exc:
        return False, f'Локальный сервис недоступен: {type(exc).__name__}.'
    if response.status_code >= _HTTP_ERROR:
        return False, f'Локальный сервис вернул HTTP {response.status_code}.'
    return True, 'Локальный сервис ответил.'


class UserLLMProbe:
    """Адаптер `UserLLMProbePort` поверх дешёвой HTTP-проверки."""

    async def probe(self, provider: UserLLMProvider, *, api_key: str) -> tuple[bool | None, str]:
        """Проверить провайдера без генерации токенов."""
        return await probe_user_provider(provider, api_key=api_key)
