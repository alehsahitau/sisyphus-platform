"""Middleware per-run reasoning effort.

`AgentHandle` кладёт выбранный пользователем уровень в
`RunnableConfig.configurable['reasoning']`. Middleware читает его и добавляет
провайдер-специфичный аргумент в `ModelRequest.model_settings`:

* Ollama — `reasoning` (bool/level);
* OpenAI, DeepSeek, Mistral — `reasoning_effort`.

Решение применяется только если capability известна и уровень поддержан.
`auto` и неизвестная модель не меняют запрос: статический `[models.*]`
остаётся источником истины. Для OpenAI Chat Completions с tools
`reasoning_effort` не отправляется: провайдер запрещает такую комбинацию.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse

from src.agent_core.models.capabilities import ReasoningCapability, static_capability
from src.agent_core.models.settings import LLMConfig, llm_config
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ExtendedModelResponse
    from langchain_core.language_models import BaseChatModel

_log = get_logger(__name__)

#: Уровень, означающий «не переопределять профиль».
AUTO_REASONING = 'auto'


class ReasoningEffortMiddleware(AgentMiddleware[Any, Any, Any]):
    """Применить выбранный на запуск reasoning, если он поддержан моделью."""

    def __init__(
        self,
        *,
        config: LLMConfig | None = None,
        provider_hint: str | None = None,
        level_provider: Callable[[], str] | None = None,
    ) -> None:
        """Собрать middleware.

        Args:
            config: LLM-конфиг для manual override; при `None` — `llm_config()`.
            provider_hint: Имя профиля primary-провайдера для точного manual lookup.
            level_provider: Источник уровня; по умолчанию `RunnableConfig.configurable`.
        """
        super().__init__()
        self._config = config or llm_config()
        self._provider_hint = provider_hint
        self._level_provider = level_provider or _current_reasoning
        self._warned: set[tuple[str, str]] = set()

    def _prepare(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Добавить reasoning-настройки, если это безопасно."""
        level = (self._level_provider() or '').strip().lower()
        if not level or level == AUTO_REASONING:
            return request

        model_id = _model_name(request.model)
        capability = static_capability(self._config, request.model, provider_hint=self._provider_hint)
        reason = _skip_reason(capability, level, request)
        if reason is not None:
            self._warn_once(model_id, level, reason)
            return request

        settings = _reasoning_settings(request.model, level)
        if not settings:
            self._warn_once(model_id, level, 'provider_mapping_missing')
            return request
        return request.override(model_settings={**request.model_settings, **settings})

    def _warn_once(self, model: str, level: str, reason: str) -> None:
        """Не повторять один и тот же отказ на каждом ходе."""
        key = (model, f'{level}:{reason}')
        if key in self._warned:
            return
        self._warned.add(key)
        _log.warning(
            'reasoning не применён к модели',
            extra={'model': model, 'reasoning': level, 'reason': reason},
        )

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        """Синхронный путь."""
        return handler(self._prepare(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        """Асинхронный путь."""
        return await handler(self._prepare(request))


def _skip_reason(
    capability: ReasoningCapability | None,
    level: str,
    request: ModelRequest[Any],
) -> str | None:
    """Вернуть причину, по которой reasoning нельзя применять."""
    if capability is None:
        # Ollama игнорирует неизвестное имя уровня и использует default модели;
        # 400 за это не приходит, поэтому локальный выбор можно не блокировать.
        if _is_ollama(request.model):
            return None
        return 'capability_unknown'
    if not capability.supported:
        return 'capability_unsupported'
    if capability.levels and level not in capability.levels:
        return 'level_unsupported'
    if request.tools and _is_openai_chat_completions(request.model):
        return 'openai_chat_completions_with_tools'
    return None


def _reasoning_settings(model: BaseChatModel, level: str) -> dict[str, Any]:
    """Сопоставить уровень с полем конкретного SDK."""
    if _is_ollama(model):
        return {'reasoning': level}
    if getattr(model, 'reasoning_effort', None) is not None or hasattr(model, 'reasoning_effort'):
        return {'reasoning_effort': level}
    return {}


def _is_ollama(model: BaseChatModel) -> bool:
    """Определить `ChatOllama` без жёсткой зависимости на импорт."""
    try:
        from langchain_ollama import ChatOllama  # noqa: PLC0415 - опциональная интеграция
    except ImportError:
        _log.debug('langchain_ollama недоступен', extra={'error_type': 'ImportError'})
        return False
    return isinstance(model, ChatOllama)


def _is_openai_chat_completions(model: BaseChatModel) -> bool:
    """Определить OpenAI Chat Completions (не Responses API)."""
    getter = getattr(model, '_get_ls_params', None)
    params = getter() if callable(getter) else {}
    provider = params.get('ls_provider') if isinstance(params, dict) else None
    return bool(provider == 'openai' and not bool(getattr(model, 'use_responses_api', False)))


def _model_name(model: BaseChatModel) -> str:
    """Имя модели для лога и capability lookup."""
    from src.agent_core.models.capabilities import model_identifier  # noqa: PLC0415 - разрыв цикла harness → models

    return model_identifier(model)


def _current_reasoning() -> str:
    """Прочитать уровень из `RunnableConfig.configurable`."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути вызова
    except Exception:  # noqa: BLE001 - вне графа middleware работает без override
        return ''
    config = get_config()
    configurable = config.get('configurable') if isinstance(config, dict) else None
    data = configurable if isinstance(configurable, dict) else {}
    return str(data.get('reasoning') or '').strip().lower()
