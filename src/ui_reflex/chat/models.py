"""Каталог моделей и выбор модели для чата без Reflex-событий.

Event-хендлеры (`set_selected_model`, `select_model_label`, ...) остаются в
`ChatState`: это контракт Reflex. Здесь — только загрузка каталога и чистые
преобразования его полей; модуль не импортирует состояние, чтобы не создать
цикл `chat.state -> chat.models -> chat.state`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol

from src.application.identity.selection import ALLOWED_REASONING_EFFORTS
from src.application.llm.dto import AUTO_MODEL_ID
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'REASONING_LEVELS',
    'REASONING_ORDER',
    'SUPPORTED_REASONING_LEVELS',
    'ModelSelectionView',
    'available_reasoning_levels',
    'compact_model_label',
    'compact_selected_model_label',
    'format_context_window',
    'load_model_options',
    'model_capabilities_text',
    'model_labels',
    'model_option_meta',
    'model_option_views',
    'normalize_reasoning',
    'provider_from_model_id',
    'reasoning_label',
    'reasoning_labels',
    'reasoning_labels_for',
    'reasoning_value_from_label',
    'select_model_by_label',
    'select_reasoning',
    'selected_model_brand',
    'selected_model_capabilities',
    'selected_model_label',
    'selected_model_option',
    'set_selected_model',
    'turn_modes',
]

_log = get_logger(__name__)

#: Допустимые уровни reasoning; остальное значение сводится к `auto`.
#: Алиас серверного набора: UI не предлагает значение, которое запуск отклонит.
REASONING_LEVELS: frozenset[str] = ALLOWED_REASONING_EFFORTS

#: Порядок вариантов в старом селекторе: от дешёвого к глубокому.
REASONING_ORDER: tuple[str, ...] = ('auto', 'low', 'high')

#: Уровни, которые модель может объявить в метаданных каталога. Источник —
#: общий серверный allowlist, чтобы UI не расходился с приёмом хода.
SUPPORTED_REASONING_LEVELS: frozenset[str] = REASONING_LEVELS

_ALL_REASONING_ORDER: tuple[str, ...] = ('auto', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')

_DEFAULT_REASONING = 'auto'

#: Подсказка вместо пустого селектора: без провайдера запуск всё равно не пойдёт.
_NO_MODELS_NOTICE_KEY = 'chat.models.not_configured'

_TRUE_STRINGS = frozenset({'1', 'true', 'yes', 'on'})
_FALSE_STRINGS = frozenset({'0', 'false', 'no', 'off'})

#: Значение опции модели в `rx.State`: только JSON-примитивы и плоские списки.
type ModelOptionPrimitive = str | int | bool | list[str] | list[int] | None
type ModelOptionRow = dict[str, ModelOptionPrimitive]

#: Размер пары `(low, high)` бюджета reasoning и единицы контекстного окна.
_BUDGET_PARTS = 2
_KILO = 1_000
_MEGA = 1_000_000
_KIB = 1024
_MIB = _KIB * _KIB


class ModelSelectionView(Protocol):
    """Поля состояния, которые меняет выбор модели."""

    model_options: list[ModelOptionRow]
    selected_model: str
    selected_reasoning: str
    model_notice: str
    #: Пользователь выбирал модель руками: тогда автопредвыбор её не меняет.
    model_manual: bool


def _option_field(item: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле опции из словаря состояния или серверного DTO."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _is_auto_option(option: Any) -> bool:
    """Признак синтетической auto-опции CognitiveGearshift."""
    return str(_option_field(option, 'id', '') or '') == AUTO_MODEL_ID


def _option_label(option: Any, locale: str = DEFAULT_LOCALE) -> str:
    """Отображаемая подпись опции: auto-модель локализуется по id, не сырым label."""
    if _is_auto_option(option):
        return resolve('chat.model_auto', locale)
    return str(_option_field(option, 'label', '') or '')


def _optional_bool(value: Any) -> bool | None:
    """Свести tri-state к `True`/`False`/`None`; неизвестное не становится `False`."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE_STRINGS:
            return True
        if lowered in _FALSE_STRINGS:
            return False
    return None


def _optional_int(value: Any) -> int | None:
    """Положительное целое из числа/строки; пустое и мусорное значение — `None`."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except TypeError, ValueError:
        return None
    return number if number > 0 else None


def _serialize_option(item: Any) -> ModelOptionRow:
    """Сериализовать `ModelOptionView` в JSON-примитивы состояния Reflex.

    Поля, которых ещё нет у DTO (каталог мог не успеть обновиться), получают
    безопасные дефолты: неизвестные возможности — `None`, а не ложные `False`.
    """
    raw_levels = _option_field(item, 'reasoning_levels', ()) or ()
    if isinstance(raw_levels, str):
        raw_levels = (raw_levels,)
    try:
        levels = [str(level) for level in raw_levels]
    except TypeError:
        levels = []
    budget_raw = _option_field(item, 'reasoning_budget', None)
    budget: list[int] | None = None
    if isinstance(budget_raw, (list, tuple)) and len(budget_raw) == _BUDGET_PARTS:
        low = _optional_int(budget_raw[0])
        high = _optional_int(budget_raw[1])
        if low is not None and high is not None:
            budget = [low, high]
    default_raw = _option_field(item, 'reasoning_default', None)
    toggle = _optional_bool(_option_field(item, 'reasoning_toggle', False))
    preferred = _optional_bool(_option_field(item, 'preferred', False))
    return {
        'id': str(_option_field(item, 'id', '') or ''),
        'label': str(_option_field(item, 'label', '') or ''),
        'preferred': 'true' if preferred is True else '',
        'brand': str(_option_field(item, 'brand', '') or '').strip(),
        'context_window': _optional_int(_option_field(item, 'context_window', None)),
        'vision': _optional_bool(_option_field(item, 'vision', None)),
        'tools': _optional_bool(_option_field(item, 'tools', None)),
        'reasoning_supported': _optional_bool(_option_field(item, 'reasoning_supported', None)),
        'reasoning_levels': levels,
        'reasoning_default': str(default_raw) if default_raw is not None else None,
        'reasoning_toggle': toggle is True,
        'reasoning_budget': budget,
        'reasoning_source': str(_option_field(item, 'reasoning_source', '') or '').strip(),
    }


async def load_model_options(
    view: ModelSelectionView,
    container: Any,
    *,
    user_id: str,
    locale: str = DEFAULT_LOCALE,
) -> None:
    """Собрать список моделей: встроенные профили и пользовательские провайдеры.

    Сбой каталога не ломает чат: селектор пуст, причина видна в `model_notice`.
    Несовместимый с выбранной моделью уровень reasoning сбрасывается в `auto`.
    """
    options: list[ModelOptionRow] = []
    loaded = True
    service = getattr(container, 'user_llm_service', None)
    if service is not None:
        try:
            catalog = await service.catalog(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - селектор не должен ломать чат
            _log.warning('reflex: модели провайдеров не прочитаны', extra={'error_type': type(exc).__name__})
            catalog = []
            loaded = False
        # `true`/пусто вместо bool: состояние Reflex хранит JSON-примитивы, а
        # флаг читается в селекторе как строка; остальные метаданные — тоже
        # примитивы (числа, bool, списки, строки/None).
        options = [_serialize_option(item) for item in catalog]
    view.model_options = options
    if not options:
        notice_key = _NO_MODELS_NOTICE_KEY if loaded else 'chat.models.load_failed'
        view.model_notice = resolve(notice_key, locale)
        view.selected_reasoning = normalize_reasoning(options, view.selected_model, view.selected_reasoning)
        return
    view.model_notice = ''
    # Основная модель пользователя — из профиля; явный выбор в чате сильнее её.
    preferred = next((str(item['id']) for item in options if item.get('preferred') == 'true'), '')
    if not view.model_manual and preferred:
        # Селектор открывался на встроенной модели: после подключения провайдера
        # запуск должен идти на его основной модели, а не на первой в каталоге.
        view.selected_model = preferred
    elif not any(str(item['id']) == view.selected_model for item in options):
        # Выбранная модель исчезла из каталога — та же замена.
        view.selected_model = preferred or str(options[0]['id'])
    view.selected_reasoning = normalize_reasoning(options, view.selected_model, view.selected_reasoning)


def turn_modes(
    *,
    selected_agent_id: str,
    selected_model: str,
    model_options: Sequence[dict[str, Any]],
    selected_reasoning: str,
) -> dict[str, str]:
    """Собрать `modes` хода с безопасным для выбранной модели reasoning."""
    modes: dict[str, str] = {}
    if selected_agent_id:
        modes['agent'] = selected_agent_id
    if selected_model:
        modes['model'] = selected_model
    safe_reasoning = normalize_reasoning(model_options, selected_model, selected_reasoning)
    if safe_reasoning:
        modes['reasoning'] = safe_reasoning
    return modes


def model_labels(options: Sequence[dict[str, Any]], locale: str = DEFAULT_LOCALE) -> list[str]:
    """Подписи моделей для Radix-селектора (он принимает только строки)."""
    labels: list[str] = []
    for item in options:
        label = _option_label(item, locale)
        if label:
            labels.append(label)
    return labels


def selected_model_label(
    options: Sequence[dict[str, Any]],
    selected_model: str,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Подпись выбранной модели для контролируемого селектора."""
    for item in options:
        if str(_option_field(item, 'id', '') or '') == selected_model:
            return _option_label(item, locale)
    return ''


def selected_model_option(options: Sequence[dict[str, Any]], selected_model: str) -> Any | None:
    """Опция выбранной модели из сериализованного каталога состояния."""
    for item in options:
        if str(_option_field(item, 'id', '') or '') == selected_model:
            return item
    return None


def selected_model_brand(options: Sequence[dict[str, Any]], selected_model: str) -> str:
    """Идентификатор бренда выбранной модели; пусто — общий знак."""
    option = selected_model_option(options, selected_model)
    if option is None:
        return ''
    return str(_option_field(option, 'brand', '') or '').strip()


#: Бренды и семейства моделей, которые нельзя капитализировать по общему правилу.
_MODEL_BRAND_TOKENS: dict[str, str] = {
    'anthropic': 'Anthropic',
    'chatgpt': 'ChatGPT',
    'claude': 'Claude',
    'deepseek': 'DeepSeek',
    'flash': 'Flash',
    'gemini': 'Gemini',
    'glm': 'GLM',
    'gpt': 'GPT',
    'haiku': 'Haiku',
    'kimi': 'Kimi',
    'llama': 'Llama',
    'mini': 'Mini',
    'mistral': 'Mistral',
    'ollama': 'Ollama',
    'openai': 'OpenAI',
    'opus': 'Opus',
    'qwen': 'Qwen',
    'sonnet': 'Sonnet',
}


def compact_model_label(label: str) -> str:
    """Короткая однострочная подпись модели для триггера настроек ответа.

    Провайдерская подпись каталога имеет вид `<провайдер> · <модель>`;
    в триггере остаётся только имя модели с читаемой капитализацией токенов.
    Пустая строка или неразбираемое значение возвращают исходную подпись.
    """
    raw = str(label or '').strip()
    if not raw:
        return ''
    model_part = raw.rsplit('·', 1)[-1].strip()
    if not model_part:
        return raw
    tokens = [token for token in re.split(r'[-_\s]+', model_part) if token]
    if not tokens:
        return raw
    parts: list[str] = []
    for token in tokens:
        lowered = token.lower()
        if lowered in _MODEL_BRAND_TOKENS:
            parts.append(_MODEL_BRAND_TOKENS[lowered])
        elif len(token) > 1 and lowered[0] == 'v' and token[1].isdigit():
            parts.append(f'V{token[1:]}')
        elif token.islower():
            parts.append(token[:1].upper() + token[1:])
        else:
            parts.append(token)
    return ' '.join(parts)


def compact_selected_model_label(
    options: Sequence[dict[str, Any]],
    selected_model: str,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Короткая подпись выбранной модели для триггера параметров."""
    return compact_model_label(selected_model_label(options, selected_model, locale))


def set_selected_model(view: ModelSelectionView, value: str) -> None:
    """Выбрать модель для следующих запусков.

    Помечает выбор ручным: иначе следующий пересчёт каталога вернул бы модель
    провайдера по умолчанию и перебил осознанный выбор пользователя.
    Несовместимый с новой моделью reasoning сбрасывается в `auto`.
    """
    view.selected_model = value
    view.model_manual = True
    view.selected_reasoning = normalize_reasoning(view.model_options, view.selected_model, view.selected_reasoning)


def select_model_by_label(view: ModelSelectionView, label: str, locale: str = DEFAULT_LOCALE) -> None:
    """Выбрать модель по подписи: Radix отдаёт текст, а запуску нужен `id`."""
    for item in view.model_options:
        if _option_label(item, locale) == label:
            # Выбор из селектора — такой же ручной, как по `id`: иначе
            # следующий пересчёт каталога перебил бы его основной моделью.
            set_selected_model(view, str(item.get('id', '') or ''))
            return


def _reasoning_levels_of(option: Any) -> tuple[str, ...]:
    """Доступные уровни модели без `auto`; пустой/неизвестный список — пусто."""
    if _optional_bool(_option_field(option, 'reasoning_supported', None)) is False:
        return ()
    raw = _option_field(option, 'reasoning_levels', ()) or ()
    if isinstance(raw, str):
        raw = (raw,)
    try:
        iterator = list(raw)
    except TypeError:
        iterator = []
    levels: list[str] = []
    for value in iterator:
        normalized = str(value or '').strip().lower()
        if normalized in SUPPORTED_REASONING_LEVELS and normalized != 'auto' and normalized not in levels:
            levels.append(normalized)
    return tuple(levels)


def available_reasoning_levels(options: Sequence[dict[str, Any]], selected_model: str) -> tuple[str, ...]:
    """Уровни reasoning, допустимые для выбранной модели.

    `auto` доступен всегда; уровни модели добавляются из её метаданных. Если
    метаданных нет или список пуст, остаётся только `auto`: неизвестная
    возможность не должна превращаться в обещание поддержки. Исключение —
    полностью пустой каталог без выбранной модели: до его загрузки работает
    прежний безопасный набор.
    """
    if not options and not selected_model:
        return REASONING_ORDER
    option = selected_model_option(options, selected_model)
    if option is None:
        return (_DEFAULT_REASONING,)
    return (_DEFAULT_REASONING, *_reasoning_levels_of(option))


def normalize_reasoning(options: Sequence[dict[str, Any]], selected_model: str, value: str) -> str:
    """Свести reasoning к допустимому уровню выбранной модели; иначе `auto`."""
    candidate = str(value or '').strip().lower()
    if candidate in available_reasoning_levels(options, selected_model):
        return candidate
    return _DEFAULT_REASONING


def select_reasoning(view: ModelSelectionView, value: str) -> None:
    """Выбрать уровень reasoning; неизвестный для модели уровень даёт `auto`."""
    view.selected_reasoning = normalize_reasoning(view.model_options, view.selected_model, value)


def reasoning_label(value: str, locale: str = DEFAULT_LOCALE) -> str:
    """Локализованная подпись уровня reasoning; неизвестное значение — `auto`."""
    normalized = str(value or '').strip().lower()
    if normalized not in SUPPORTED_REASONING_LEVELS:
        normalized = _DEFAULT_REASONING
    return resolve(f'chat.reasoning_{normalized}', locale)


def reasoning_labels(locale: str = DEFAULT_LOCALE) -> list[str]:
    """Подписи прежнего фиксированного набора уровней reasoning."""
    return [reasoning_label(value, locale) for value in REASONING_ORDER]


def reasoning_labels_for(
    options: Sequence[dict[str, Any]],
    selected_model: str,
    locale: str = DEFAULT_LOCALE,
) -> list[str]:
    """Подписи уровней выбранной модели в порядке селектора."""
    return [reasoning_label(value, locale) for value in available_reasoning_levels(options, selected_model)]


def reasoning_value_from_label(label: str, locale: str = DEFAULT_LOCALE) -> str:
    """Обратное отображение подписи селектора в raw-уровень reasoning.

    Radix возвращает локализованный текст варианта, а запуск принимает только
    сырое значение. Сырые значения тоже принимаются для вызовов из API и
    тестов; неизвестная подпись сводится к `auto`.
    """
    candidate = str(label or '').strip()
    lowered = candidate.lower()
    if lowered in SUPPORTED_REASONING_LEVELS:
        return lowered
    for value in _ALL_REASONING_ORDER:
        if reasoning_label(value, locale) == candidate:
            return value
    return _DEFAULT_REASONING


def format_context_window(value: Any) -> str:
    """Человекочитаемое контекстное окно: `128000` → `128K`, `1000000` → `1M`."""
    number = _optional_int(value)
    if number is None:
        return ''
    for unit, suffix in ((_MEGA, 'M'), (_KILO, 'K'), (_MIB, 'M'), (_KIB, 'K')):
        if number % unit == 0:
            return f'{number // unit}{suffix}'
    if number >= _MEGA:
        return f'{number / _MEGA:.1f}'.rstrip('0').rstrip('.') + 'M'
    if number >= _KILO:
        return f'{number / _KILO:.0f}K'
    return str(number)


def _tri_state_text(value: bool | None, locale: str) -> str:
    """Текст tri-state возможности: неизвестное — «нет данных», не «нет»."""
    if value is True:
        return resolve('chat.caps.yes', locale)
    if value is False:
        return resolve('chat.caps.no', locale)
    return resolve('chat.caps.no_data', locale)


def _reasoning_default_text(option: Any, locale: str) -> str:
    """Локализованная подпись reasoning по умолчанию либо «нет данных»."""
    raw = _option_field(option, 'reasoning_default', None)
    if raw is None or not str(raw).strip():
        return resolve('chat.caps.no_data', locale)
    candidate = str(raw).strip().lower()
    if candidate in SUPPORTED_REASONING_LEVELS:
        return reasoning_label(candidate, locale)
    return str(raw)


def _tools_label(locale: str) -> str:
    """Подпись инструментов из общего словаря без двоеточия-разделителя."""
    return resolve('chat.approval.tool', locale).rstrip(':').strip()


def model_option_meta(option: Any, locale: str = DEFAULT_LOCALE) -> str:
    """Короткая видимая строка возможностей для строки селектора.

    Узкий экран и тач не показывают hover-тултип, поэтому хотя бы основные
    известные возможности остаются в тексте строки. Неизвестное не выдаётся
    за отсутствие: строка пропускает такие поля и честно пишет «нет данных»,
    если не известно ничего.
    """
    if _is_auto_option(option):
        return resolve('chat.model_auto_hint', locale)
    parts: list[str] = []
    context = format_context_window(_option_field(option, 'context_window', None))
    if context:
        parts.append(context)
    vision = _optional_bool(_option_field(option, 'vision', None))
    if vision is not None:
        parts.append(f'{resolve("chat.caps.vision", locale)}: {_tri_state_text(vision, locale)}')
    tools = _optional_bool(_option_field(option, 'tools', None))
    if tools is not None:
        parts.append(f'{_tools_label(locale)}: {_tri_state_text(tools, locale)}')
    levels = _reasoning_levels_of(option)
    if levels:
        labels = ', '.join(reasoning_label(level, locale) for level in levels)
        parts.append(f'{resolve("chat.reasoning", locale)}: {labels}')
    elif _optional_bool(_option_field(option, 'reasoning_supported', None)) is True:
        parts.append(f'{resolve("chat.reasoning", locale)}: {resolve("chat.caps.no_data", locale)}')
    if not parts:
        return resolve('chat.caps.no_data', locale)
    return ' · '.join(parts)


def model_capabilities_text(option: Any, locale: str = DEFAULT_LOCALE) -> str:
    """Полная hover-подсказка о возможностях модели на языке интерфейса."""
    no_data = resolve('chat.caps.no_data', locale)
    if option is None:
        return no_data
    if _is_auto_option(option):
        return resolve('chat.model_auto_hint', locale)
    context = format_context_window(_option_field(option, 'context_window', None)) or no_data
    vision = _optional_bool(_option_field(option, 'vision', None))
    tools = _optional_bool(_option_field(option, 'tools', None))
    reasoning_supported = _optional_bool(_option_field(option, 'reasoning_supported', None))
    levels = _reasoning_levels_of(option)
    if levels:
        levels_text = ', '.join(reasoning_label(level, locale) for level in levels)
    elif reasoning_supported is False:
        levels_text = resolve('chat.caps.no', locale)
    else:
        levels_text = no_data
    default_text = _reasoning_default_text(option, locale)
    toggle_raw = _optional_bool(_option_field(option, 'reasoning_toggle', False))
    if reasoning_supported is None and not levels:
        toggle_text = no_data
    else:
        toggle_text = resolve('chat.caps.yes' if toggle_raw is True else 'chat.caps.no', locale)
    source_raw = str(_option_field(option, 'reasoning_source', '') or '').strip()
    reasoning_text = (
        f'{resolve("chat.reasoning", locale)}: {levels_text} · '
        f'{resolve("chat.caps.default", locale)}: {default_text} · '
        f'{resolve("chat.caps.toggle", locale)}: {toggle_text}'
    )
    if source_raw:
        reasoning_text = f'{reasoning_text} · {source_raw}'
    return ' · '.join(
        (
            f'{resolve("chat.inspector.tab_params", locale)}: {context}',
            f'{resolve("chat.caps.vision", locale)}: {_tri_state_text(vision, locale)}',
            f'{_tools_label(locale)}: {_tri_state_text(tools, locale)}',
            reasoning_text,
        )
    )


def model_option_views(options: Sequence[dict[str, Any]], locale: str = DEFAULT_LOCALE) -> list[dict[str, str]]:
    """JSON-строки для `rx.foreach` в low-level селекторе модели.

    Готовая локализованная строка меты и полная hover-подсказка считаются на
    сервере: компоненту не нужно форматировать контекстное окно в JS.
    """
    views: list[dict[str, str]] = []
    for item in options:
        option_id = str(_option_field(item, 'id', '') or '')
        label = _option_label(item, locale)
        brand = str(_option_field(item, 'brand', '') or '').strip()
        views.append(
            {
                'id': option_id,
                'label': label,
                'value': label,
                'compact_label': compact_model_label(label),
                'brand': brand,
                'meta': model_option_meta(item, locale),
                'capabilities': model_capabilities_text(item, locale),
            }
        )
    return views


def selected_model_capabilities(
    options: Sequence[dict[str, Any]],
    selected_model: str,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Полная подсказка возможностей выбранной модели; пусто — каталог не загружен."""
    option = selected_model_option(options, selected_model)
    if option is None:
        return ''
    return model_capabilities_text(option, locale)


def provider_from_model_id(model_id: str) -> str:
    """Провайдер выбранной модели: идентификатор имеет вид `<provider>:<model>`."""
    return model_id.split(':', 1)[0] if ':' in model_id else ''
