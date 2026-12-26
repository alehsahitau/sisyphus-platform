"""Контракт темы и семантических токенов UI.

Проверяем три вещи: адаптер отдаёт те же значения, что описаны в конфиге;
закрытые списки палитр/акцентов совместимы с установленным Reflex; в
компонентах не осталось прямых `var(--...)` и shell-размеров.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any, cast, get_args

import pytest
import reflex as rx

from src.infrastructure.config.ui import AccentColor, ColorToken, Palette, Shade, TokenName, UiConfig
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import (
    BORDERS,
    BRAND,
    COMPONENTS,
    FOCUS,
    ICONS,
    LAYERS,
    LAYOUT,
    MOTION,
    RADII,
    SIZES,
    SPACE,
    TYPE,
    UI,
)
from src.ui_reflex.design.markdown import markdown_component_map, markdown_style
from src.ui_reflex.design.theme import (
    accent_scale_css,
    build_theme,
    composer_field_css,
    dark_tokens_css,
    geometry_style,
    motion_style,
    page_background_css,
    radius_style,
    shadow_style,
    token_style,
    token_value,
)
from src.ui_reflex.design.tokens import ELEVATION, TOKENS, VAR_PREFIX, css_var
from src.ui_reflex.workspace.navigation import SHORTCUT_SECTIONS

_ROOT = Path(__file__).resolve().parents[3]

_WORKSPACE_COMPONENTS = sorted((_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('*.py'))

_CHAT_COMPONENTS = sorted((_ROOT / 'src' / 'ui_reflex' / 'chat').glob('components*.py'))
_SHELL_COMPONENTS = sorted((_ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components').glob('shell*.py'))


def _workspace_component_source() -> str:
    """Исходники компонентов workspace одним текстом для проверок контракта разметки."""
    return '\n'.join(path.read_text(encoding='utf-8') for path in _WORKSPACE_COMPONENTS)


def _chat_component_source() -> str:
    """Исходники секций чата одним текстом для проверок контракта разметки."""
    return '\n'.join(path.read_text(encoding='utf-8') for path in _CHAT_COMPONENTS)


def _shell_component_source() -> str:
    """Исходники секций оболочки одним текстом для проверок контракта разметки."""
    return '\n'.join(path.read_text(encoding='utf-8') for path in _SHELL_COMPONENTS)


def _literal(value: Any) -> Any:
    """Достать литеральное значение из Var (Reflex оборачивает props в Var)."""
    return getattr(value, '_var_value', value)


def _render_nodes(node: Any) -> list[dict[str, Any]]:
    """Плоский список узлов рендера для структурных проверок props."""
    if not isinstance(node, dict):
        return []
    found = [node]
    for child in node.get('children', []) or []:
        found.extend(_render_nodes(child))
    for branch in ('true_value', 'false_value'):
        found.extend(_render_nodes(node.get(branch)))
    return found


@pytest.mark.parametrize('palette', get_args(Palette))
def test_palette_supported_by_installed_reflex(palette: Palette) -> None:
    """Каждая палитра токенов разрешается установленной версией Reflex."""
    for shade in get_args(Shade):
        assert f'{rx.color(palette, shade)}' == f'var(--{palette}-{shade})'


@pytest.mark.parametrize('accent', get_args(AccentColor))
def test_accent_color_supported_by_installed_reflex(accent: AccentColor) -> None:
    """Список акцентов совпадает с проверяемым Reflex (иначе — TypeError)."""
    theme = rx.theme(accent_color=accent)

    # 0.12-стаб `Theme` не объявляет prop `accent_color`, runtime его хранит.
    assert _literal(cast('Any', theme).accent_color) == accent


def test_theme_reflects_config() -> None:
    """`build_theme` передаёт значения конфигурации без преобразований."""
    ui = UiConfig()
    theme: Any = build_theme(ui)

    assert _literal(theme.appearance) == ui.theme.appearance
    assert _literal(theme.accent_color) == ui.theme.accent_color
    assert _literal(theme.gray_color) == ui.theme.gray_color
    assert _literal(theme.radius) == ui.theme.radius
    assert _literal(theme.scaling) == ui.theme.scaling
    assert _literal(theme.panel_background) == ui.theme.panel_background
    assert _literal(theme.has_background) == ui.theme.has_background


def test_token_style_covers_registry() -> None:
    """CSS-переменные покрывают весь закрытый словарь токенов."""
    ui = UiConfig()
    style = token_style(ui)

    assert set(style) == {f'{VAR_PREFIX}{name.value.replace("_", "-")}' for name in TokenName}
    assert style['--sis-text-primary'] == '#293039'
    # Знак и действие — разные роли: коралл знака не равен кораллу действия,
    # текст на знаке читается через `on_brand`.
    assert style['--sis-accent-brand'] == '#FA573E'
    assert style['--sis-on-brand'] == '#20262D'
    assert style['--sis-accent-solid'] == '#C6331B'
    assert style['--sis-accent-text'] == '#C6331B'
    assert style['--sis-on-accent'] == '#FFFFFF'
    # Фон сообщения, выделение и активный пункт — разные нейтральные роли.
    assert style['--sis-message-user-bg'] == '#E9EDF4'
    assert style['--sis-selection-bg'] == '#DCE3EC'
    assert style['--sis-nav-active-bg'] == '#FFF1ED'
    assert style['--sis-focus-ring'] == '#3E4552'


def test_token_value_resolves_radix_reference() -> None:
    """Radix-токен превращается в CSS-переменную, HEX остаётся литералом."""
    assert token_value(ColorToken.model_validate('gray.12')) == 'var(--gray-12)'
    assert token_value(ColorToken.model_validate('#FA573E@#FF7A61')) == '#FA573E'


def test_accent_scale_css_uses_accessible_brand_fill() -> None:
    """Заливка Radix-акцента заменяется бренд-цветом в обеих темах."""
    css = accent_scale_css(UiConfig())

    assert css.startswith('.radix-themes.radix-themes{')
    assert '--accent-9:#C6331B' in css
    assert '--accent-10:#A82A15' in css
    assert '--accent-11:#C6331B' in css
    assert '--accent-contrast:#FFFFFF' in css
    assert '--accent-indicator:#C6331B' in css
    assert '--accent-track:#FFF1ED' in css
    # Мягкие варианты: текст из alpha-11, заливка из alpha-3; иначе Radix
    # оставляет свою шкалу и soft-элементы не добирают AA.
    assert '--accent-a11:#C6331B' in css
    assert '--accent-a3:#FFF1ED' in css
    # Фокус: часть контролов рисует кольцо прямо из accent-8.
    assert '--accent-8:#3E4552' in css
    assert '.radix-themes.radix-themes.dark{' in css
    assert '--accent-9:#FF7A61' in css
    assert '--accent-contrast:#1B1F24' in css


def test_shadow_style_declares_elevation_scale() -> None:
    """Тени объявляются переменными, а компоненты ссылаются на них."""
    ui = UiConfig()
    style = shadow_style(ui)

    assert style == {
        '--sis-shadow-card': ui.shadows.card,
        '--sis-shadow-raised': ui.shadows.raised,
    }
    assert ELEVATION.card == 'var(--sis-shadow-card)'
    assert ELEVATION.raised == 'var(--sis-shadow-raised)'
    # Тени не смешиваются со словарём цветов: полнота `TokenVars` проверяется
    # отдельно, а `--sis-shadow-*` объявляется своим адаптером.
    assert not set(style) & set(token_style(ui))


def test_radius_style_assigns_scale_to_radix_controls() -> None:
    """Radix-контролы получают нашу шкалу: кнопки/бейджи 8, карточки 16.

    `theme.radius` выражает только шаги Radix (large = 6), а `full` — это
    9999 px, то есть пилюли; без явного правила кнопки и бейджи расходятся с
    шкалой 8/16/24.
    """
    ui = UiConfig()
    style = radius_style(ui)

    assert style == {
        '.rt-Button': {'borderRadius': '8px'},
        '.rt-Badge': {'borderRadius': '8px'},
        '.rt-Card': {'borderRadius': '16px'},
        '.rt-TextFieldRoot': {'borderRadius': '8px'},
        '.rt-SelectTrigger': {'borderRadius': '8px'},
        '.rt-TabsTrigger': {'borderRadius': '8px'},
        '.rt-SegmentedControlRoot': {'borderRadius': '8px'},
        '.rt-BaseDialogContent': {'borderRadius': '16px'},
        '.rt-PopoverContent': {'borderRadius': '16px'},
        '.rt-SelectContent': {'borderRadius': '16px'},
        '.rt-DropdownMenuContent': {'borderRadius': '16px'},
        '.rt-HoverCardContent': {'borderRadius': '16px'},
    }
    app = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')
    assert 'radius_style(UI)' in app


def test_status_badge_uses_control_radius() -> None:
    """Бейдж держит радиус контрола, а не 4.5 px от `theme.radius = 'large'`."""
    from src.ui_reflex.design.badges import status_badge  # noqa: PLC0415 - модуль тянет шкалу из конфига

    rendered: dict[str, Any] = status_badge('готово').render()
    props = [prop for prop in rendered['props'] if isinstance(prop, str)]

    assert any('["borderRadius"] : "8px"' in prop for prop in props)


def test_page_background_uses_surface_page_token() -> None:
    """Холст документа красит `surface_page` из конфига в обеих темах."""
    ui = UiConfig()
    css = page_background_css(ui)

    # Холст красит только корневой узел темы: портал Radix не должен получать
    # светлый фон в тёмной теме.
    assert css.startswith('.radix-themes.radix-themes[data-is-root-theme="true"]{background-color:#F3F5F8}')
    assert '.radix-themes.radix-themes.dark[data-is-root-theme="true"]{background-color:#0B0D10}' in css


def test_motion_stylesheet_is_wired_and_respects_reduced_motion() -> None:
    """Входная анимация welcome берёт длительность из конфига и выключается настройкой."""
    motion = (_ROOT / 'assets' / 'motion.css').read_text(encoding='utf-8')
    reduced = (_ROOT / 'assets' / 'reduced-motion.css').read_text(encoding='utf-8')
    app = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')

    assert '@keyframes welcome-in' in motion
    assert '.welcome-in' in motion
    # 400 ms и кривая живут в конфиге, а asset ссылается на переменную.
    assert 'var(--sis-motion-slow)' in motion
    assert 'var(--sis-motion-easing)' in motion
    assert '400ms' not in motion
    assert 'motion_style(UI)' in app
    assert 'geometry_style(UI)' in app
    assert '/motion.css' in app
    assert '.welcome-in' in reduced
    assert 'animation: none' in reduced
    assert '64px' not in motion
    assert '8px' not in motion
    # Кнопка «Вниз» больше не отсчитывается от дока композера.
    assert 'var(--sis-size-composer)' not in motion
    assert '--sis-composer-offset' not in motion
    assert 'var(--sis-space-sm)' in motion


def test_geometry_style_feeds_static_assets_from_config() -> None:
    """Ассеты берут толщину, радиусы и размеры из объявленных переменных."""
    ui = UiConfig()
    style = geometry_style(ui)
    anchors = (_ROOT / 'assets' / 'anchors.css').read_text(encoding='utf-8')

    assert style == {
        '--sis-border-hairline': ui.borders.hairline,
        '--sis-border-focus': ui.borders.focus,
        '--sis-border-accent': ui.borders.accent,
        '--sis-radius-control': ui.radii.control,
        '--sis-radius-card': ui.radii.card,
        '--sis-radius-pill': ui.radii.pill,
        '--sis-space-xs': ui.spacing.gap_xs,
        '--sis-space-sm': ui.spacing.gap_sm,
        '--sis-size-composer': ui.sizes.composer_height,
        '--sis-size-row': ui.sizes.row,
    }
    assert 'var(--sis-border-accent)' in anchors
    assert 'var(--sis-motion-fast)' in anchors
    assert 'var(--sis-motion-easing)' in anchors
    assert '3px' not in anchors
    assert '120ms' not in anchors


def test_motion_style_matches_stylesheet_contract() -> None:
    """Переменные `--sis-motion-*` объявлены из секции `[motion]`."""
    ui = UiConfig()
    style = motion_style(ui)

    assert style == {
        '--sis-motion-fast': ui.motion.fast,
        '--sis-motion-base': ui.motion.base,
        '--sis-motion-slow': ui.motion.slow,
        '--sis-motion-easing': ui.motion.easing,
    }
    assert ui.motion.slow == '400ms'


def test_welcome_uses_typography_scale_and_suggestion_cards() -> None:
    """Стартовый экран берёт кегли из шкал, а подсказки — из общего блока."""
    welcome = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'welcome.py').read_text(encoding='utf-8')

    assert 'TYPE.display' in welcome
    assert 'TYPE.lead' in welcome
    # Один и тот же вид собирает блок, иначе правка карточки доедет до одного экрана.
    assert 'from src.ui_reflex.blocks.starters import starter_tile' in welcome
    assert 'rx.card(' not in welcome
    assert "size='7'" not in welcome


def _rendered_nodes(node: Any) -> list[dict[str, Any]]:
    """Узлы отрендеренного дерева в порядке обхода: имя и props каждого компонента."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if 'name' in node:
            found.append(node)
        for child in node.get('children', []):
            found.extend(_rendered_nodes(child))
    return found


def _rendered_css(node: dict[str, Any]) -> str:
    """Inline-стили узла: Reflex складывает их в единственный `css:`-prop."""
    return ' '.join(str(prop) for prop in node['props'] if isinstance(prop, str) and prop.startswith('css:'))


def test_welcome_starter_cards_share_row_height() -> None:
    """Подсказки выравниваются по ряду сетки, а не по длине своего текста."""
    from src.ui_reflex.chat.welcome import WELCOME_STARTERS, welcome_block  # noqa: PLC0415 - сборка тянет состояние чата

    # Arrange
    nodes = _rendered_nodes(welcome_block().render())
    grids = [node for node in nodes if node['name'] == 'RadixThemesGrid']
    cards = [
        node
        for node in nodes
        if node['name'] == '"button"' and any('"data-starter":"true"' in prop for prop in node['props'])
    ]

    # Assert
    assert len(grids) == 1
    assert len(cards) == len(WELCOME_STARTERS)
    assert '["alignItems"] : "stretch"' in _rendered_css(grids[0])
    # Высота ряда выводится из содержимого, а не задаётся `rows`.
    assert not any(prop.startswith('rows:') for prop in grids[0]['props'])
    for card in cards:
        css = _rendered_css(card)
        assert f'["minHeight"] : "{COMPONENTS.tile_min_height}"' in css
        assert '["boxSizing"] : "border-box"' in css
        # Внешний margin обнулён: иначе карточка выезжает за ячейку сетки.
        assert '["margin"] : "0"' in css
        assert '"data-starter":"true"' in card['props']


def test_starter_tile_is_one_look_for_two_actions() -> None:
    """«Сегодня» и чат различаются тегом плитки, а не её видом.

    Ссылка и кнопка несут разные действия, но оболочка карточки обязана
    совпадать: высота, радиус, тень, фон и рамка берутся из одного места.
    """
    import re  # noqa: PLC0415 - нужен только этой проверке

    from src.ui_reflex.blocks.starters import starter_tile  # noqa: PLC0415 - блок тянет токены UI

    # Arrange
    link_node = _rendered_nodes(starter_tile('file-text', title='T', hint='H', href='/chat').render())[0]
    button_node = _rendered_nodes(starter_tile('files', title='T', on_click=rx.redirect('/chat')).render())[0]

    # Act
    def chrome(node: dict[str, Any]) -> dict[str, str]:
        """Пары «свойство → значение» из inline-стилей узла."""
        css = _rendered_css(node)
        return dict(re.findall(r'\["([A-Za-z]+)"\] : "([^"]*)"', css))

    # Assert: оболочка одинаковая, различаются только тег и действие.
    assert link_node['name'] == 'RadixThemesLink'
    assert button_node['name'] == '"button"'
    shared = (
        'minHeight',
        'width',
        'boxSizing',
        'display',
        'alignItems',
        'textAlign',
        'background',
        'border',
        'borderRadius',
        'boxShadow',
        'padding',
    )
    for key in shared:
        assert chrome(link_node)[key] == chrome(button_node)[key], key

    # Наведение и видимое кольцо фокуса совпадают у обеих реализаций.
    for node in (link_node, button_node):
        css = _rendered_css(node)
        assert '&:hover' in css
        assert TOKENS.accent_solid in css
        assert '&:focus-visible' in css
        assert TOKENS.focus_ring in css


def test_nav_item_uses_menu_scale() -> None:
    """Пункт меню — 14 px/500 при строке из `SIZES.row`."""
    source = _shell_component_source()

    assert 'TYPE.body_sm' in source
    # Radix-вес `medium` = 500; литерал '500' отклоняется валидацией props.
    assert "weight='medium'" in source
    assert "'min_height': SIZES.row" in source


def test_nav_active_uses_dedicated_tokens_weight_and_bar() -> None:
    """Активный пункт: своя заливка, вес 600 и полоса левого края."""
    source = _shell_component_source()

    assert 'TOKENS.nav_active_bg' in source
    assert 'TOKENS.nav_active_text' in source
    assert 'BORDERS.accent' in source
    assert "font_weight=rx.cond(active, '600', '500')" in source
    # Акцент действия больше не закрашивает фон пункта и не красит его текст.
    assert 'rx.cond(active, TOKENS.selection_bg' not in source


def test_font_stack_is_declared_and_wired() -> None:
    """Гарнитура с кириллицей объявлена в `design/fonts.py` и подключена в приложении."""
    fonts = (_ROOT / 'src' / 'ui_reflex' / 'design' / 'fonts.py').read_text(encoding='utf-8')
    app = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')

    assert 'system-ui' in fonts
    assert 'Segoe UI' in fonts
    assert '--default-font-family' in fonts
    assert 'typography_css()' in app
    assert 'FONT_SANS' in app
    assert "'fontSize': UI.typography.body" in app
    assert "'lineHeight': str(UI.typography.line_height)" in app


def test_welcome_area_is_anchored_to_composer() -> None:
    """Стартовый блок прижат к композеру, а не центрируется в пустом поле.

    До правки `rx.center` центрировал блок по вертикали, и между подсказками и
    вводом оставалось ~150 px пустоты. Проверяется свойство Radix Flex `align`,
    а не inline-стиль: у `.rt-Flex` своё правило выравнивания.
    """
    from src.ui_reflex.chat.components import _welcome_area  # noqa: PLC0415 - сборка тянет состояние чата

    node: rx.Component = _welcome_area()
    rendered: dict[str, Any] = node.render()
    props = [prop for prop in rendered['props'] if isinstance(prop, str)]

    assert 'align:"end"' in props
    assert any(prop.startswith('css:') and 'paddingBottom' in prop for prop in props)


def test_composer_has_single_border() -> None:
    """Композер рисует одну границу: у внутреннего поля нет своей рамки."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(encoding='utf-8')

    assert "border='none'" in source
    assert 'ELEVATION.raised' in source


def test_dark_tokens_css_uses_pairs() -> None:
    """Тёмные значения точных цветов объявляются на узле темы."""
    css = dark_tokens_css(UiConfig())

    assert css.startswith('.radix-themes.dark{')
    assert '--sis-text-primary:#E9EBED' in css
    assert '--sis-surface-card:#171A1F' in css
    assert '--sis-accent-solid:#FF7A61' in css
    assert '--sis-on-accent:#1B1F24' in css


#: Литеральный цвет в компоненте: прямая палитра Radix или HEX.
_COLOR_LITERAL = re.compile(r'rx\.color\(|#[0-9A-Fa-f]{6}\b')


def test_ui_uses_tokens_instead_of_literal_colors() -> None:
    """Компоненты берут цвет из токенов; исключение — адаптер Radix-ссылок."""
    adapter = _ROOT / 'src' / 'ui_reflex' / 'design' / 'theme.py'
    offenders: list[str] = []
    for path in sorted((_ROOT / 'src' / 'ui_reflex').rglob('*.py')):
        if path == adapter:
            continue
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if _COLOR_LITERAL.search(line):
                offenders.append(f'{path.relative_to(_ROOT)}:{number}')
    assert offenders == [], offenders


def test_token_vars_match_registry() -> None:
    """Датакласс токенов не отстаёт от `TokenName`."""
    declared = {field.name for field in fields(TOKENS)}

    assert declared == {name.value for name in TokenName}
    for field in fields(TOKENS):
        assert getattr(TOKENS, field.name) == css_var(TokenName(field.name))


@pytest.mark.parametrize(
    'filename',
    [
        *[f'chat/{path.name}' for path in _CHAT_COMPONENTS],
        'chat/composer.py',
        'chat/welcome.py',
        *[f'workspace/components/{path.name}' for path in _WORKSPACE_COMPONENTS],
    ],
)
def test_components_have_no_raw_theme_values(filename: str) -> None:
    """Компоненты не содержат прямых Radix-переменных и shell-размеров."""
    source = (_ROOT / 'src' / 'ui_reflex' / filename).read_text(encoding='utf-8')

    assert 'var(--' not in source
    assert "border_radius='" not in source
    for legacy in ("'260px'", "'1400px'", "'900px'", "'55vh'", "'90vh'", '1px solid var(--'):
        assert legacy not in source


def test_scale_aliases_match_config() -> None:
    """Алиасы оформления публикуют те же секции, что и `UiConfig`."""
    assert SIZES is UI.sizes
    assert ICONS is UI.icons
    assert BORDERS is UI.borders
    assert FOCUS is UI.focus
    assert LAYERS is UI.layers
    assert MOTION is UI.motion
    assert (UI.layout, UI.radii, UI.typography, UI.spacing, UI.brand) == (LAYOUT, RADII, TYPE, SPACE, BRAND)


#: Литералы, перенесённые в секции конфига: значение обязано читаться из токена,
#: а строка с маркером `# token-exempt: <причина>` — осознанное исключение.
_TOKENISED_LITERALS: tuple[tuple[str, str], ...] = (
    (r"min_width='44px'", 'SIZES.touch_min'),
    (r"min_height='44px'", 'SIZES.touch_min'),
    (r"min_height='32px'", 'SIZES.touch_compact'),
    (r"min_height='36px'", 'SIZES.row'),
    (r"'min_height': '36px'", 'SIZES.row'),
    (r"width='18rem'", 'LAYOUT.drawer_width'),
    (r"z_index='\d+'", 'LAYERS.*'),
    (r"'[123]px (?:solid|dashed)", 'BORDERS.*'),
    (r'120ms', 'MOTION.fast'),
    (r'180ms', 'MOTION.base'),
    (r'\bsize=(?:14|16|18|20)\b', 'ICONS.*'),
    (r"min_height='7rem'", 'COMPONENTS.tile_min_height'),
    (r"width='36px'", 'COMPONENTS.icon_tile'),
    (r"height='36px'", 'COMPONENTS.icon_tile'),
    (r"max_height='40vh'", 'COMPONENTS.approvals_max_height'),
    (r"'90%'", 'COMPONENTS.bubble_max_width'),
    (r"padding='0\.75rem'", 'LAYOUT.drawer_padding'),
    (r"width='22rem'", 'COMPONENTS.popover_width'),
    (r"width='3px'", 'BORDERS.accent'),
    (r"line_height='1(?:\.\d+)?'", 'TYPE/line-height token'),
    (r'\.15s\s+ease', 'MOTION'),
)

#: Маркер осознанного исключения: строка пропускается и попадает в вывод.
_EXEMPT_MARKER = '# token-exempt'


def test_no_tokenised_literals_left_in_components() -> None:
    """Размерные литералы заменены токенами; исключения помечены маркером."""
    offenders: list[str] = []
    exempt: list[str] = []
    for path in sorted((_ROOT / 'src' / 'ui_reflex').rglob('*.py')):
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            hits = [token for pattern, token in _TOKENISED_LITERALS if re.search(pattern, line)]
            if not hits:
                continue
            location = f'{path.relative_to(_ROOT)}:{number}'
            if _EXEMPT_MARKER in line:
                exempt.append(f'{location} ({", ".join(hits)})')
            else:
                offenders.append(f'{location}: {", ".join(hits)}')
    assert offenders == [], f'{offenders}; помечены маркером: {exempt}'


def _dotted_name(node: ast.AST) -> str:
    """Полное имя вызова вида `rx.alert_dialog.description`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value)
        return f'{prefix}.{node.attr}' if prefix else node.attr
    return ''


def test_text_components_receive_size_only_from_type_scale() -> None:
    """Текстовые узлы не задают кегль Radix-шкалой `size='1…9'`: только `TYPE.*`."""
    text_components = frozenset({'rx.text', 'rx.heading', 'rx.link', 'rx.alert_dialog.description'})
    offenders: list[str] = []
    for path in sorted((_ROOT / 'src' / 'ui_reflex').rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or _dotted_name(node.func) not in text_components:
                continue
            if any(keyword.arg == 'size' for keyword in node.keywords):
                offenders.append(f'{path.relative_to(_ROOT)}:{node.lineno}')

    assert offenders == [], offenders


def test_focus_ring_has_single_source() -> None:
    """Кольцо фокуса рисует `focus_outline`: своя пара ширины и цвета запрещена."""
    offenders: list[str] = []
    for path in sorted((_ROOT / 'src' / 'ui_reflex').rglob('*.py')):
        if path.name == 'focus.py':
            continue
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if re.search(r"outline':\s*f?'\d+px solid", line):
                offenders.append(f'{path.relative_to(_ROOT)}:{number}')

    assert offenders == [], offenders


def test_focus_outline_draws_ring_from_tokens() -> None:
    """Кольцо фокуса видимо и собрано из токенов, а не литеральных чисел.

    WCAG 2.2 AA 2.4.7 требует видимый индикатор; ширина и отступ приходят из
    `borders.focus`, цвет — из `focus_ring`.
    """
    ring = focus_outline()

    assert ring == {
        'outline': f'{BORDERS.focus} solid {TOKENS.focus_ring}',
        'outline_offset': BORDERS.focus,
    }


def test_brand_has_single_source() -> None:
    """Имя бренда не дублируется строкой в приложении и shell."""
    app = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')
    for source in (app, _workspace_component_source()):
        assert "'Sisyphus'" not in source


def test_markdown_style_covers_wide_content() -> None:
    """Таблицы и код не ломают колонку: есть скролл и границы из токенов."""
    ui = UiConfig()
    style = markdown_style(ui)

    assert style['line_height'] == ui.typography.markdown_line_height
    assert style['line_height'] != ui.typography.line_height
    assert style['font_size'] == ui.typography.markdown_font_size
    assert style['table']['overflow_x'] == 'auto'
    assert style['table']['display'] == 'block'
    assert style['table']['max_width'] == '100%'
    assert style['th']['border'].startswith('1px solid')
    assert style['th']['background'] == TOKENS.surface_muted_bg
    assert style['th']['font_weight'] == '600'
    assert style['th']['padding'] == '0.5em 0.75em'
    assert style['td']['padding'] == '0.5em 0.75em'
    assert style['a']['color'] == TOKENS.accent_text
    assert style['blockquote']['border_left'].startswith('3px solid')


def test_markdown_lists_keep_browser_markers() -> None:
    """Reset Reflex снимал маркеры списков; список снова рисует disc/decimal снаружи."""
    mapping = markdown_component_map(UiConfig())
    unordered = mapping['ul']('пункт')
    ordered = mapping['ol']('пункт')

    assert _literal(unordered.style['listStyleType']) == 'disc'
    assert _literal(unordered.style['listStylePosition']) == 'outside'
    assert _literal(ordered.style['listStyleType']) == 'decimal'
    assert _literal(ordered.style['listStylePosition']) == 'outside'


def test_markdown_style_normalizes_headings() -> None:
    """Заголовки ответа компактны: вес 600 и размеры от markdown-текста, не браузерные."""
    ui = UiConfig()
    style = markdown_style(ui)
    body = ui.typography.markdown_font_size

    for tag in ('h1', 'h2', 'h3', 'h4'):
        heading = style[tag]
        assert heading['font_weight'] == '600'
        assert heading['font_size'].startswith(f'calc({body} * ')
        assert heading['margin_top'] == ui.typography.paragraph_spacing
        assert heading['margin_bottom'] == '0.3em'
    assert style['h1']['font_size'] != style['h4']['font_size']


def test_markdown_component_map_keeps_code_block() -> None:
    """Fenced code получает шапку, язык и копирование; сырой HTML не включается."""
    ui = UiConfig()
    mapping = markdown_component_map(ui)
    paragraph = mapping['p']('текст')
    fenced = mapping['pre']('print(1)', language='python')
    nodes = _render_nodes(fenced.render())
    highlighter = next(node for node in nodes if node.get('name') == 'SyntaxHighlighter')
    highlighter_props = ' '.join(str(prop) for prop in highlighter['props'])
    copy = next(node for node in nodes if any('data-code-copy' in str(prop) for prop in node.get('props', [])))
    copy_props = ' '.join(str(prop) for prop in copy['props'])
    markdown = rx.markdown(
        '```python\nprint(1)\n```',
        use_raw=False,
        component_map=mapping,
    )

    assert {'p', 'ul', 'ol', 'li', 'code', 'pre'} <= set(mapping)
    assert _literal(paragraph.style['marginBottom']) == ui.typography.paragraph_spacing
    assert _literal(mapping['li']('пункт').style['marginBottom']) == '0.25em'
    assert 'wrapLongLines:true' in highlighter_props
    assert 'language:' in highlighter_props
    assert 'python' in highlighter_props
    assert 'writeText' in copy_props
    assert 'print(1)' in copy_props
    assert 'data-code-copy' in copy_props
    assert '"aria-label":' in copy_props
    assert 'messages_rx_state' not in str(fenced.render())
    assert 'toUpperCase' in str(fenced.render())
    assert 'rehypeRaw' not in str(markdown.render())


def test_markdown_fenced_code_handles_runtime_language_var() -> None:
    """Шапка кода работает с `Var` языка и без языка оставляет fallback `text`."""
    mapping = markdown_component_map(UiConfig())
    value = rx.Var('children', _var_type=str)
    language = rx.Var('_language', _var_type=str)
    labelled = mapping['pre'](value, language=language)
    plain = mapping['pre'](value, language='')
    labelled_markup = str(labelled.render())
    plain_highlighter = next(node for node in _render_nodes(plain.render()) if node.get('name') == 'SyntaxHighlighter')
    plain_props = ' '.join(str(prop) for prop in plain_highlighter['props'])

    assert '["writeText"](children)' in labelled_markup
    assert '_language.toUpperCase()' in labelled_markup
    assert '"text"' in plain_props
    assert '["writeText"](children)' in str(plain.render())


def test_shortcuts_asset_declares_dom_contract() -> None:
    """JS-обработчик опирается на те же атрибуты, что и компоненты."""
    source = (_ROOT / 'assets' / 'shortcuts.js').read_text(encoding='utf-8')
    components = _chat_component_source()
    composer = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(encoding='utf-8')
    workspace = _workspace_component_source()
    markup = components + composer + workspace

    for attribute in (
        'data-nav',
        'data-nav-target',
        'data-action',
        'data-chat-panel',
        'data-chat-surface',
        'data-chat-input',
        'data-approvals',
        'data-conversation',
    ):
        assert attribute in source
        assert attribute in markup
    assert 'data-chat-surface="main"' in source


def test_shortcuts_map_matches_python_constant() -> None:
    """Карта Alt+1…8 в JS совпадает с порядком, который показывает «Настройки»."""
    source = (_ROOT / 'assets' / 'shortcuts.js').read_text(encoding='utf-8')
    block = re.search(r'var SECTIONS = \{(.*?)\};', source, re.DOTALL)

    assert block is not None
    pairs = dict(re.findall(r"'(\d)':\s*'([a-z_]+)'", block.group(1)))
    assert pairs == dict(SHORTCUT_SECTIONS)


def test_docs_links_asset_matches_markup_contract() -> None:
    """Переходы по ссылкам справки опираются на атрибуты, которые ставит разметка."""
    source = (_ROOT / 'assets' / 'docs-links.js').read_text(encoding='utf-8')
    workspace = _workspace_component_source()
    app = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')

    for attribute in ('docs-content', 'data-doc-path', 'data-doc'):
        assert attribute in source
        assert attribute in workspace
    assert 'docs-links.js' in app


def test_rxconfig_wires_theme_through_plugin() -> None:
    """`rxconfig` передаёт тему плагину, а токены — в global style приложения."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(('SISYPHUS_UI_', 'SISYPHUS_REFLEX_'))
        and key not in {'APP_CONFIG_DIR', 'SISYPHUS_CORS_ALLOWED_ORIGINS'}
    }
    code = (
        'from src.infrastructure.config import env as env_module\n'
        'env_module.load_env_file = lambda: ()\n'
        'import rxconfig\n'
        'import src.ui_reflex.app as app_module\n'
        'from reflex_components_radix.plugin import RadixThemesPlugin\n'
        'plugin = next(p for p in rxconfig.config.plugins if isinstance(p, RadixThemesPlugin))\n'
        'print(plugin.theme.accent_color, plugin.theme.radius)\n'
        'print(app_module.app.style["--sis-text-primary"])\n'
        'print(rxconfig.config.default_color_mode)\n'
        'print([plugin.__name__ for plugin in rxconfig.config.disable_plugins])\n'
    )

    result = subprocess.run(  # noqa: S603 - команда собрана локально в тесте
        [sys.executable, '-c', code],
        cwd=str(_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )

    assert result.returncode == 0, result.stderr
    ui = UiConfig()
    assert f'"{ui.theme.accent_color}"' in result.stdout
    assert f'"{ui.theme.radius}"' in result.stdout
    assert str(ui.tokens[TokenName.TEXT_PRIMARY].light) in result.stdout
    assert str(ui.theme.default_color_mode) in result.stdout
    assert 'SitemapPlugin' in result.stdout
    assert 'App(theme=...)' not in f'{result.stdout}{result.stderr}'


def test_shortcuts_resolve_physical_keys_not_layout_symbols() -> None:
    """Alt-шорткаты не зависят от раскладки: буквы и цифры идут через `event.code`."""
    source = (_ROOT / 'assets' / 'shortcuts.js').read_text(encoding='utf-8')

    for code in ('KeyN', 'KeyM', 'KeyD', 'Digit', 'Numpad'):
        assert code in source
    assert 'event.code' in source
    # `event.key` остаётся только как fallback, а не основным путём для букв.
    assert 'SECTIONS[event.key]' not in source


def test_activity_default_is_wired_on_every_route() -> None:
    """Настройка раскрытия блока действий действует и на прямых маршрутах."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'app.py').read_text(encoding='utf-8')
    route_load = source.split('_ROUTE_LOAD = [', 1)[1].split(']', 1)[0]

    assert 'ActivityUiState.apply_default' in route_load


def test_composer_field_css_keeps_scrollbar_and_placeholder_visible() -> None:
    """Шестая строка видна как прокрутка, а подсказка берёт цвет из токена."""
    # Arrange
    css = composer_field_css()

    # Act
    placeholder = re.search(r'body textarea\[data-chat-input\]::placeholder\{([^}]*)\}', css)
    scrollbar = re.search(r'textarea\[data-chat-input\]::-webkit-scrollbar\{([^}]*)\}', css)
    thumb = re.search(r'::-webkit-scrollbar-thumb\{([^}]*)\}', css)

    # Assert
    assert placeholder is not None
    assert 'var(--sis-text-placeholder)' in placeholder.group(1)
    # `::-webkit-scrollbar` выключает overlay-полосу: иначе прокрутка невидима.
    assert scrollbar is not None
    assert 'width:var(--sis-space-sm)' in scrollbar.group(1)
    assert 'height:var(--sis-space-sm)' in scrollbar.group(1)
    assert thumb is not None
    assert 'var(--sis-border-strong)' in thumb.group(1)
    assert 'border-radius:var(--sis-radius-pill)' in thumb.group(1)


def test_composer_field_keeps_focus_ring_disabled() -> None:
    """Поле и обёртка композера не получают второе кольцо: рамку держит карточка."""
    css = composer_field_css()

    assert (
        '.radix-themes.radix-themes .rt-TextAreaRoot:has(textarea[data-chat-input]):focus-within{outline:none}' in css
    )
    assert ',.radix-themes.radix-themes textarea[data-chat-input]:focus-visible{outline:none}' in css
