"""Prompt caching для поддерживаемых провайдеров без сетевых вызовов.

Middleware работает только со стабильным префиксом запроса (системный промпт и
описания инструментов): Anthropic получает ephemeral-breakpoint на system/tools,
OpenAI-совместимые модели — детерминированный `prompt_cache_key` в
`model_settings`, остальные провайдеры остаются без изменений.

Имя класса совпадает со слотом встроенного `AnthropicPromptCachingMiddleware`
deepagents: встроенный слой добавляет `cache_control` в `model_settings` и тем
самым помечает хвост истории сообщений, поэтому политика по умолчанию заменяет
его по `.name`. Пользовательская история и память кэшируются только при явном
`prompt_cache_user_prefix_enabled=True` в per-user запуске.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from langchain.agents.middleware.types import AgentMiddleware, TracePolicy, omit_payload
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from src.agent_core.models.identity import get_model_identifier, get_model_provider
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.messages import SystemMessage

type PromptCacheMode = Literal['auto', 'off', 'anthropic_ephemeral', 'openai_cache_key']
type PromptCacheTtl = Literal['5m', '1h']
type ContextValuesProvider = Callable[[], Mapping[str, Any]]
type SettingsResolver = Callable[[Any], 'PromptCacheSettings']

_log = get_logger(__name__)

_ANTHROPIC_PROVIDERS = frozenset({'anthropic', 'claude'})
_OPENAI_PROVIDERS = frozenset({'openai', 'openai_compatible', 'azure_openai', 'azure-openai'})
_UNSUPPORTED_PROVIDERS = frozenset(
    {
        'ollama',
        'mistral',
        'mistralai',
        'deepseek',
        'google',
        'google_genai',
        'vertexai',
        'bedrock',
        'cohere',
        'groq',
        'together',
        'fireworks',
    }
)
#: Минимальные образцы идентификаторов OpenAI Chat Completions для auto-режима.
_OPENAI_MODEL_TOKENS = ('gpt-', 'chatgpt', 'o1-', 'o3-', 'o4-', 'o1:', 'o3:', 'o4:', 'gpt_oss')


class PromptCacheFamily(StrEnum):
    """Семейство протокола модели для выбора стратегии prompt caching."""

    ANTHROPIC = 'anthropic'
    OPENAI = 'openai'
    UNSUPPORTED = 'unsupported'


@dataclass(frozen=True, slots=True)
class PromptCacheSettings:
    """Настройки prompt caching из harness-секции выбранной модели.

    Attributes:
        mode: `auto` выбирает стратегию по семейству модели; `off` выключает слой;
            явные `anthropic_ephemeral`/`openai_cache_key` применяются только к
            соответствующему поддерживаемому семейству.
        ttl: TTL ephemeral-кэша Anthropic (`5m`/`1h`).
        min_tokens: Минимальный приблизительный размер стабильного префикса.
        user_prefix_enabled: Opt-in cache-breakpoint на пользовательской истории.
    """

    mode: PromptCacheMode = 'auto'
    ttl: PromptCacheTtl = '5m'
    min_tokens: int = 1024
    user_prefix_enabled: bool = False


class PromptCacheMiddleware(AgentMiddleware[Any, Any, Any]):
    """Применять политику prompt caching к запросу модели по `.name` слота deepagents.

    `.name` равен `AnthropicPromptCachingMiddleware`: `create_deep_agent` заменяет
    встроенный слой по совпадению имени, поэтому встроенный `cache_control` в
    `model_settings` (хвост истории) больше не добавляется. Настройки берутся
    через инъекцию (обычно по harness-секции фактической модели); ошибка
    определения модели или построения запроса оставляет запрос без изменений.
    """

    name = 'AnthropicPromptCachingMiddleware'
    trace_policy = TracePolicy(process_inputs=omit_payload)

    def __init__(
        self,
        *,
        settings: PromptCacheSettings | SettingsResolver | None = None,
        context_provider: ContextValuesProvider | None = None,
    ) -> None:
        """Создать middleware с настройками по умолчанию либо резолвером по модели.

        Args:
            settings: Статические настройки или функция `model -> PromptCacheSettings`.
            context_provider: Поставщик `configurable` запуска; по умолчанию
                читает `get_config()['configurable']` LangGraph.
        """
        super().__init__()
        self._settings = settings if settings is not None else PromptCacheSettings()
        self._context_provider = context_provider or _runtime_configurable

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        """Применить prompt caching перед синхронным вызовом модели."""
        return handler(self._apply_safely(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        """Применить prompt caching перед асинхронным вызовом модели."""
        return await handler(self._apply_safely(request))

    def _apply_safely(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Подготовить копию запроса; любой сбой оставляет исходный запрос."""
        try:
            return self._apply(request)
        except Exception as exc:  # noqa: BLE001 - кэширование не должно ронять вызов модели
            _log.warning(
                'prompt caching не применён: ошибка подготовки запроса',
                extra={'error_type': type(exc).__name__},
            )
            return request

    def _apply(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Выбрать стратегию по семейству модели и вернуть новый запрос."""
        family = resolve_prompt_cache_family(request.model)
        settings = self._settings_for(request.model)
        strategy = resolve_prompt_cache_strategy(settings.mode, family)
        if strategy is None:
            return request
        if strategy == 'anthropic_ephemeral':
            return self._apply_anthropic(request, settings)
        return self._apply_openai(request, settings)

    def _settings_for(self, model: Any) -> PromptCacheSettings:
        """Вернуть настройки для модели из резолвера либо статического значения."""
        raw = self._settings(model) if callable(self._settings) else self._settings
        if isinstance(raw, PromptCacheSettings):
            return raw
        raise TypeError(f'ожидались PromptCacheSettings, получено {type(raw).__name__}')

    def _apply_anthropic(self, request: ModelRequest[Any], settings: PromptCacheSettings) -> ModelRequest[Any]:
        """Пометить стабильный system+tools ephemeral-breakpoint'ом Anthropic."""
        stable_tokens = _stable_prefix_tokens(request.system_message, request.tools)
        if stable_tokens < max(1, settings.min_tokens):
            return request
        cache_control = {'type': 'ephemeral', 'ttl': settings.ttl}
        overrides: dict[str, Any] = {}
        if request.system_message is not None:
            system_message = _tag_system_message(request.system_message, cache_control)
            if system_message is not request.system_message:
                overrides['system_message'] = system_message
        if request.tools:
            tools = _tag_tools(request.tools, cache_control)
            if tools is not request.tools:
                overrides['tools'] = tools
        if settings.user_prefix_enabled and self._is_per_user_run():
            messages = _tag_user_prefix_boundary(request.messages, cache_control)
            if messages is not request.messages:
                overrides['messages'] = messages
        if not overrides:
            return request
        return request.override(**overrides)

    def _apply_openai(self, request: ModelRequest[Any], settings: PromptCacheSettings) -> ModelRequest[Any]:
        """Добавить стабильный `prompt_cache_key` без перезаписи существующего."""
        stable_tokens = _stable_prefix_tokens(request.system_message, request.tools)
        if stable_tokens < max(1, settings.min_tokens):
            return request
        model_settings = request.model_settings or {}
        if 'prompt_cache_key' in model_settings or _model_has_prompt_cache_key(request.model):
            return request
        context = self._context_values()
        user_id = _clean_identifier(context.get('user_id'))
        thread_id = _clean_identifier(context.get('thread_id'))
        if not user_id or not thread_id:
            return request
        prefix_fingerprint = _prefix_fingerprint(request)
        key = hashlib.sha256(f'{user_id}:{thread_id}:{prefix_fingerprint}'.encode()).hexdigest()[:32]
        return request.override(model_settings={**model_settings, 'prompt_cache_key': key})

    def _context_values(self) -> Mapping[str, Any]:
        """Вернуть безопасный снимок `configurable` без исключений наружу."""
        try:
            values = self._context_provider()
        except Exception as exc:  # noqa: BLE001 - недоступный контекст не должен менять запрос
            _log.debug('prompt caching: контекст запуска недоступен', extra={'error_type': type(exc).__name__})
            return {}
        return values if isinstance(values, Mapping) else {}

    def _is_per_user_run(self) -> bool:
        """Проверить, что run привязан к пользователю (opt-in истории)."""
        return bool(_clean_identifier(self._context_values().get('user_id')))


def resolve_prompt_cache_family(model: Any) -> PromptCacheFamily:
    """Определить семейство модели по `BaseChatModel` без сети и импорта SDK."""
    provider = _safe_lower(get_model_provider(model))
    model_id = _safe_lower(get_model_identifier(model))
    llm_type = _safe_lower(_safe_attr(model, '_llm_type'))
    cls = type(model)
    class_name = cls.__name__.lower()
    module_name = cls.__module__.lower()

    if (
        provider in _ANTHROPIC_PROVIDERS
        or 'anthropic' in llm_type
        or 'anthropic' in class_name
        or 'anthropic' in module_name
    ):
        return PromptCacheFamily.ANTHROPIC
    if (
        provider in _OPENAI_PROVIDERS
        or llm_type.startswith('openai')
        or 'openai' in class_name
        or module_name.startswith('langchain_openai.')
    ):
        return PromptCacheFamily.OPENAI
    if provider in _UNSUPPORTED_PROVIDERS or any(
        token in llm_type for token in ('ollama', 'mistral', 'deepseek', 'bedrock', 'google')
    ):
        return PromptCacheFamily.UNSUPPORTED
    if 'claude' in model_id or 'anthropic' in model_id:
        return PromptCacheFamily.ANTHROPIC
    if any(token in model_id for token in _OPENAI_MODEL_TOKENS):
        return PromptCacheFamily.OPENAI
    return PromptCacheFamily.UNSUPPORTED


def resolve_prompt_cache_strategy(  # noqa: PLR0911 - явная таблица режимов
    mode: PromptCacheMode,
    family: PromptCacheFamily,
) -> Literal['anthropic_ephemeral', 'openai_cache_key'] | None:
    """Сопоставить режим конфигурации и семейство модели со стратегией или `None`."""
    if mode == 'off':
        return None
    if mode == 'auto':
        if family is PromptCacheFamily.ANTHROPIC:
            return 'anthropic_ephemeral'
        if family is PromptCacheFamily.OPENAI:
            return 'openai_cache_key'
        return None
    if mode == 'anthropic_ephemeral' and family is PromptCacheFamily.ANTHROPIC:
        return 'anthropic_ephemeral'
    if mode == 'openai_cache_key' and family is PromptCacheFamily.OPENAI:
        return 'openai_cache_key'
    return None


def _tag_system_message(  # noqa: PLR0911 - явные ветки строкового и блочного содержимого
    system_message: SystemMessage,
    cache_control: Mapping[str, str],
) -> SystemMessage:
    """Вернуть копию system-сообщения с `cache_control` на последнем текстовом блоке."""
    content = system_message.content
    if isinstance(content, str):
        if not content.strip():
            return system_message
        return system_message.model_copy(
            update={
                'content': [{'type': 'text', 'text': content, 'cache_control': dict(cache_control)}],
            }
        )
    if not isinstance(content, list) or not content:
        return system_message
    for index in range(len(content) - 1, -1, -1):
        block = content[index]
        if isinstance(block, str):
            if not block.strip():
                continue
            new_content = [*content]
            new_content[index] = {'type': 'text', 'text': block, 'cache_control': dict(cache_control)}
            return system_message.model_copy(update={'content': new_content})
        if isinstance(block, Mapping) and block.get('type') == 'text':
            text = block.get('text')
            if not isinstance(text, str) or not text.strip():
                continue
            if 'cache_control' in block:
                return system_message
            new_content = [*content]
            new_content[index] = {**block, 'cache_control': dict(cache_control)}
            return system_message.model_copy(update={'content': new_content})
    return system_message


def _tag_tools(tools: list[Any], cache_control: Mapping[str, str]) -> list[Any]:
    """Пометить последнее определение инструмента, не ломая чужие форматы.

    `BaseTool` получает поле через `extras` (его читает `langchain_anthropic`);
    Anthropic-словарь (`name`/`description`/`input_schema`) — копией с
    `cache_control`. Словари OpenAI-формата и прочие объекты не изменяются.
    """
    if not tools:
        return tools
    last = tools[-1]
    if isinstance(last, BaseTool):
        extras = dict(getattr(last, 'extras', None) or {})
        if 'cache_control' in extras:
            return tools
        tagged = last.model_copy(update={'extras': {**extras, 'cache_control': dict(cache_control)}})
        return [*tools[:-1], tagged]
    if isinstance(last, Mapping) and all(key in last for key in ('name', 'description', 'input_schema')):
        if 'cache_control' in last:
            return tools
        tagged_dict = {**last, 'cache_control': dict(cache_control)}
        return [*tools[:-1], tagged_dict]
    return tools


def _tag_user_prefix_boundary(
    messages: list[Any],
    cache_control: Mapping[str, str],
) -> list[Any]:
    """Opt-in: пометить последний завершённый AI-блок как границу стабильного префикса.

    `HumanMessage` (в том числе с `memory_context` и вложениями) не помечается никогда.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        message_type = str(getattr(message, 'type', '') or '')
        if message_type != 'ai':
            continue
        content = getattr(message, 'content', None)
        if isinstance(content, str):
            if not content.strip() or getattr(message, 'tool_calls', None):
                continue
            new_content: list[Any] = [{'type': 'text', 'text': content, 'cache_control': dict(cache_control)}]
        elif isinstance(content, list) and content:
            new_content = list(content)
            tagged = False
            for block_index in range(len(new_content) - 1, -1, -1):
                block = new_content[block_index]
                if isinstance(block, Mapping) and block.get('type') == 'text' and str(block.get('text', '')).strip():
                    if 'cache_control' in block:
                        return messages
                    new_content[block_index] = {**block, 'cache_control': dict(cache_control)}
                    tagged = True
                    break
            if not tagged:
                continue
        else:
            continue
        updated = list(messages)
        updated[index] = message.model_copy(update={'content': new_content})
        return updated
    return messages


def _stable_prefix_tokens(system_message: SystemMessage | None, tools: list[Any] | None) -> int:
    """Приблизительно оценить токены стабильного префикса system+tools."""
    messages = [system_message] if system_message is not None else []
    tool_list = list(tools) if tools else None
    try:
        return int(count_tokens_approximately(messages, tools=tool_list))
    except Exception:  # noqa: BLE001 - неизвестный формат тула не должен ломать подсчёт
        text = str(getattr(system_message, 'content', '') or '')
        tool_text = json.dumps([_tool_fingerprint(tool) for tool in (tool_list or [])], default=str)
        return max(0, (len(text) + len(tool_text)) // 4)


def _prefix_fingerprint(request: ModelRequest[Any]) -> str:
    """Посчитать детерминированный отпечаток только стабильного system+tools."""
    system_text = _system_fingerprint(request.system_message)
    tool_fingerprints = [_tool_fingerprint(tool) for tool in (request.tools or [])]
    payload = {'system': system_text, 'tools': tool_fingerprints}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _system_fingerprint(system_message: SystemMessage | None) -> str:
    """Нормализовать содержимое system-сообщения без cache-полей."""
    if system_message is None:
        return ''
    content = system_message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        blocks: list[Any] = []
        for block in content:
            if isinstance(block, Mapping):
                blocks.append({str(key): value for key, value in block.items() if str(key) != 'cache_control'})
            else:
                blocks.append(block)
        return json.dumps(blocks, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=str)
    return str(content)


def _tool_fingerprint(tool: Any) -> Any:
    """Нормализовать определение инструмента для отпечатка без cache-полей."""
    if isinstance(tool, BaseTool):
        args_schema = getattr(tool, 'args_schema', None)
        schema: Any = None
        if (isinstance(args_schema, type) and issubclass(args_schema, BaseModel)) or isinstance(args_schema, BaseModel):
            schema = args_schema.model_json_schema()
        elif isinstance(args_schema, Mapping):
            schema = dict(args_schema)
        extras = getattr(tool, 'extras', None)
        stable_extras = (
            {
                str(key): value
                for key, value in extras.items()
                if str(key) not in {'cache_control', 'provider_tool_definition'}
            }
            if isinstance(extras, Mapping)
            else {}
        )
        return {
            'name': str(getattr(tool, 'name', '') or ''),
            'description': str(getattr(tool, 'description', '') or ''),
            'schema': schema,
            'extras': stable_extras,
        }
    if isinstance(tool, Mapping):
        return {str(key): value for key, value in tool.items() if str(key) != 'cache_control'}
    return {'name': str(getattr(tool, '__name__', None) or type(tool).__name__)}


def _model_has_prompt_cache_key(model: Any) -> bool:
    """Проверить, что ключ кэша уже задан на уровне модели."""
    model_kwargs = getattr(model, 'model_kwargs', None)
    if isinstance(model_kwargs, Mapping) and 'prompt_cache_key' in model_kwargs:
        return True
    extra_body = getattr(model, 'extra_body', None)
    return isinstance(extra_body, Mapping) and 'prompt_cache_key' in extra_body


def _runtime_configurable() -> Mapping[str, Any]:
    """Вернуть `configurable` активного графа LangGraph; вне графа — пусто."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути вызова модели
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) запуска нет
        return {}
    try:
        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) запуска нет
        return {}
    if not isinstance(config, Mapping):
        return {}
    configurable = config.get('configurable')
    return configurable if isinstance(configurable, Mapping) else {}


def _clean_identifier(value: object) -> str | None:
    """Вернуть обрезанный непустой идентификатор либо `None`."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned


def _safe_attr(model: Any, name: str) -> str:
    """Прочитать строковый атрибут модели, не выпуская ошибку свойства наружу."""
    try:
        value = getattr(model, name, '')
    except Exception:  # noqa: BLE001 - свойство нестандартной модели не должно ронять запрос
        return ''
    return value if isinstance(value, str) else ''


def _safe_lower(value: str | None) -> str:
    """Привести строку к нижнему регистру без пробелов; `None` — пустая строка."""
    return (value or '').strip().lower()


__all__ = [
    'PromptCacheFamily',
    'PromptCacheMiddleware',
    'PromptCacheMode',
    'PromptCacheSettings',
    'PromptCacheTtl',
    'resolve_prompt_cache_family',
    'resolve_prompt_cache_strategy',
]
