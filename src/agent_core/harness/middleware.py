"""Провайдер-специфичные middleware для `HarnessProfile`.

Модуль реализует два ключевых runtime-адаптера, подключаемых через
`HarnessProfile.extra_middleware` в `create_deep_agent`:

    * `ToolSchemaSanitizerMiddleware` — адаптирует набор инструментов и их
      JSON Schema перед отправкой в модель:
        - для `Mistral` / `DeepSeek`: рекурсивно приводит JSON Schema аргументов
          к строгому виду Draft-07 с `additionalProperties: false` через
          неразрушающий `model_copy(update={'args_schema': ...})`;
        - для `Codestral` (`supports_tool_calling=False`): вырезает инструменты
          либо поднимает `HarnessCompatibilityError`, если переданы прикладные
          инструменты в строгом режиме;
        - для `Qwen3` (`forbid_react_stopwords=True`): удаляет опасные ReAct
          стоп-слова (`Observation:`, `Final Answer:`) из `model_settings['stop']`,
          чтобы стоп-слово внутри `<think>...</think>` не оборвало генерацию.
    * `ReasoningProtocolMiddleware` — нормализует выходные сообщения модели:
        - для `Qwen3` и self-hosted `DeepSeek-R1` (`strip_think_tags=True`):
          извлекает блоки `<think>...</think>` и `<thinking>...</thinking>` из
          `AIMessage.content`, маскирует PII и переносит их в
          `additional_kwargs['reasoning_content']`;
        - для `DeepSeek-R1`, `Kimi K2`, `OpenAI` (`preserve_reasoning_content=True`):
          сохраняет и нормализует `reasoning_content` между шагами tool-calling.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, cast

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from src.agent_core.harness.errors import HarnessCompatibilityError
from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ExtendedModelResponse

_log = get_logger(__name__)

#: Встроенные служебные инструменты `deepagents` и `langchain`, которые не считаются пользовательскими.
_SCAFFOLDING_TOOL_NAMES: frozenset[str] = frozenset(
    {
        'ls',
        'read_file',
        'write_file',
        'edit_file',
        'delete',
        'glob',
        'grep',
        'execute',
        'task',
        'think',
        'write_todos',
    }
)

#: Стоп-слова текстового ReAct-шаблона, запрещённые для Qwen3 / DeepSeek-R1 в thinking-режиме.
_REACT_STOPWORDS: frozenset[str] = frozenset(
    {
        'observation:',
        'observation',
        '\nobservation:',
        '\nobservation',
        'final answer:',
    }
)

#: Регулярное выражение для извлечения блоков `<think>...</think>` и `<thinking>...</thinking>`.
_THINK_TAG_RE: re.Pattern[str] = re.compile(
    r'<(?:think|thinking)>\s*(.*?)\s*</(?:think|thinking)>',
    flags=re.DOTALL | re.IGNORECASE,
)


def enforce_strict_draft07_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Рекурсивно привести JSON Schema к строгому Draft-07 (`additionalProperties: false`).

    Args:
        schema: Исходный словарь JSON Schema.

    Returns:
        Новая копия словаря схемы с `additionalProperties: false` на всех объектах.
    """
    result: dict[str, Any] = {}
    for key, val in schema.items():
        if key == '$schema':
            continue
        if key in ('properties', '$defs', 'definitions') and isinstance(val, dict):
            result[key] = {
                prop_name: enforce_strict_draft07_schema(prop_schema) if isinstance(prop_schema, dict) else prop_schema
                for prop_name, prop_schema in val.items()
            }
        elif key == 'items' and isinstance(val, dict):
            result[key] = enforce_strict_draft07_schema(val)
        elif key in ('anyOf', 'oneOf', 'allOf', 'prefixItems') and isinstance(val, list):
            result[key] = [enforce_strict_draft07_schema(item) if isinstance(item, dict) else item for item in val]
        else:
            result[key] = val

    is_object = result.get('type') == 'object' or 'properties' in result
    if is_object:
        result.setdefault('type', 'object')
        result['additionalProperties'] = False
        result.setdefault('properties', {})

    return result


def sanitize_tool_schema(tool: BaseTool | dict[str, Any]) -> BaseTool | dict[str, Any]:
    """Вернуть копию инструмента со строгой JSON Schema (`additionalProperties: false`).

    Оригинальный объект инструмента не мутируется, что гарантирует отсутствие
    побочных эффектов между параллельными агентами.

    Args:
        tool: Экземпляр `BaseTool` или словарь определения инструмента.

    Returns:
        Копия инструмента с нормализованной схемой аргументов.
    """
    if isinstance(tool, dict):
        copied = dict(tool)
        fn = copied.get('function')
        if isinstance(fn, dict):
            fn_copy = dict(fn)
            params = fn_copy.get('parameters')
            if isinstance(params, dict):
                fn_copy['parameters'] = enforce_strict_draft07_schema(params)
            copied['function'] = fn_copy
        elif isinstance(copied.get('parameters'), dict):
            copied['parameters'] = enforce_strict_draft07_schema(copied['parameters'])
        return copied

    if isinstance(tool, BaseTool):
        try:
            openai_def = convert_to_openai_tool(tool)
        except (TypeError, ValueError) as exc:
            _log.warning(
                'не удалось конвертировать схему инструмента в OpenAI format, оставлена исходная',
                extra={'tool': tool.name, 'error_type': type(exc).__name__},
            )
            return tool
        fn_block = openai_def.get('function') if isinstance(openai_def, dict) else None
        params = fn_block.get('parameters') if isinstance(fn_block, dict) else None
        if not isinstance(params, dict):
            return tool
        strict_params = enforce_strict_draft07_schema(params)
        return tool.model_copy(update={'args_schema': strict_params})

    return tool


def extract_think_tags(text: str) -> tuple[str, str]:
    """Вырезать XML-теги `<think>` / `<thinking>` из текста ответа модели.

    Args:
        text: Исходный текст `AIMessage.content`.

    Returns:
        Кортеж `(clean_content, extracted_reasoning)`.
    """
    matches: list[str] = _THINK_TAG_RE.findall(text)
    if not matches:
        return text, ''
    cleaned = _THINK_TAG_RE.sub('', text).strip()
    reasoning = '\n\n'.join(str(part).strip() for part in matches if str(part).strip())
    return cleaned, reasoning


def _get_tool_name(tool: BaseTool | dict[str, Any]) -> str:
    """Получить имя инструмента."""
    if isinstance(tool, BaseTool):
        return tool.name
    if isinstance(tool, dict):
        fn = tool.get('function')
        if isinstance(fn, dict) and isinstance(fn.get('name'), str):
            return str(fn['name'])
        return str(tool.get('name', ''))
    return str(getattr(tool, 'name', ''))


class ToolSchemaSanitizerMiddleware(AgentMiddleware[Any, Any, Any]):
    """Middleware для валидации возможностей tool-calling и нормализации JSON Schema.

    Attributes:
        supports_tool_calling: Поддерживает ли модель инструменты.
        strict_json_schema: Приводить ли схемы к Draft-07 с `additionalProperties: false`.
        forbid_react_stopwords: Удалять ли стоп-слова ReAct из `model_settings`.
        strict_rejection: Бросать ли `HarnessCompatibilityError`, если к модели без
            поддержки tool-calling привязаны пользовательские инструменты.
    """

    def __init__(
        self,
        *,
        supports_tool_calling: bool = True,
        strict_json_schema: bool = False,
        forbid_react_stopwords: bool = False,
        strict_rejection: bool = False,
    ) -> None:
        """Инициализировать `ToolSchemaSanitizerMiddleware`.

        Args:
            supports_tool_calling: Флаг поддержки tool-calling моделью.
            strict_json_schema: Включить ли строгую нормализацию JSON Schema.
            forbid_react_stopwords: Запретить ли ReAct стоп-слова в `model_settings`.
            strict_rejection: Поднимать ли исключение при передаче прикладных tools
                в модель с `supports_tool_calling=False`.
        """
        self.supports_tool_calling = supports_tool_calling
        self.strict_json_schema = strict_json_schema
        self.forbid_react_stopwords = forbid_react_stopwords
        self.strict_rejection = strict_rejection

    def _prepare_request(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        """Адаптировать `ModelRequest` под ограничения целевого провайдера."""
        overrides: dict[str, Any] = {}

        if self.forbid_react_stopwords and request.model_settings:
            stop_val = request.model_settings.get('stop')
            if isinstance(stop_val, list | tuple):
                cleaned_stop = [
                    token
                    for token in stop_val
                    if not (isinstance(token, str) and token.strip().lower() in _REACT_STOPWORDS)
                ]
                if len(cleaned_stop) != len(stop_val):
                    new_settings = dict(request.model_settings)
                    if cleaned_stop:
                        new_settings['stop'] = cleaned_stop
                    else:
                        new_settings.pop('stop', None)
                    overrides['model_settings'] = new_settings
                    _log.debug(
                        'удалены запрещённые ReAct стоп-слова из model_settings',
                        extra={'removed_count': len(stop_val) - len(cleaned_stop)},
                    )

        if not self.supports_tool_calling:
            if self.strict_rejection:
                domain_tools = [
                    _get_tool_name(t) for t in request.tools if _get_tool_name(t) not in _SCAFFOLDING_TOOL_NAMES
                ]
                if domain_tools:
                    _log.error(
                        'модель не поддерживает вызов инструментов, но переданы прикладные инструменты',
                        extra={'domain_tools': sorted(domain_tools)},
                    )
                    raise HarnessCompatibilityError(
                        f'Модель не поддерживает вызов инструментов (supports_tool_calling=False), '
                        f'но переданы прикладные инструменты: {sorted(domain_tools)}'
                    )
            if request.tools:
                _log.warning(
                    'модель не поддерживает tool-calling: инструменты исключены из запроса (graceful degradation)',
                    extra={'stripped_tools_count': len(request.tools)},
                )
                overrides['tools'] = []
                overrides['tool_choice'] = None
        elif self.strict_json_schema and request.tools:
            overrides['tools'] = [sanitize_tool_schema(tool) for tool in request.tools]
            _log.debug(
                'схемы инструментов приведены к строгому Draft-07',
                extra={'tools_count': len(request.tools)},
            )

        return request.override(**overrides) if overrides else request

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Синхронная адаптация `ModelRequest` перед вызовом модели."""
        return handler(self._prepare_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Асинхронная адаптация `ModelRequest` перед вызовом модели."""
        return await handler(self._prepare_request(request))


class ReasoningProtocolMiddleware(AgentMiddleware[Any, Any, Any]):
    """Middleware для очистки XML-тегов `<think>` и переноса `reasoning_content`.

    Attributes:
        strip_think_tags: Извлекать ли `<think>` / `<thinking>` из текста ответа.
        preserve_reasoning_content: Сохранять ли `reasoning_content` в `additional_kwargs`.
    """

    def __init__(
        self,
        *,
        strip_think_tags: bool = True,
        preserve_reasoning_content: bool = True,
    ) -> None:
        """Инициализировать `ReasoningProtocolMiddleware`.

        Args:
            strip_think_tags: Вырезать ли `<think>`/`<thinking>` из `AIMessage.content`.
            preserve_reasoning_content: Нормализовать ли `reasoning_content` в `additional_kwargs`.
        """
        self.strip_think_tags = strip_think_tags
        self.preserve_reasoning_content = preserve_reasoning_content

    def _sanitize_ai_message(self, message: AIMessage) -> AIMessage:
        """Очистить `AIMessage` от сырых тегов `<think>` и сохранить `reasoning_content`."""
        content = message.content
        additional = dict(message.additional_kwargs) if message.additional_kwargs else {}
        changed = False

        if self.strip_think_tags and isinstance(content, str) and '<think' in content.lower():
            cleaned_text, extracted_reasoning = extract_think_tags(content)
            if extracted_reasoning:
                content = cleaned_text
                masked_reasoning = mask_text(extracted_reasoning)
                existing_rc = str(additional.get('reasoning_content') or '').strip()
                additional['reasoning_content'] = (
                    f'{existing_rc}\n\n{masked_reasoning}'.strip() if existing_rc else masked_reasoning
                )
                changed = True

        if self.preserve_reasoning_content:
            raw_rc = additional.get('reasoning_content') or additional.get('reasoning')
            if raw_rc is None and isinstance(message.response_metadata, dict):
                raw_rc = message.response_metadata.get('reasoning_content') or message.response_metadata.get(
                    'reasoning'
                )
            if isinstance(raw_rc, str) and raw_rc.strip():
                masked_rc = mask_text(raw_rc.strip())
                if additional.get('reasoning_content') != masked_rc:
                    additional['reasoning_content'] = masked_rc
                    changed = True

        if not changed:
            return message

        _log.debug(
            'ответ модели очищен от тегов рассуждений и нормализован',
            extra={'reasoning_chars': len(str(additional.get('reasoning_content') or ''))},
        )
        return message.model_copy(update={'content': content, 'additional_kwargs': additional})

    def _process_response(
        self,
        response: ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Обработать ответ модели после вызова `handler`."""
        if isinstance(response, AIMessage):
            return self._sanitize_ai_message(response)
        if isinstance(response, ModelResponse) and response.result:
            updated_result = [
                self._sanitize_ai_message(msg) if isinstance(msg, AIMessage) else msg for msg in response.result
            ]
            if any(a is not b for a, b in zip(updated_result, response.result, strict=False)):
                return ModelResponse(result=updated_result, structured_response=response.structured_response)
        return response

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Синхронная постобработка ответа модели."""
        return self._process_response(handler(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Асинхронная постобработка ответа модели."""
        return self._process_response(await handler(request))


class ReasoningContentPassbackMiddleware(AgentMiddleware[Any, Any, Any]):
    """Вернуть `reasoning_content` в запрос к модели.

    DeepSeek V4, Kimi K3 и GLM-5.3 в thinking mode требуют передавать обратно
    reasoning-блок assistant-сообщения с tool calls. `langchain_openai` сохраняет
    его только в `additional_kwargs` и не включает в payload, поэтому middleware
    дополняет собранное тело запроса перед отправкой.

    Патч ставится на экземпляр модели один раз и не затрагивает Responses API.
    """

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Дополнить payload и выполнить синхронный вызов."""
        _install_reasoning_passback(request.model)
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        """Дополнить payload и выполнить асинхронный вызов."""
        _install_reasoning_passback(request.model)
        return await handler(request)


def _install_reasoning_passback(model: Any) -> None:  # noqa: C901 - несколько защитных выходов без побочных эффектов
    """Один раз обернуть `_get_request_payload` модели, если он есть."""
    if getattr(model, '_sisyphus_reasoning_passback', False):
        return
    original = getattr(model, '_get_request_payload', None)
    convert_input = getattr(model, '_convert_input', None)
    if not callable(original) or not callable(convert_input):
        return

    def patched(input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        payload = cast('dict[str, Any]', original(input_, stop=stop, **kwargs))
        raw_messages = payload.get('messages')
        if not isinstance(raw_messages, list):
            return payload
        try:
            messages = convert_input(input_).to_messages()
        except Exception:  # noqa: BLE001 - диагностический путь не должен ломать вызов
            return payload
        if len(raw_messages) != len(messages):
            return payload
        for raw, source in zip(raw_messages, messages, strict=False):
            if not isinstance(raw, dict) or raw.get('role') != 'assistant':
                continue
            reasoning = getattr(source, 'additional_kwargs', {}).get('reasoning_content')
            if isinstance(reasoning, str) and reasoning.strip() and 'reasoning_content' not in raw:
                raw['reasoning_content'] = reasoning
        return payload

    try:
        model._get_request_payload = patched
        model._sisyphus_reasoning_passback = True
    except Exception:  # noqa: BLE001 - неизменяемая модель не должна ломать запуск
        return
