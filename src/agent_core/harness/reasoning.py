"""Middleware per-run reasoning effort.

`AgentHandle` кладёт выбранный пользователем уровень в
`RunnableConfig.configurable['reasoning']`. Middleware читает его и добавляет
провайдер-специфичный аргумент в `ModelRequest.model_settings`:

* Ollama — `reasoning` (bool/level);
* OpenAI, DeepSeek, Mistral — `reasoning_effort`.

Серверно разрешённая capability может прийти в
`configurable['model_reasoning_capability']`; она приоритетнее статического
каталога, но только для своей модели. `auto` и неизвестная модель не меняют
запрос: статический `[models.*]` остаётся источником истины. Для OpenAI Chat
Completions с tools `reasoning_effort` не отправляется: провайдер запрещает
такую комбинацию.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse

from src.agent_core.models.capabilities import ReasoningCapability, static_capability
from src.agent_core.models.identity import get_model_identifier, get_model_provider
from src.agent_core.models.settings import LLMConfig, llm_config
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ExtendedModelResponse
    from langchain_core.language_models import BaseChatModel

_log = get_logger(__name__)

#: Ключ `RunnableConfig.configurable` с серверно разрешённой capability модели.
MODEL_REASONING_CAPABILITY_KEY = 'model_reasoning_capability'

#: Уровень, означающий «не переопределять профиль».
AUTO_REASONING = 'auto'

#: Ожидаемая длина пары `(min, max)` в `budget`.
_BUDGET_LEN = 2


def serialize_reasoning_capability(
    capability: ReasoningCapability | None,
    *,
    model: str = '',
) -> dict[str, Any] | None:
    """Преобразовать capability в plain-dict для `RunnableConfig.configurable`."""
    if capability is None:
        return None
    payload: dict[str, Any] = {
        'supported': bool(capability.supported),
        'levels': list(capability.levels),
        'reasoning_known': bool(capability.reasoning_known),
    }
    if model.strip():
        payload['model'] = model.strip()
    if capability.default is not None:
        payload['default'] = capability.default
    if capability.toggle:
        payload['toggle'] = True
    if capability.budget is not None:
        payload['budget'] = list(capability.budget)
    return payload


def deserialize_reasoning_capability(value: Any) -> ReasoningCapability | None:
    """Разобрать capability из configurable; некорректное значение — `None`."""
    if isinstance(value, ReasoningCapability):
        return value
    if isinstance(value, Mapping):
        if not value or ('supported' not in value and 'levels' not in value):
            return None
        raw_levels = value.get('levels')
        levels = (
            tuple(str(level) for level in raw_levels if isinstance(level, str) and level.strip())
            if isinstance(raw_levels, Sequence) and not isinstance(raw_levels, str | bytes)
            else ()
        )
        raw_supported = value.get('supported')
        supported = raw_supported if isinstance(raw_supported, bool) else bool(levels)
        raw_known = value.get('reasoning_known')
        reasoning_known = raw_known if isinstance(raw_known, bool) else True
        raw_default = value.get('default')
        default = raw_default.strip() if isinstance(raw_default, str) and raw_default.strip() else None
        return ReasoningCapability(
            supported=supported,
            levels=levels,
            default=default,
            toggle=bool(value.get('toggle', False)),
            budget=_budget_from_payload(value.get('budget')),
            source='manual',
            source_ref='runtime_configurable',
            reasoning_known=reasoning_known,
        )
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        levels = tuple(str(level) for level in value if isinstance(level, str) and level.strip())
        if not levels:
            return None
        return ReasoningCapability(
            supported=True,
            levels=levels,
            source='manual',
            source_ref='runtime_configurable',
        )
    return None


def _budget_from_payload(raw: Any) -> tuple[int, int] | None:
    """Разобрать пару `(min, max)` бюджета reasoning, если она валидна."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes) or len(raw) != _BUDGET_LEN:
        return None
    low, high = raw
    if isinstance(low, int) and not isinstance(low, bool) and isinstance(high, int) and not isinstance(high, bool):
        return low, high
    return None


class ReasoningEffortMiddleware(AgentMiddleware[Any, Any, Any]):
    """Применить выбранный на запуск reasoning, если он поддержан моделью."""

    def __init__(
        self,
        *,
        config: LLMConfig | None = None,
        provider_hint: str | None = None,
        level_provider: Callable[[], str] | None = None,
        capability_provider: Callable[[], ReasoningCapability | None] | None = None,
    ) -> None:
        """Собрать middleware.

        Args:
            config: LLM-конфиг для manual override; при `None` — `llm_config()`.
            provider_hint: Имя профиля primary-провайдера для точного manual lookup.
            level_provider: Источник уровня; по умолчанию `RunnableConfig.configurable`.
            capability_provider: Источник runtime capability; по умолчанию
                `configurable['model_reasoning_capability']` с fallback на статику.
        """
        super().__init__()
        self._config = config or llm_config()
        self._provider_hint = provider_hint
        self._level_provider = level_provider or _current_reasoning
        self._capability_provider = capability_provider
        self._warned: set[tuple[str, str]] = set()

    def _prepare(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Добавить reasoning-настройки, если это безопасно."""
        level = self._requested_level(request)
        if not level or level == AUTO_REASONING:
            return request

        model_id = _model_name(request.model)
        capability = self._resolve_capability(request.model)
        reason = _skip_reason(capability, level, request)
        if reason is not None:
            self._warn_once(model_id, level, reason)
            return request

        settings = _reasoning_settings(request.model, level)
        if not settings:
            self._warn_once(model_id, level, 'provider_mapping_missing')
            return request
        return request.override(model_settings={**request.model_settings, **settings})

    def _requested_level(self, request: ModelRequest[Any]) -> str:
        """Выбрать уровень: gearshift передачи важнее run-level `reasoning`."""
        state = request.state if isinstance(request.state, Mapping) else {}
        override: object = state.get('gearshift_effort')
        if isinstance(override, str):
            normalized = str(override).strip().lower()
            if normalized:
                return str(normalized)
        return str(self._level_provider() or '').strip().lower()

    def _resolve_capability(self, model: BaseChatModel) -> ReasoningCapability | None:
        """Взять capability из запуска, иначе из статического каталога."""
        runtime = self._capability_provider() if self._capability_provider is not None else _runtime_capability(model)
        if runtime is not None:
            return runtime
        return static_capability(self._config, model, provider_hint=self._provider_hint)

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
    if capability is None or not capability.reasoning_known:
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
    provider = get_model_provider(model)
    return bool(provider == 'openai' and not bool(getattr(model, 'use_responses_api', False)))


def _model_name(model: BaseChatModel) -> str:
    """Имя модели для лога и capability lookup."""
    return get_model_identifier(model) or type(model).__name__


def _runtime_capability(model: BaseChatModel) -> ReasoningCapability | None:
    """Прочитать серверную capability только для её модели."""
    payload = _current_configurable().get(MODEL_REASONING_CAPABILITY_KEY)
    if payload is None:
        return None
    if isinstance(payload, Mapping):
        payload_model = payload.get('model')
        current = get_model_identifier(model)
        if isinstance(payload_model, str) and payload_model.strip() and current and payload_model.strip() != current:
            _log.debug(
                'capability другой модели не применена',
                extra={'model': current, 'payload_model': payload_model.strip()},
            )
            return None
    return deserialize_reasoning_capability(payload)


def _current_configurable() -> dict[str, Any]:
    """Прочитать `RunnableConfig.configurable` текущего вызова."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути вызова

        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа middleware работает без override
        return {}
    configurable = config.get('configurable') if isinstance(config, dict) else None
    return dict(configurable) if isinstance(configurable, dict) else {}


def _current_reasoning() -> str:
    """Прочитать уровень из `RunnableConfig.configurable`."""
    return str(_current_configurable().get('reasoning') or '').strip().lower()


__all__ = [
    'AUTO_REASONING',
    'MODEL_REASONING_CAPABILITY_KEY',
    'ReasoningEffortMiddleware',
    'deserialize_reasoning_capability',
    'serialize_reasoning_capability',
]
