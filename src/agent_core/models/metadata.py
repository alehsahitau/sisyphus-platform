"""Нормализованная модель возможностей и парсеры live-метаданных.

Парсеры не делают сетевых запросов и терпимы к неизвестным/некорректным
полям: отсутствие данных даёт `None` (неизвестно), а не выдуманный `False`.
Приоритет источников обеспечивает `merge_capabilities`: manual > live API >
`model.profile` > unknown.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from src.agent_core.models.settings import ReasoningCapabilitySection

#: Источник capability-данных.
type CapabilitySource = Literal['manual', 'live_api', 'langchain_profile', 'unknown']

#: Ожидаемая длина пары `(min, max)` в `budget`.
_BUDGET_LEN = 2

#: Общие ключи максимального входного окна в ответах `/models`.
_CONTEXT_KEYS: tuple[str, ...] = (
    'context_length',
    'context_window',
    'max_input_tokens',
    'max_context_length',
)

#: Ключи явного признака поддержки изображений/инструментов.
_VISION_KEYS: tuple[str, ...] = ('vision', 'image_input', 'image_inputs', 'supports_vision')
_TOOLS_KEYS: tuple[str, ...] = ('tools', 'tool_calling', 'function_calling', 'supports_tools')

#: Порядок уровней Anthropic effort для стабильной публикации.
_ANTHROPIC_LEVELS: tuple[str, ...] = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')

#: Ключи блока reasoning, наличие которых означает, что блок содержит данные.
_REASONING_KEYS: frozenset[str] = frozenset(
    {
        'supported',
        'effort',
        'levels',
        'supported_levels',
        'supported_efforts',
        'toggle',
        'budget',
        'budget_tokens',
        'default',
        'default_level',
    }
)


@dataclass(frozen=True, slots=True)
class ReasoningCapability:
    """Нормализованное описание возможностей модели.

    Attributes:
        supported: Поддерживает ли модель reasoning.
        levels: Допустимые уровни; пустой кортеж означает «уровни неизвестны».
        default: Уровень по умолчанию, если провайдер его сообщает.
        toggle: Можно ли выключить thinking.
        budget: Диапазон thinking-токенов, если провайдер его задаёт.
        source: Откуда взяты данные.
        source_ref: URL endpoint'а, имя profile-источника или `config`.
        context_window: Максимальное входное окно (токены) либо `None`.
        vision: Поддержка изображений на входе: `True`/`False`/`None` (неизвестно).
        tools: Поддержка инструментов: `True`/`False`/`None` (неизвестно).
        reasoning_known: Провайдер или профиль сообщил что-либо о reasoning;
            `False` отличает «неизвестно» от подтверждённого `supported=False`.
    """

    supported: bool
    levels: tuple[str, ...] = ()
    default: str | None = None
    toggle: bool = False
    budget: tuple[int, int] | None = None
    source: CapabilitySource = 'unknown'
    source_ref: str = ''
    context_window: int | None = None
    vision: bool | None = None
    tools: bool | None = None
    reasoning_known: bool = True

    @classmethod
    def unknown(cls) -> ReasoningCapability:
        """Вернуть «данных нет»: вызывающий не должен включать reasoning."""
        return cls(supported=False, reasoning_known=False)


def parse_capability_section(
    section: ReasoningCapabilitySection,
    *,
    source: CapabilitySource,
    source_ref: str,
) -> ReasoningCapability:
    """Преобразовать ручную секцию конфига в capability."""
    reasoning_known = section.supported is not None or bool(section.levels)
    supported = section.supported if section.supported is not None else bool(section.levels)
    return ReasoningCapability(
        supported=supported,
        levels=tuple(section.levels),
        default=section.default,
        toggle=bool(section.toggle),
        budget=section.budget,
        source=source,
        source_ref=source_ref,
        context_window=section.context_window,
        vision=section.vision,
        tools=section.tools,
        reasoning_known=reasoning_known,
    )


def parse_langchain_profile(profile: Any, *, source_ref: str) -> ReasoningCapability | None:
    """Прочитать `model.profile` LangChain, если он содержит capability-поля."""
    if not isinstance(profile, dict):
        return None
    relevant = {
        'reasoning_output',
        'reasoning_effort_levels',
        'reasoning_effort_default',
        'max_input_tokens',
        'image_inputs',
        'tool_calling',
    }
    if not any(key in profile for key in relevant):
        return None
    raw_output = profile.get('reasoning_output')
    levels = _parse_levels(profile.get('reasoning_effort_levels'))
    default = _first_str(profile.get('reasoning_effort_default'))
    reasoning_known = isinstance(raw_output, bool) or bool(levels) or default is not None
    supported = raw_output if isinstance(raw_output, bool) else bool(levels)
    if not supported:
        levels = ()
        default = None
    return ReasoningCapability(
        supported=supported,
        levels=levels,
        default=default,
        toggle=False,
        source='langchain_profile',
        source_ref=source_ref,
        context_window=_positive_int(profile.get('max_input_tokens')),
        vision=_bool_or_none(profile.get('image_inputs')),
        tools=_bool_or_none(profile.get('tool_calling')),
        reasoning_known=reasoning_known,
    )


def parse_ollama_show(payload: dict[str, Any], *, source_ref: str) -> ReasoningCapability:
    """Разобрать ответ Ollama `/api/show`.

    `capabilities` — перечень возможностей модели; отсутствие списка не
    трактуется как отказ (поля остаются `None`/неизвестны).
    """
    capabilities = payload.get('capabilities')
    caps_list = capabilities if isinstance(capabilities, list) else None
    thinking_raw = payload.get('thinking')
    thinking = thinking_raw if isinstance(thinking_raw, dict) else None
    if caps_list is not None:
        reasoning_known = True
        supported = 'thinking' in caps_list
        vision: bool | None = 'vision' in caps_list
        tools: bool | None = 'tools' in caps_list
    else:
        reasoning_known = thinking is not None
        supported = thinking is not None
        vision = None
        tools = None
    levels: tuple[str, ...] = ()
    default: str | None = None
    toggle = False
    if thinking is not None:
        raw_values = thinking.get('values')
        values = raw_values if isinstance(raw_values, list | tuple) else []
        levels = _parse_levels(values)
        toggle = any(value is False for value in values) or thinking.get('toggle') is True
        default = _first_str(thinking.get('default'))
    if not supported:
        levels = ()
        default = None
        toggle = False
    return ReasoningCapability(
        supported=supported,
        levels=levels,
        default=default,
        toggle=toggle,
        source='live_api',
        source_ref=source_ref,
        context_window=_ollama_context_window(payload),
        vision=vision,
        tools=tools,
        reasoning_known=reasoning_known,
    )


def parse_openai_compatible_item(item: dict[str, Any], *, source_ref: str) -> ReasoningCapability | None:
    """Разобрать одну запись `/models` OpenAI-совместимого шлюза.

    Поддерживаются поля OpenRouter/OpenCode/vLLM: `context_length`,
    `context_window`, `max_input_tokens`, `architecture`/`top_provider`
    modality, `capabilities.vision/tools/reasoning` и `supported_parameters`.
    Неизвестные и некорректные поля игнорируются.
    """
    if not isinstance(item, dict):
        return None
    reasoning = _openai_reasoning(item)
    context_window = _extract_context_window(
        item, item.get('top_provider'), item.get('model_info'), item.get('capabilities')
    )
    vision = _extract_vision(item)
    tools = _extract_tools(item)
    if reasoning is None and context_window is None and vision is None and tools is None:
        return None
    base = reasoning or ReasoningCapability(supported=False, reasoning_known=False)
    return replace(
        base,
        source='live_api',
        source_ref=source_ref,
        context_window=context_window,
        vision=vision,
        tools=tools,
        reasoning_known=reasoning is not None,
    )


def parse_openai_compatible_models(
    payload: dict[str, Any],
    *,
    model: str,
    source_ref: str,
) -> ReasoningCapability | None:
    """Разобрать `/models` OpenAI-совместимого шлюза (OpenCode, OpenRouter, vLLM)."""
    item = _find_model(payload, model)
    if item is None:
        return None
    return parse_openai_compatible_item(item, source_ref=source_ref)


def parse_deepseek_models(
    payload: dict[str, Any],
    *,
    model: str,
    source_ref: str,
) -> ReasoningCapability | None:
    """Разобрать `/models` DeepSeek: `effort.supported_levels/default_level` и метаданные."""
    item = _find_model(payload, model)
    if item is None:
        return None
    effort = item.get('effort')
    reasoning = _parse_reasoning_block(effort) if isinstance(effort, dict) else None
    context_window = _extract_context_window(
        item, item.get('top_provider'), item.get('model_info'), item.get('capabilities')
    )
    vision = _extract_vision(item)
    tools = _extract_tools(item)
    if reasoning is None and context_window is None and vision is None and tools is None:
        return None
    base = reasoning or ReasoningCapability(supported=False, reasoning_known=False)
    return replace(
        base,
        source='live_api',
        source_ref=source_ref,
        context_window=context_window,
        vision=vision,
        tools=tools,
        reasoning_known=reasoning is not None,
    )


def parse_anthropic_models(
    payload: dict[str, Any],
    *,
    model: str,
    source_ref: str,
) -> ReasoningCapability | None:
    """Разобрать `/v1/models` Anthropic: `capabilities.effort/thinking` и метаданные."""
    item = _find_model(payload, model)
    if item is None:
        return None
    capabilities = item.get('capabilities')
    caps = capabilities if isinstance(capabilities, dict) else {}
    effort = caps.get('effort')
    levels = _anthropic_effort_levels(effort)
    thinking = caps.get('thinking')
    thinking_known = isinstance(thinking, bool | dict)
    thinking_present = isinstance(thinking, dict) or thinking is True
    effort_support = _bool_or_none(effort) if isinstance(effort, bool) else None
    if isinstance(effort, dict):
        effort_support = _bool_or_none(effort.get('supported'))
    reasoning_known = bool(levels) or thinking_known or effort_support is not None
    supported = bool(levels) or thinking_present or effort_support is True
    toggle = False
    budget: tuple[int, int] | None = None
    default: str | None = None
    if isinstance(thinking, dict):
        disabled = thinking.get('disabled')
        toggle = bool(disabled.get('supported')) if isinstance(disabled, dict) else thinking.get('toggle') is True
        budget = _parse_budget(thinking.get('budget'))
        default = _first_str(thinking.get('default'))
    if isinstance(effort, dict):
        default = default or _first_str(effort.get('default'), effort.get('default_level'))
        budget = budget or _parse_budget(effort.get('budget'))
    context_window = _extract_context_window(item, caps)
    vision = _extract_vision(item)
    tools = _extract_tools(item)
    if not reasoning_known and context_window is None and vision is None and tools is None:
        return None
    if not supported:
        levels = ()
        default = None
        toggle = False
        budget = None
    return ReasoningCapability(
        supported=supported,
        levels=levels,
        default=default,
        toggle=toggle,
        budget=budget,
        source='live_api',
        source_ref=source_ref,
        context_window=context_window,
        vision=vision,
        tools=tools,
        reasoning_known=reasoning_known,
    )


def merge_capabilities(*layers: ReasoningCapability | None) -> ReasoningCapability:
    """Слить capability-слои от высшего приоритета к низшему.

    Порядок источников: manual > live API > model.profile > unknown. Поля
    берутся из первого слоя, где они известны; группа reasoning выбирается
    целиком из первого слоя с `reasoning_known=True`, а пустые levels/default
    могут дополниться из более низкого слоя.

    Args:
        *layers: Слои от высшего приоритета к низшему; пустые пропускаются.

    Returns:
        Нормализованная capability; при отсутствии данных — `unknown()`.
    """
    present = [layer for layer in layers if layer is not None and _has_known_data(layer)]
    if not present:
        return ReasoningCapability.unknown()
    source, source_ref = present[0].source, present[0].source_ref
    context_window = next((c.context_window for c in present if c.context_window is not None), None)
    vision = next((c.vision for c in present if c.vision is not None), None)
    tools = next((c.tools for c in present if c.tools is not None), None)
    reason_index = next((index for index, c in enumerate(present) if c.reasoning_known), None)
    if reason_index is None:
        return ReasoningCapability(
            supported=False,
            source=source,
            source_ref=source_ref,
            context_window=context_window,
            vision=vision,
            tools=tools,
            reasoning_known=False,
        )
    reason = present[reason_index]
    if not reason.supported:
        return ReasoningCapability(
            supported=False,
            source=source,
            source_ref=source_ref,
            context_window=context_window,
            vision=vision,
            tools=tools,
            reasoning_known=True,
        )
    levels = reason.levels
    default = reason.default
    for lower in present[reason_index + 1 :]:
        if not (lower.reasoning_known and lower.supported):
            continue
        if not levels and lower.levels:
            levels = lower.levels
        if default is None and lower.default is not None:
            default = lower.default
    return ReasoningCapability(
        supported=True,
        levels=levels,
        default=default,
        toggle=reason.toggle,
        budget=reason.budget,
        source=source,
        source_ref=source_ref,
        context_window=context_window,
        vision=vision,
        tools=tools,
        reasoning_known=True,
    )


def capability_supports_level(capability: ReasoningCapability | None, level: str) -> bool:
    """Проверить уровень reasoning по нормализованной capability.

    `auto` допустим всегда; неизвестная или неподдержанная capability не
    разрешает явный уровень. Пустой `levels` при `supported=True` означает,
    что конкретные уровни не перечислены, и явный уровень не блокируется.
    """
    normalized = (level or '').strip().lower()
    if not normalized or normalized == 'auto':
        return True
    if capability is None or not capability.reasoning_known or not capability.supported:
        return False
    levels = {item.strip().lower() for item in capability.levels if item.strip()}
    if levels:
        return normalized in levels or (normalized == 'none' and capability.toggle)
    return True


def _has_known_data(capability: ReasoningCapability) -> bool:
    """Есть ли в capability хотя бы одно известное поле."""
    return (
        capability.reasoning_known
        or capability.context_window is not None
        or capability.vision is not None
        or capability.tools is not None
    )


def _is_int(value: Any) -> bool:
    """Проверить целое число, исключая bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _int_or_none(value: Any) -> int | None:
    """Вернуть int для настоящего целого, исключая bool."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _positive_int(value: Any) -> int | None:
    """Вернуть положительное целое либо `None` для некорректного значения."""
    number = _int_or_none(value)
    return number if number is not None and number > 0 else None


def _bool_or_none(value: Any) -> bool | None:
    """Вернуть bool только для настоящего bool."""
    if isinstance(value, bool):
        return value
    return None


def _first_str(*values: object) -> str | None:
    """Вернуть первую непустую строку в нижнем регистре."""
    for value in values:
        if not isinstance(value, str):
            continue
        cleaned: str = value.strip().lower()
        if cleaned:
            return cleaned
    return None


def _parse_levels(raw: Any) -> tuple[str, ...]:
    """Разобрать список уровней, отбросив нестроковые и пустые элементы."""
    if not isinstance(raw, list | tuple):
        return ()
    levels: list[str] = []
    for item in raw:
        if isinstance(item, str):
            level = item.strip().lower()
            if level and level not in levels:
                levels.append(level)
    return tuple(levels)


def _parse_budget(raw: Any) -> tuple[int, int] | None:
    """Разобрать `budget` из списка или `{min, max}`."""
    if isinstance(raw, list | tuple) and len(raw) == _BUDGET_LEN:
        low = _int_or_none(raw[0])
        high = _int_or_none(raw[1])
        if low is not None and high is not None:
            return low, high
    if isinstance(raw, dict):
        low = _int_or_none(raw.get('min'))
        high = _int_or_none(raw.get('max'))
        if low is not None and high is not None:
            return low, high
    return None


def _parse_reasoning_block(reasoning: Any) -> ReasoningCapability | None:
    """Разобрать блок reasoning из ответа `/models`; `None` — данных нет."""
    if not isinstance(reasoning, dict) or not any(key in reasoning for key in _REASONING_KEYS):
        return None
    effort = reasoning.get('effort')
    levels, effort_default = _levels_from_effort(effort)
    if not levels:
        levels = _parse_levels(reasoning.get('levels') or reasoning.get('supported_levels'))
    if not levels:
        levels = _parse_levels(reasoning.get('supported_efforts'))
    default = _first_str(reasoning.get('default'), reasoning.get('default_level'), effort_default)
    budget = _parse_budget(reasoning.get('budget', reasoning.get('budget_tokens')))
    raw_toggle = reasoning.get('toggle')
    toggle = raw_toggle.get('supported') is True if isinstance(raw_toggle, dict) else raw_toggle is True
    explicit_supported = _bool_or_none(reasoning.get('supported'))
    if not (explicit_supported is not None or bool(levels) or toggle or budget is not None or default is not None):
        return None
    if explicit_supported is None:
        supported = bool(levels) or toggle or budget is not None or default is not None
    else:
        supported = explicit_supported
    if not supported:
        levels = ()
        default = None
        toggle = False
        budget = None
    return ReasoningCapability(
        supported=supported,
        levels=levels,
        default=default,
        toggle=toggle,
        budget=budget,
    )


def _levels_from_effort(raw: Any) -> tuple[tuple[str, ...], str | None]:
    """Разобрать поле `effort`: список уровней или словарь с `supported_levels`."""
    if isinstance(raw, list | tuple):
        return _parse_levels(raw), None
    if not isinstance(raw, dict):
        return (), None
    default = _first_str(raw.get('default_level'), raw.get('default'))
    for key in ('supported_levels', 'levels', 'supported', 'values'):
        value = raw.get(key)
        if isinstance(value, list | tuple):
            return _parse_levels(value), default
    supported_levels = tuple(
        str(name).strip().lower()
        for name, entry in raw.items()
        if isinstance(name, str) and isinstance(entry, dict) and entry.get('supported') is True
    )
    return tuple(dict.fromkeys(level for level in supported_levels if level)), default


def _openai_reasoning(item: dict[str, Any]) -> ReasoningCapability | None:
    """Достать reasoning из `capabilities.reasoning`, `reasoning` или `supported_parameters`."""
    capabilities = item.get('capabilities')
    block = capabilities.get('reasoning') if isinstance(capabilities, dict) else None
    if block is None:
        block = item.get('reasoning')
    if isinstance(block, bool):
        return ReasoningCapability(supported=block, reasoning_known=True)
    parsed = _parse_reasoning_block(block)
    if parsed is not None:
        return parsed
    params = item.get('supported_parameters')
    if isinstance(params, list | tuple):
        names = {str(entry).strip().lower() for entry in params if isinstance(entry, str)}
        if names & {'reasoning', 'reasoning_effort'}:
            return ReasoningCapability(supported=True)
    return None


def _extract_context_window(*sources: Any) -> int | None:
    """Найти положительное контекстное окно в первом подходящем контейнере."""
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in _CONTEXT_KEYS:
            value = _positive_int(source.get(key))
            if value is not None:
                return value
    return None


def _extract_vision(item: dict[str, Any]) -> bool | None:
    """Определить поддержку изображений; отсутствие данных — `None`."""
    capabilities = item.get('capabilities')
    if isinstance(capabilities, dict):
        for key in _VISION_KEYS:
            verdict = _bool_or_none(capabilities.get(key))
            if verdict is not None:
                return verdict
    for container in (item, item.get('architecture'), item.get('top_provider')):
        verdict = _vision_from_container(container)
        if verdict is not None:
            return verdict
    return None


def _vision_from_container(container: Any) -> bool | None:
    """Извлечь vision из контейнера с флагами или описанием модальностей."""
    if not isinstance(container, dict):
        return None
    for key in _VISION_KEYS:
        verdict = _bool_or_none(container.get(key))
        if verdict is not None:
            return verdict
    for key in ('input_modalities', 'modalities', 'modality'):
        verdict = _image_in_modalities(container.get(key))
        if verdict is not None:
            return verdict
    return None


def _image_in_modalities(raw: Any) -> bool | None:
    """Проверить, входят ли изображения во входные модальности контейнера."""
    if isinstance(raw, str):
        text = raw.strip().lower()
        return 'image' in text if text else None
    if isinstance(raw, dict):
        for key in ('input', 'input_modalities', 'inputs', 'modalities'):
            verdict = _image_in_modalities(raw.get(key))
            if verdict is not None:
                return verdict
        return None
    if isinstance(raw, list | tuple):
        names = [str(item).strip().lower() for item in raw if isinstance(item, str)]
        return any('image' in name for name in names) if names else None
    return None


def _extract_tools(item: dict[str, Any]) -> bool | None:
    """Определить поддержку инструментов; отсутствие данных — `None`."""
    capabilities = item.get('capabilities')
    if isinstance(capabilities, dict):
        for key in _TOOLS_KEYS:
            verdict = _bool_or_none(capabilities.get(key))
            if verdict is not None:
                return verdict
    for key in _TOOLS_KEYS:
        verdict = _bool_or_none(item.get(key))
        if verdict is not None:
            return verdict
    params = item.get('supported_parameters')
    if isinstance(params, list | tuple):
        names = {str(entry).strip().lower() for entry in params if isinstance(entry, str)}
        return bool(names & {'tools', 'tool_choice', 'functions'})
    return None


def _anthropic_effort_levels(raw: Any) -> tuple[str, ...]:
    """Разобрать `capabilities.effort`: список или словарь уровней."""
    if isinstance(raw, list | tuple):
        return _parse_levels(raw)
    if not isinstance(raw, dict):
        return ()
    if 'supported_levels' in raw or 'levels' in raw:
        return _parse_levels(raw.get('supported_levels', raw.get('levels')))
    result: list[str] = []
    for name in _ANTHROPIC_LEVELS:
        entry = raw.get(name)
        if isinstance(entry, dict) and entry.get('supported') is True:
            result.append(name)
    return tuple(result)


def _ollama_context_window(payload: dict[str, Any]) -> int | None:
    """Найти контекстное окно в `model_info` или параметрах Ollama."""
    model_info = payload.get('model_info')
    if isinstance(model_info, dict):
        direct = _positive_int(model_info.get('context_length'))
        if direct is not None:
            return direct
        for key, raw in model_info.items():
            if isinstance(key, str) and key.lower().endswith('.context_length'):
                value = _positive_int(raw)
                if value is not None:
                    return value
    configured = _positive_int(payload.get('num_ctx'))
    if configured is not None:
        return configured
    return _parameters_num_ctx(payload.get('parameters'))


def _parameters_num_ctx(raw: Any) -> int | None:
    """Найти `num_ctx` в строке параметров Modelfile или словаре."""
    if isinstance(raw, dict):
        return _positive_int(raw.get('num_ctx'))
    if not isinstance(raw, str):
        return None
    for line in raw.splitlines():
        parts = line.strip().split()
        if len(parts) < _BUDGET_LEN or parts[0].lower() != 'num_ctx':
            continue
        if parts[1].isdigit():
            value = int(parts[1])
            if value > 0:
                return value
    return None


def _find_model(payload: dict[str, Any], model: str) -> dict[str, Any] | None:
    """Найти модель в ответе OpenAI/Anthropic-подобного каталога."""
    items = payload.get('data')
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        identifier = item.get('id')
        if identifier is None:
            identifier = item.get('model')
        if str(identifier or '') == model:
            return item
    return None
