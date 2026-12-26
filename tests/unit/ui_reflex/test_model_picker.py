"""Выбор модели и reasoning: метаданные, бренды, hover и динамические уровни."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import reflex as rx
from tests.support.storage import InMemoryUserLLMProviderRepository

from src.application.llm.capabilities import ALLOWED_REASONING_EFFORTS
from src.application.llm.dto import AUTO_MODEL_ID, ModelOptionView
from src.application.llm.service import UserLLMProviderService
from src.ui_reflex.chat import models as chat_models
from src.ui_reflex.chat.composer import _mode_menu, _model_option_row
from src.ui_reflex.chat.models import (
    REASONING_ORDER,
    available_reasoning_levels,
    compact_selected_model_label,
    format_context_window,
    load_model_options,
    model_capabilities_text,
    model_labels,
    model_option_meta,
    model_option_views,
    normalize_reasoning,
    reasoning_label,
    reasoning_labels_for,
    reasoning_value_from_label,
    select_model_by_label,
    select_reasoning,
    selected_model_capabilities,
    selected_model_label,
    set_selected_model,
)
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.brand_icons import BRAND_ICON_IDS, brand_icon
from src.ui_reflex.i18n import CATALOGS, resolve

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    """Плоское дерево компонента с раскрытыми unicode-пропусками."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'props' and isinstance(value, (list, tuple)):
                    chunks.extend(str(item) for item in value)
                else:
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _chat() -> ChatState:
    """Свежий `ChatState` без Reflex-инициализации подсостояний."""
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]


class _View:
    """Минимальное состояние, которое меняет загрузчик/выбор модели."""

    def __init__(self, *, selected_reasoning: str = 'auto') -> None:
        self.model_options: list[dict[str, Any]] = []
        self.selected_model = ''
        self.selected_reasoning = selected_reasoning
        self.model_notice = ''
        self.model_manual = False


class _Service:
    def __init__(self, options: list[Any]) -> None:
        self._options = options

    async def catalog(self, *, user_id: str) -> list[Any]:
        del user_id
        return list(self._options)


class _Container:
    def __init__(self, service: Any) -> None:
        self.user_llm_service = service


def _option(**overrides: Any) -> dict[str, Any]:
    option: dict[str, Any] = {
        'id': 'qwen:qwen3',
        'label': 'Qwen · qwen3',
        'preferred': 'true',
        'brand': 'qwen',
        'context_window': 128000,
        'vision': True,
        'tools': None,
        'reasoning_supported': True,
        'reasoning_levels': ['low', 'medium', 'high'],
        'reasoning_default': 'medium',
        'reasoning_toggle': True,
        'reasoning_budget': [1024, 8192],
        'reasoning_source': 'manual',
    }
    option.update(overrides)
    return option


def _auto_option() -> dict[str, Any]:
    """Сериализованная синтетическая auto-опция, как её присылает сервис."""
    return _option(
        id=AUTO_MODEL_ID,
        label=AUTO_MODEL_ID,
        preferred='',
        brand='',
        context_window=None,
        vision=None,
        tools=None,
        reasoning_supported=True,
        reasoning_levels=['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'],
        reasoning_default='auto',
        reasoning_toggle=False,
        reasoning_budget=None,
        reasoning_source='',
    )


async def test_auto_model_option_comes_from_service_with_localized_label_and_hint() -> None:
    """Сервис отдаёт auto-опцию, а UI показывает локализованную подпись и честную подсказку."""
    # Arrange
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        builtin_models={'ollama': 'qwen3:8b'},
        auto_model_enabled=True,
    )
    view = _View()

    # Act
    await load_model_options(view, _Container(service), user_id='usr-1', locale='ru')

    # Assert
    assert view.selected_model == AUTO_MODEL_ID
    assert view.model_options[0]['id'] == AUTO_MODEL_ID
    ru_view = model_option_views(view.model_options, 'ru')[0]
    en_view = model_option_views(view.model_options, 'en')[0]
    assert ru_view['label'] == resolve('chat.model_auto', 'ru') == 'Лучший (авто)'
    assert ru_view['value'] == ru_view['label']
    assert ru_view['brand'] == ''
    assert ru_view['meta'] == resolve('chat.model_auto_hint', 'ru')
    assert ru_view['capabilities'] == resolve('chat.model_auto_hint', 'ru')
    assert en_view['label'] == resolve('chat.model_auto', 'en') == 'Best (auto)'
    assert en_view['value'] == 'Best (auto)'
    assert en_view['meta'] == resolve('chat.model_auto_hint', 'en')
    assert en_view['capabilities'] == resolve('chat.model_auto_hint', 'en')
    assert model_labels(view.model_options, 'ru')[0] == 'Лучший (авто)'
    assert selected_model_label(view.model_options, AUTO_MODEL_ID, 'ru') == 'Лучший (авто)'
    assert compact_selected_model_label(view.model_options, AUTO_MODEL_ID, 'ru') == 'Лучший (авто)'
    levels = available_reasoning_levels(view.model_options, AUTO_MODEL_ID)
    assert levels[0] == 'auto'
    assert set(levels) == ALLOWED_REASONING_EFFORTS
    labels = reasoning_labels_for(view.model_options, AUTO_MODEL_ID, 'en')
    assert labels[0] == 'Auto'
    assert len(labels) == len(levels)


def test_state_auto_model_sends_auto_mode_and_keeps_reasoning_choice() -> None:
    """Выбранный «Лучший (авто)» уходит в `modes.model`, reasoning нормализуется."""
    # Arrange
    state = _chat()
    state.locale = 'ru'
    state.model_options = [_auto_option()]
    state.selected_model = AUTO_MODEL_ID
    state.selected_reasoning = 'auto'

    # Act / Assert
    assert state.selected_model_label == 'Лучший (авто)'
    assert state.selected_model_compact_label == 'Лучший (авто)'
    assert state.selected_model_capabilities == resolve('chat.model_auto_hint', 'ru')
    assert state.reasoning_order[0] == 'auto'
    assert set(state.reasoning_order) == ALLOWED_REASONING_EFFORTS
    assert state.reasoning_labels[0] == resolve('chat.reasoning_auto', 'ru')
    assert 'Высокая' in state.reasoning_labels
    assert state._turn_modes() == {'model': AUTO_MODEL_ID, 'reasoning': 'auto'}

    state.select_reasoning_label('Высокая')
    assert state.selected_reasoning == 'high'
    assert state._turn_modes()['reasoning'] == 'high'
    state.select_reasoning_label('Авто')
    assert state._turn_modes()['reasoning'] == 'auto'


def test_auto_model_selection_by_localized_label_marks_manual_and_survives_locale_switch() -> None:
    """Подпись auto выбирается по локализованному тексту и переводится при смене языка."""
    # Arrange
    state = _chat()
    state.locale = 'ru'
    state.model_options = [_auto_option(), _option()]
    state.selected_model = 'qwen:qwen3'
    state.model_manual = False
    state.selected_reasoning = 'high'

    # Act
    state.select_model_label('Лучший (авто)')

    # Assert
    assert state.selected_model == AUTO_MODEL_ID
    assert state.model_manual is True
    assert state.selected_reasoning == 'high'
    assert state._turn_modes() == {'model': AUTO_MODEL_ID, 'reasoning': 'high'}

    state.locale = 'en'
    assert state.selected_model_label == 'Best (auto)'
    state.select_model_label('Best (auto)')
    assert state.selected_model == AUTO_MODEL_ID


async def test_auto_model_choice_survives_catalog_reload() -> None:
    """Ручной выбор auto не сбрасывается на preferred-модель провайдера."""
    # Arrange
    view = _View()
    view.model_options = [_auto_option(), _option()]
    view.selected_model = AUTO_MODEL_ID
    view.model_manual = True
    view.selected_reasoning = 'high'

    # Act
    await load_model_options(view, _Container(_Service([_auto_option(), _option()])), user_id='usr-1', locale='ru')

    # Assert
    assert view.selected_model == AUTO_MODEL_ID
    assert view.selected_reasoning == 'high'


async def test_auto_model_falls_back_when_option_disappears() -> None:
    """Выключат gearshift — сохранённый auto заменяется preferred/first."""
    # Arrange
    view = _View()
    view.model_options = [_auto_option()]
    view.selected_model = AUTO_MODEL_ID
    view.model_manual = True
    view.selected_reasoning = 'high'
    fallback = _option(id='qwen:qwen3', reasoning_levels=['low'])

    # Act
    await load_model_options(view, _Container(_Service([fallback])), user_id='usr-1', locale='ru')

    # Assert
    assert view.selected_model == 'qwen:qwen3'
    assert view.selected_reasoning == 'auto'


async def test_load_model_options_serializes_capabilities_as_json_primitives() -> None:
    """Метаданные capability сохраняются в `model_options` JSON-примитивами."""
    # Arrange
    view = _View(selected_reasoning='high')
    item = ModelOptionView(
        id='qwen:qwen3',
        label='Qwen · qwen3',
        preferred=True,
        brand='qwen',
        context_window=128000,
        vision=True,
        tools=None,
        reasoning_supported=True,
        reasoning_levels=('low', 'medium', 'high'),
        reasoning_default='medium',
        reasoning_toggle=True,
        reasoning_budget=(1024, 8192),
        reasoning_source='manual',
    )

    # Act
    await load_model_options(view, _Container(_Service([item])), user_id='usr-1', locale='ru')

    # Assert
    assert view.selected_model == 'qwen:qwen3'
    assert view.selected_reasoning == 'high'
    stored = view.model_options[0]
    assert stored['brand'] == 'qwen'
    assert stored['context_window'] == 128000
    assert stored['vision'] is True
    assert stored['tools'] is None
    assert stored['reasoning_supported'] is True
    assert stored['reasoning_levels'] == ['low', 'medium', 'high']
    assert stored['reasoning_default'] == 'medium'
    assert stored['reasoning_toggle'] is True
    assert stored['reasoning_budget'] == [1024, 8192]
    assert stored['reasoning_source'] == 'manual'
    frozen = json.dumps(stored, sort_keys=True)
    assert 'ModelOptionView' not in frozen
    assert 'tuple' not in frozen


async def test_load_model_options_tolerates_old_option_without_capabilities() -> None:
    """Старый DTO без новых полей не падает и не объявляет возможности ложными."""
    # Arrange
    view = _View(selected_reasoning='high')
    legacy = SimpleNamespace(id='ollama:qwen3:8b', label='Ollama · qwen3:8b', preferred=False)

    # Act
    await load_model_options(view, _Container(_Service([legacy])), user_id='usr-1', locale='ru')

    # Assert
    stored = view.model_options[0]
    assert stored['id'] == 'ollama:qwen3:8b'
    assert stored['brand'] == ''
    assert stored['context_window'] is None
    assert stored['vision'] is None
    assert stored['tools'] is None
    assert stored['reasoning_supported'] is None
    assert stored['reasoning_levels'] == []
    assert stored['reasoning_default'] is None
    assert stored['reasoning_toggle'] is False
    assert stored['reasoning_budget'] is None
    assert stored['reasoning_source'] == ''
    # Модель не объявила уровни — несовместимый high сбрасывается в auto.
    assert view.selected_reasoning == 'auto'


def test_reasoning_levels_follow_model_capabilities_and_unknown_means_auto_only() -> None:
    """Доступные уровни = auto + объявленные моделью; пустой список — только auto."""
    # Arrange
    options = [
        _option(id='qwen:qwen3', reasoning_levels=['low', 'medium', 'high']),
        _option(id='plain:model', reasoning_levels=[], reasoning_supported=None),
        _option(id='off:model', reasoning_levels=['high'], reasoning_supported=False),
    ]

    # Act / Assert
    assert available_reasoning_levels(options, 'qwen:qwen3') == ('auto', 'low', 'medium', 'high')
    assert available_reasoning_levels(options, 'plain:model') == ('auto',)
    assert available_reasoning_levels(options, 'off:model') == ('auto',)
    assert available_reasoning_levels(options, 'missing:model') == ('auto',)
    assert reasoning_labels_for(options, 'qwen:qwen3', 'ru') == ['Авто', 'Низкая', 'Средняя', 'Высокая']
    assert reasoning_labels_for(options, 'qwen:qwen3', 'en') == ['Auto', 'Low', 'Medium', 'High']
    assert normalize_reasoning(options, 'plain:model', 'high') == 'auto'


def test_reasoning_labels_cover_new_values_in_both_locales() -> None:
    """Новые уровни (none…max) имеют локализованные подписи и обратное отображение."""
    values = ('auto', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
    for locale in ('ru', 'en'):
        for value in values:
            label = reasoning_label(value, locale)
            assert label == CATALOGS[locale][f'chat.reasoning_{value}']
            assert reasoning_value_from_label(label, locale) == value
            assert reasoning_value_from_label(value, locale) == value
    assert reasoning_label('unknown', 'ru') == CATALOGS['ru']['chat.reasoning_auto']


def test_select_model_resets_incompatible_reasoning_and_catalog_reload_normalizes() -> None:
    """Смена модели сбрасывает уровень, которого нет у новой модели."""
    # Arrange
    options = [
        _option(id='first:a', label='First · a', reasoning_levels=['low', 'high'], preferred='true'),
        _option(id='second:b', label='Second · b', reasoning_levels=['medium'], preferred=''),
    ]
    view = _View(selected_reasoning='high')
    view.model_options = options
    view.selected_model = 'first:a'

    # Act: ручной выбор другой модели по подписи.
    select_model_by_label(view, 'Second · b')

    # Assert: high не поддерживается second:b -> auto.
    assert view.selected_model == 'second:b'
    assert view.selected_reasoning == 'auto'

    # Act: выбор допустимого уровня и смена на модель без него.
    select_reasoning(view, 'medium')
    assert view.selected_reasoning == 'medium'
    set_selected_model(view, 'first:a')
    assert view.selected_model == 'first:a'
    assert view.selected_reasoning == 'auto'


async def test_catalog_reload_resets_reasoning_for_new_selected_model() -> None:
    """После перезагрузки каталога несовместимый reasoning становится `auto`."""
    # Arrange
    view = _View(selected_reasoning='medium')
    view.model_options = [_option(id='second:b', reasoning_levels=['medium'])]
    view.selected_model = 'second:b'
    view.model_manual = True
    catalog = [_option(id='second:b', reasoning_levels=['low'])]

    # Act
    await load_model_options(view, _Container(_Service(catalog)), user_id='usr-1', locale='ru')

    # Assert
    assert view.selected_model == 'second:b'
    assert view.selected_reasoning == 'auto'


def test_model_capabilities_and_meta_keep_tri_state_unknown() -> None:
    """Неизвестные возможности пишутся как «нет данных», а не как «нет»."""
    # Arrange
    unknown = _option(
        context_window=None,
        vision=None,
        tools=None,
        reasoning_supported=None,
        reasoning_levels=[],
        reasoning_default=None,
        reasoning_toggle=False,
        reasoning_budget=None,
        reasoning_source='',
    )
    known = _option(
        vision=True,
        tools=False,
        reasoning_levels=['low', 'medium', 'high'],
        reasoning_default='medium',
        reasoning_source='live_api',
    )

    # Act
    unknown_text = model_capabilities_text(unknown, 'ru')
    known_text = model_capabilities_text(known, 'ru')

    # Assert
    no_data = resolve('chat.caps.no_data', 'ru')
    no = resolve('chat.caps.no', 'ru')
    context_label = resolve('chat.inspector.tab_params', 'ru')
    vision_label = resolve('chat.caps.vision', 'ru')
    tools_label = resolve('chat.approval.tool', 'ru').rstrip(':').strip()
    assert f'{context_label}: {no_data}' in unknown_text
    assert f'{vision_label}: {no_data}' in unknown_text
    assert f'{tools_label}: {no_data}' in unknown_text
    assert f'{vision_label}: {no} ·' not in unknown_text
    assert model_option_meta(unknown, 'ru') == no_data

    assert f'{context_label}: 128K' in known_text
    assert f'{vision_label}: {resolve("chat.caps.yes", "ru")}' in known_text
    assert f'{tools_label}: {no}' in known_text
    assert '128K' in model_option_meta(known, 'ru')
    assert no_data not in model_option_meta(known, 'ru')


def test_format_context_window_is_human_readable() -> None:
    """Контекстное окно показывается как 128K/1M, пустое — пусто."""
    assert format_context_window(128_000) == '128K'
    assert format_context_window(1_000_000) == '1M'
    assert format_context_window(131_072) == '128K'
    assert format_context_window(32_768) == '32K'
    assert format_context_window(None) == ''
    assert format_context_window('bad') == ''


def test_state_reasoning_labels_are_dynamic_and_turn_modes_send_safe_level() -> None:
    """Computed-переменные и `_turn_modes` зависят от выбранной модели."""
    # Arrange
    state = _chat()
    state.locale = 'ru'
    state.model_options = [
        _option(id='qwen:qwen3', reasoning_levels=['low', 'medium', 'high']),
        _option(id='second:b', reasoning_levels=['low']),
    ]
    state.selected_model = 'qwen:qwen3'

    # Act / Assert: динамические подписи и выбор локализованного уровня.
    assert state.reasoning_order == ['auto', 'low', 'medium', 'high']
    assert state.reasoning_labels == ['Авто', 'Низкая', 'Средняя', 'Высокая']
    state.select_reasoning_label('Средняя')
    assert state.selected_reasoning == 'medium'
    assert state.selected_reasoning_label == 'Средняя'
    assert state._turn_modes()['reasoning'] == 'medium'

    # Act / Assert: смена модели на несовместимую сбрасывает уровень.
    state.set_selected_model('second:b')
    assert state.selected_reasoning == 'auto'
    assert state.reasoning_labels == ['Авто', 'Низкая']
    state.selected_reasoning = 'high'
    assert state._turn_modes()['reasoning'] == 'auto'

    # Act / Assert: язык меняет подписи, не raw-значение.
    state.select_reasoning_label('Низкая')
    state.locale = 'en'
    assert state.reasoning_labels == ['Auto', 'Low']
    assert state.selected_reasoning == 'low'


def test_model_option_views_carry_brand_meta_and_hover_capabilities() -> None:
    """View для `rx.foreach` несёт id/label/бренд, видимую мету и hover-подсказку."""
    views = model_option_views([_option()], 'ru')
    assert len(views) == 1
    view = views[0]
    assert view['id'] == 'qwen:qwen3'
    assert view['value'] == view['label'] == 'Qwen · qwen3'
    assert view['brand'] == 'qwen'
    assert '128K' in view['meta']
    assert '128K' in view['capabilities']
    assert resolve('chat.caps.no_data', 'ru') in view['capabilities']
    assert view['capabilities'] == selected_model_capabilities([_option()], 'qwen:qwen3', 'ru')


def test_composer_uses_low_level_model_select_and_keeps_reasoning_contract() -> None:
    """Композер собирает модель через root/trigger/content/item с брендом и hover."""
    menu = _mode_menu(show_label=True)
    markup = _markup(menu)

    for marker in (
        'RadixThemesSelect.Root',
        'RadixThemesSelect.Trigger',
        'RadixThemesSelect.Content',
        'RadixThemesSelect.Item',
        'data-model-select',
        'data-reasoning-select',
        'data-model-option',
        'data-model-brand',
        'data-model-capabilities',
        'data-brand-icon',
        'model_option_views',
        'selected_model_brand',
        'selected_model_label',
        'selected_model_compact_label',
        'selected_reasoning_label',
        'reasoning_labels',
        'select_reasoning_label',
    ):
        assert marker in markup, marker
    assert 'set_selected_reasoning' not in markup
    source = _composer_source()
    assert 'rx.select.root(' in source
    assert 'rx.select.trigger(' in source
    assert 'rx.select.content(' in source
    assert 'rx.select.item(' in source


def _composer_source() -> str:
    """Исходник композера: low-level select вместо high-level `rx.select`."""
    return (Path(__file__).resolve().parents[3] / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(
        encoding='utf-8'
    )


def test_model_option_row_shows_brand_label_meta_and_hover_content() -> None:
    """Строка модели: SVG-бренд, подпись, видимая мета и тултип с возможностями."""
    view = model_option_views([_option(context_window=1_000_000)], 'ru')[0]
    rendered = _markup(_model_option_row(view))

    for marker in (
        '"data-model-option":"qwen:qwen3"',
        '"data-model-brand":"qwen"',
        'data-model-capabilities',
        '1M',
        'Qwen · qwen3',
        'RadixThemesTooltip',
        'title:',
        '"svg"',
        'data-brand-icon',
        'd:"',
    ):
        assert marker in rendered, marker
    assert f'{resolve("chat.inspector.tab_params", "ru")}: 1M' in rendered


def test_brand_icons_are_local_monochrome_svgs_with_generic_fallback() -> None:
    """Каждый канонический бренд и алиас даёт inline SVG без внешних ссылок."""
    for brand in (*BRAND_ICON_IDS, 'claude', 'gemini', 'llama', 'kimi', 'glm', 'grok'):
        rendered = _markup(brand_icon(brand))
        assert '"svg"' in rendered
        assert 'aria-hidden' in rendered
        assert 'currentColor' in rendered
        assert 'd:"' in rendered
        assert 'http' not in rendered
    generic = _markup(brand_icon('unknown-brand'))
    assert '"data-brand-icon":"generic"' in generic
    assert '"data-brand-icon":"generic"' in _markup(brand_icon(None))


def test_new_catalog_keys_have_ru_en_parity() -> None:
    """Новые ключи reasoning/model_caps/fork есть в обеих локалях."""
    keys = [
        'chat.model_auto',
        'chat.model_auto_hint',
        *(f'chat.reasoning_{value}' for value in ('auto', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')),
        *(
            f'chat.caps.{name}'
            for name in (
                'default',
                'no',
                'no_data',
                'toggle',
                'vision',
                'yes',
            )
        ),
        *(
            f'chat.fork.{name}'
            for name in (
                'action',
                'messages',
                'origin',
            )
        ),
    ]
    for key in keys:
        assert key in CATALOGS['ru'], key
        assert key in CATALOGS['en'], key
        assert CATALOGS['ru'][key].strip()
        assert CATALOGS['en'][key].strip()
    # Прежний фиксированный контракт селектора сохранён.
    assert REASONING_ORDER == ('auto', 'low', 'high')
    assert chat_models.REASONING_LEVELS


def test_brand_icon_variable_renders_all_aliases() -> None:
    """Бренд из `Var` (строка состояния) разрешается через `rx.match`."""
    var = rx.Var.create('claude')
    rendered = _markup(brand_icon(var))
    assert 'data-brand-icon' in rendered
    assert 'anthropic' in rendered
    assert '"svg"' in rendered


def test_mode_menu_accessible_names_include_selected_model_and_reasoning() -> None:
    """Доступные имена селекторов включают выбранные значения, описание — через aria-describedby."""
    markup = _markup(_mode_menu(show_label=True))

    assert '"aria-describedby":"model-capabilities-chatstate"' in markup
    assert 'aria-description' not in markup
    assert 'id:"model-capabilities-chatstate"' in markup
    model_aria = [line for line in markup.splitlines() if '"aria-label"' in line and 'model_select_aria_label' in line]
    reasoning_aria = [
        line for line in markup.splitlines() if '"aria-label"' in line and 'reasoning_select_aria_label' in line
    ]
    assert model_aria, 'имя выбора модели должно включать выбранную модель'
    assert reasoning_aria, 'имя выбора reasoning должно включать выбранный уровень'
    state = _chat()
    state.locale = 'ru'
    state.model_options = [_option()]
    state.selected_model = 'qwen:qwen3'
    state.selected_reasoning = 'high'
    assert state.model_select_aria_label == f'{resolve("chat.model", "ru")}: Qwen · qwen3'
    assert state.reasoning_select_aria_label == f'{resolve("chat.reasoning", "ru")}: Высокая'
