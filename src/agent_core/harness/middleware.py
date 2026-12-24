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
from src.agent_core.harness.tool_names import SCAFFOLDING_TOOL_NAMES
from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ExtendedModelResponse

_log = get_logger(__name__)

#: Служебные инструменты каркаса `deepagents`/`langchain`: единый владелец — `tool_names.py`.
_SCAFFOLDING_TOOL_NAMES: frozenset[str] = SCAFFOLDING_TOOL_NAMES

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


def _append_masked_reasoning(additional: dict[str, Any], extracted: str) -> None:
    """Добавить извлечённый reasoning в `additional_kwargs` уже замаскированным."""
    if not extracted.strip():
        return
    masked = mask_text(extracted.strip())
    existing = str(additional.get('reasoning_content') or '').strip()
    additional['reasoning_content'] = f'{existing}\n\n{masked}'.strip() if existing else masked


def _sanitize_reasoning_text(text: str, additional: dict[str, Any]) -> tuple[str, bool]:
    """Вырезать `<think>`-блоки из текстового фрагмента и отдать их в reasoning."""
    cleaned, extracted = extract_think_tags(text)
    if not extracted:
        return text, False
    _append_masked_reasoning(additional, extracted)
    return cleaned, True


def _sanitize_text_block(
    text: str,
    additional: dict[str, Any],
    *,
    block: dict[str, Any] | None = None,
) -> tuple[Any, bool]:
    """Очистить текстовый блок; `None` означает удалить опустевший блок."""
    if '<think' not in text.lower():
        return (block if block is not None else text), False
    cleaned, changed = _sanitize_reasoning_text(text, additional)
    if not changed:
        return (block if block is not None else text), False
    if block is not None:
        return ({**block, 'text': cleaned} if cleaned else None), True
    return (cleaned or None), True


def _sanitize_reasoning_block(block: dict[str, Any]) -> tuple[Any, bool]:
    """Замаскировать PII внутри reasoning-блока контента."""
    raw = block.get('reasoning')
    if not isinstance(raw, str):
        return block, False
    masked = mask_text(raw)
    if masked == raw:
        return block, False
    return {**block, 'reasoning': masked}, True


def _sanitize_content_block(block: Any, additional: dict[str, Any]) -> tuple[Any, bool]:
    """Очистить один блок контента; `None` означает удалить опустевший блок."""
    if isinstance(block, str):
        return _sanitize_text_block(block, additional)
    if not isinstance(block, dict):
        return block, False
    block_type = block.get('type')
    if block_type == 'reasoning':
        return _sanitize_reasoning_block(block)
    if block_type in {None, 'text'} and isinstance(block.get('text'), str):
        return _sanitize_text_block(block['text'], additional, block=block)
    return block, False


def _sanitize_message_content(content: Any, additional: dict[str, Any]) -> tuple[Any, bool]:
    """Нормализовать строковый или блочный контент AI-чанка."""
    if isinstance(content, str):
        if '<think' not in content.lower():
            return content, False
        return _sanitize_reasoning_text(content, additional)
    if not isinstance(content, list):
        return content, False
    rebuilt: list[Any] = []
    changed = False
    for block in content:
        sanitized, block_changed = _sanitize_content_block(block, additional)
        changed = changed or block_changed
        if sanitized is not None:
            rebuilt.append(sanitized)
    return (rebuilt, True) if changed else (content, False)


def _mask_reasoning_fields(mapping: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Замаскировать PII в reasoning-полях словаря, вернув копию только при изменении."""
    updated: dict[str, Any] | None = None
    for key in ('reasoning_content', 'reasoning'):
        raw = mapping.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        masked = mask_text(raw)
        if masked == raw:
            continue
        if updated is None:
            updated = dict(mapping)
        updated[key] = masked
    return (updated, True) if updated is not None else (mapping, False)


_THINK_OPEN_TAGS: tuple[str, ...] = ('<think>', '<thinking>')
_THINK_CLOSE_TAGS: tuple[str, ...] = ('</think>', '</thinking>')
_MAX_THINK_TAG_LEN: int = max(len(tag) for tag in (*_THINK_OPEN_TAGS, *_THINK_CLOSE_TAGS))


def _find_think_tag(text: str, tags: tuple[str, ...]) -> tuple[int, int] | None:
    """Найти ближайший тег из `tags` без учёта регистра."""
    lower = text.lower()
    found: tuple[int, int] | None = None
    for tag in tags:
        index = lower.find(tag)
        if index >= 0 and (found is None or index < found[0]):
            found = (index, index + len(tag))
    return found


def _partial_think_tag_len(text: str, tags: tuple[str, ...]) -> int:
    """Длина хвоста, который может оказаться началом тега на следующем чанке."""
    lower = text.lower()
    max_suffix = min(len(text), _MAX_THINK_TAG_LEN - 1)
    for length in range(max_suffix, 0, -1):
        suffix = lower[-length:]
        if any(tag.startswith(suffix) for tag in tags):
            return length
    return 0


def _merge_extracted_reasoning(additional: dict[str, Any], extracted: str) -> None:
    """Дописать reasoning-фрагмент чанка без разделителей между дельтами."""
    if not extracted:
        return
    existing = str(additional.get('reasoning_content') or '')
    additional['reasoning_content'] = f'{existing}{extracted}'


class StreamingReasoningFilter:
    """Потоковый фильтр `<think>`-блоков, переживающий разрыв тега между чанками."""

    def __init__(self) -> None:
        """Создать фильтр в состоянии «вне reasoning»."""
        self._inside = False
        self._pending = ''
        self._message_id: str | None = None

    def reset(self) -> None:
        """Сбросить состояние между сообщениями/ответами модели."""
        self._inside = False
        self._pending = ''
        self._message_id = None

    def feed(self, text: str) -> tuple[str, str]:
        """Обработать очередную порцию текста: `(видимый текст, reasoning)`."""
        data = f'{self._pending}{text}'
        self._pending = ''
        visible: list[str] = []
        reasoning: list[str] = []
        while data:
            if self._inside:
                match = _find_think_tag(data, _THINK_CLOSE_TAGS)
                if match is not None:
                    reasoning.append(data[: match[0]])
                    data = data[match[1] :]
                    self._inside = False
                    continue
                keep = _partial_think_tag_len(data, _THINK_CLOSE_TAGS)
                if keep:
                    reasoning.append(data[:-keep])
                    self._pending = data[-keep:]
                else:
                    reasoning.append(data)
                break
            match = _find_think_tag(data, _THINK_OPEN_TAGS)
            if match is not None:
                visible.append(data[: match[0]])
                data = data[match[1] :]
                self._inside = True
                continue
            keep = _partial_think_tag_len(data, _THINK_OPEN_TAGS)
            if keep:
                visible.append(data[:-keep])
                self._pending = data[-keep:]
            else:
                visible.append(data)
            break
        return ''.join(visible), ''.join(reasoning)

    def flush(self) -> tuple[str, str]:
        """Вернуть незавершённый хвост в конце потока сообщения."""
        pending = self._pending
        self._pending = ''
        if not pending:
            return '', ''
        return ('', pending) if self._inside else (pending, '')

    def sanitize_message(self, message: Any) -> Any:
        """Применить потоковый фильтр к AI-чанку и замаскировать reasoning/PII."""
        if not isinstance(message, AIMessage):
            self.reset()
            return message
        message_id = getattr(message, 'id', None)
        if isinstance(message_id, str) and message_id:
            if self._message_id is not None and message_id != self._message_id:
                self.reset()
            self._message_id = message_id
        content = message.content
        if isinstance(content, str):
            visible, reasoning = self.feed(content)
            if reasoning:
                additional = dict(message.additional_kwargs) if message.additional_kwargs else {}
                _merge_extracted_reasoning(additional, reasoning)
                message = message.model_copy(update={'additional_kwargs': additional})
            if visible != content:
                message = message.model_copy(update={'content': visible})
        return sanitize_stream_message(message)


def sanitize_stream_message(message: Any) -> Any:
    """Очистить потоковый AI-чанк от `<think>`-тегов и замаскировать reasoning.

    `ReasoningProtocolMiddleware` постобрабатывает уже собранный ответ модели,
    а режим `messages` отдаёт сырые дельты до этой постобработки. Санитайзер
    на границе стрима (в `AgentHandle.astream` и обёртке субагента) переносит
    ту же границу приватности: `<think>`/`<thinking>` уходят из видимого
    текста в замаскированный `reasoning_content`, а reasoning-блоки и поля
    `additional_kwargs`/`response_metadata` маскируются от PII.
    """
    if not isinstance(message, AIMessage):
        return message
    additional = dict(message.additional_kwargs) if message.additional_kwargs else {}
    content, content_changed = _sanitize_message_content(message.content, additional)
    additional, additional_changed = _mask_reasoning_fields(additional)
    metadata = message.response_metadata if isinstance(message.response_metadata, dict) else None
    new_metadata: dict[str, Any] | None = None
    metadata_changed = False
    if metadata is not None:
        new_metadata, metadata_changed = _mask_reasoning_fields(metadata)

    if not (content_changed or additional_changed or metadata_changed):
        return message
    update: dict[str, Any] = {'content': content, 'additional_kwargs': additional}
    if metadata_changed and new_metadata is not None:
        update['response_metadata'] = new_metadata
    _log.debug(
        'потоковый ответ модели очищен от reasoning-тегов и PII',
        extra={'reasoning_chars': len(str(additional.get('reasoning_content') or ''))},
    )
    return message.model_copy(update=update)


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
