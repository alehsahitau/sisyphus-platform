"""Сборка Radix-темы и CSS-переменных токенов из `UiConfig`.

Тема передаётся плагину (`RadixThemesPlugin(theme=...)`): в Reflex 0.12.0
`rx.App(theme=...)` — deprecated shortcut.

Токены передаются в `rx.App(style=...)`, а не в `style` Theme-компонента:
`Theme._render` в 0.12.0 перезаписывает `css` своим `theme.styles.global`, из-за
чего пользовательский style молча теряется. `App.style` попадает в
`theme.styles.global.body`, поэтому `--sis-*` наследуются узлом `.radix-themes`;
Radix не объявляет эти имена и не перекрывает их. Обратное неверно: переменную,
которую Radix объявляет на самом узле (`--accent-*`), из `body` не переопределить —
для неё нужен `<style>` с большей специфичностью (`accent_scale_css`).

Токен может быть Radix-ссылкой или точным бренд-цветом: ссылка остаётся
переменной и следует за темой, HEX-пара подставляется литералом. Светлые
значения Emotion кладёт классом на узел темы, тёмные — правилом
`.radix-themes.dark`: провайдер темы ставит этот класс на корень Radix.

Заливка Radix-акцента (`--accent-9`/`10`/`11`, индикатор, дорожка и текст на
ней) переопределяется бренд-токенами: `tomato-9` под белым текстом не добирает
4.5:1.

Холст страницы тоже объявляется здесь (`page_background_css`): при выключенном
`theme.has_background` у корня Radix иначе нет фона, и роль `surface_page` не
работает. Тени `--sis-shadow-*` приходят из секции `[shadows]` (`shadow_style`).
Шкалу радиусов Radix-контролов (8/16/24) задаёт `radius_style`: `theme.radius`
выражает только шаги Radix, а `full` означает пилюли 9999 px.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import reflex as rx

from src.infrastructure.config.ui import ColorToken, PaletteSection, TokenName, UiConfig
from src.ui_reflex.design.tokens import VAR_PREFIX

if TYPE_CHECKING:
    from reflex_base.components.component import ComponentStyle

__all__ = [
    'accent_scale_css',
    'build_theme',
    'composer_field_css',
    'dark_tokens_css',
    'geometry_style',
    'motion_style',
    'page_background_css',
    'palette_override_css',
    'radius_style',
    'selection_css',
    'shadow_declarations',
    'shadow_style',
    'token_style',
    'token_value',
]

#: Заливка акцента и текст на ней в переменных Radix; `--accent-indicator` —
#: выбранное состояние (чекбокс, прогресс), `--accent-track` — дорожка.
_ACCENT_SCALE: dict[str, TokenName] = {
    '--accent-9': TokenName.ACCENT_SOLID,
    '--accent-10': TokenName.ACCENT_SOLID_HOVER,
    '--accent-11': TokenName.ACCENT_TEXT,
    # Radix-мягкие варианты берут текст из alpha-шага 11 и заливку из alpha-3.
    # Без них `soft` и `ghost` с цветом акцента оставались на шкале Radix
    # (blue-11 на blue-a3 — 4.03–4.27, то есть ниже AA).
    '--accent-a11': TokenName.ACCENT_TEXT,
    '--accent-a3': TokenName.ACCENT_SUBTLE_BG,
    '--accent-a4': TokenName.ACCENT_SUBTLE_BG,
    # Часть Radix-контролов рисует кольцо фокуса прямо из accent-8.
    '--accent-8': TokenName.FOCUS_RING,
    '--accent-a8': TokenName.FOCUS_RING,
    # Radix рисует кольцо фокуса из `--focus-8` (по умолчанию = accent-8):
    # отдельная переменная меняет только фокус, не трогая мягкие акценты.
    '--focus-8': TokenName.FOCUS_RING,
    '--focus-a8': TokenName.FOCUS_RING,
    '--accent-contrast': TokenName.ON_ACCENT,
    '--accent-indicator': TokenName.ACCENT_SOLID,
    '--accent-track': TokenName.ACCENT_SUBTLE_BG,
}


def token_value(token: ColorToken) -> str:
    """CSS-значение токена: ссылка на переменную Radix или точный HEX.

    Args:
        token: Разобранный токен конфигурации.

    Returns:
        Строка, пригодная как значение CSS custom property.
    """
    if token.palette is None:
        return str(token.light)
    # Валидатор `ColorToken` не допускает Radix-токен без оттенка; второе условие
    # нужно только для сужения типа (в 0.12 `rx.color` не принимает `None`).
    if token.shade is None:
        return str(token.light)
    return f'{rx.color(token.palette, token.shade)}'


def token_style(ui: UiConfig) -> ComponentStyle:
    """Собрать CSS-переменные `--sis-*` из семантических токенов.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Global style для `rx.App(style=...)` с CSS custom properties.
    """
    style: ComponentStyle = {}
    for name, token in ui.tokens.items():
        style[f'{VAR_PREFIX}{name.value.replace("_", "-")}'] = token_value(token)
    return style


def dark_tokens_css(ui: UiConfig) -> str:
    """Собрать правило с тёмными значениями точных цветов.

    Светлые значения Emotion кладёт классом на узел темы, поэтому тёмные должны
    победить на том же узле: селектор `.radix-themes.dark` специфичнее одного
    класса. Класс `dark` ставит `RadixThemesColorModeProvider`, когда тема
    системы или пользователя тёмная.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        CSS-правило для `<style>` в `<head>` или пустая строка, если тёмных
        значений нет.
    """
    declarations = [
        f'{VAR_PREFIX}{name.value.replace("_", "-")}:{token.dark}'
        for name, token in ui.tokens.items()
        if token.dark is not None
    ]
    if not declarations:
        return ''
    return '.radix-themes.dark{' + ';'.join(declarations) + '}'


def shadow_declarations(ui: UiConfig) -> list[str]:
    """CSS-объявления теней: нужны и схеме поставки, и переопределениям палитр."""
    return [
        f'{VAR_PREFIX}shadow-card:{ui.shadows.card}',
        f'{VAR_PREFIX}shadow-raised:{ui.shadows.raised}',
    ]


def portal_token_css(ui: UiConfig) -> str:
    """Объявить токены `--sis-*` на корне документа, чтобы их видели порталы.

    Тултип, меню, поповер, селект и шторка рендерятся отдельным узлом
    `.radix-themes` прямо в `body`, вне узла темы. Переменные, объявленные в
    области `App.style`/`.radix-themes.dark`, туда не доходят: `--sis-*` там
    пустые, поэтому поверхность остаётся светлой, а текст берётся из темы — в
    тёмном режиме это белое на белом.

    Светлые значения объявляются на `:root`; тёмные — на
    `:root:has(.radix-themes.dark)`, потому что класс `dark` стоит на узле темы,
    а портал его не получает. `:has` поддержан во всех целевых браузерах; при
    отсутствии поддержки остаётся прежнее поведение, а не пустой экран.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        CSS-правила для `<style>` в `<head>`; пустая строка, если токенов нет.
    """
    light = [
        f'{VAR_PREFIX}{name.value.replace("_", "-")}:{token.light}'
        for name, token in ui.tokens.items()
        if token.light is not None
    ]
    dark = [
        f'{VAR_PREFIX}{name.value.replace("_", "-")}:{token.dark}'
        for name, token in ui.tokens.items()
        if token.dark is not None
    ]
    # Тени объявляются там же: порталы не наследуют узел приложения, и
    # `--sis-shadow-*` иначе пустые.
    shadows = shadow_declarations(ui)
    rules = ''
    if light:
        declarations = ';'.join([*light, *shadows])
        # И на корне, и на каждом узле `.radix-themes`: портал — тоже такой узел,
        # а наследование от `:root` Radix может переопределить своим.
        rules += f':root{{{declarations}}}'
        rules += f'.radix-themes{{{declarations}}}'
    if dark:
        dark_declarations = ';'.join(dark)
        rules += (
            f':root:has(.radix-themes.dark){{{dark_declarations}}}'
            f':root:has(.radix-themes.dark) .radix-themes{{{dark_declarations}}}'
        )
    return rules


def floating_surfaces_css(ui: UiConfig) -> str:
    """Окрасить всплывающие поверхности Radix нашими токенами.

    Это `<style>`-правило, а не запись в `App.style`: Emotion привязывает
    глобальный стиль к узлу приложения (`.css-XXXX .rt-TooltipContent`), а портал
    рендерится соседним узлом в `body` — селектор потомка его не находит.
    Класс повторён дважды, чтобы правило перебило собственные значения Radix.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        CSS-правило для `<style>` в `<head>`.
    """
    hairline = f'{ui.borders.hairline} solid var(--sis-border-default)'
    surface = (
        'background:var(--sis-surface-card)'
        ';color:var(--sis-text-primary)'
        f';border:{hairline}'
        ';box-shadow:var(--sis-shadow-raised)'
    )
    tooltip = (
        'background:var(--sis-surface-card)'
        ';color:var(--sis-text-primary)'
        f';border:{hairline}'
        f';font-size:{ui.typography.meta}'
        f';padding:{ui.spacing.gap_xs} {ui.spacing.gap_sm}'
    )
    surfaces = '.rt-PopoverContent,.rt-SelectContent,.rt-DropdownMenuContent,.rt-HoverCardContent'
    return (
        # Текст тултипа — отдельный узел: Radix красит его инверсным цветом, и
        # без явного правила получается «тёмный на тёмном» (1.08:1).
        f'.rt-TooltipContent.rt-TooltipContent{{{tooltip}}}'
        '.rt-TooltipText.rt-TooltipText{color:var(--sis-text-primary);fill:var(--sis-text-primary)}'
        + ','.join(f'{selector}.{selector.lstrip(".")}' for selector in surfaces.split(','))
        + f'{{{surface}}}'
        # Фокус графитовый у любого контрола: Radix красит кольцо из своей
        # шкалы, и оно сливается с действием. `:focus-visible` не мигает на мыши.
        # Класс удвоен, чтобы кольцо из токена перебило собственное правило Radix.
        + f'.radix-themes.radix-themes :focus-visible{{outline:{ui.borders.focus} solid var(--sis-focus-ring);'
        f'outline-offset:{ui.borders.focus}}}'
        # Длинный список (модели провайдеров) не должен уходить за вьюпорт:
        # Radix скроллит внутренний viewport, но высоту задаёт контейнер.
        + '.rt-SelectContent.rt-SelectContent{max-height:min(20rem,60vh)}'
        # Текст диалога и шторки — наш токен, а не Radix-серый: иначе панель
        # выглядит «чужой» рядом с карточками при том же контрасте.
        + '[role=dialog]{color:var(--sis-text-primary)}'
        + '.rt-DropdownMenuItem:focus,.rt-SelectItem[data-highlighted]'
        # Цвет текста задаётся явно: иначе Radix оставляет белый `contrast` и
        # подсвеченный пункт читается как белое на светлом (1.14:1).
        '{background:var(--sis-surface-muted-bg);color:var(--sis-text-primary)}'
    )


def shadow_style(ui: UiConfig) -> ComponentStyle:
    """Объявить переменные теней `--sis-shadow-*` из секции `[shadows]`.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Global style для `rx.App(style=...)` с CSS `box-shadow` значениями.
    """
    return {
        f'{VAR_PREFIX}shadow-card': ui.shadows.card,
        f'{VAR_PREFIX}shadow-raised': ui.shadows.raised,
    }


def radius_style(ui: UiConfig) -> ComponentStyle:
    """Вернуть Radix-контролам нашу шкалу радиусов селекторами `.rt-*`.

    `theme.radius = 'large'` даёт кнопке 6 px, а бейджу — `max(4.5px, 0)`;
    `full` в Radix Themes — это `--radius-full: 9999px`, то есть пилюли, а не
    шкала поверхностей. Поэтому радиусы контролов задаются явно, а инлайновый
    `RADII.pill` у круглой кнопки отправки перекрывает правило.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Global style для `rx.App(style=...)` с селекторами Radix-контролов.
    """
    control = ui.radii.control
    surface = ui.radii.card
    return {
        '.rt-Button': {'borderRadius': control},
        '.rt-Badge': {'borderRadius': control},
        '.rt-Card': {'borderRadius': surface},
        '.rt-TextFieldRoot': {'borderRadius': control},
        '.rt-SelectTrigger': {'borderRadius': control},
        '.rt-TabsTrigger': {'borderRadius': control},
        '.rt-SegmentedControlRoot': {'borderRadius': control},
        # Всплывающие поверхности Radix берут радиус из `--radius-*` темы, то
        # есть оставались на 6 px: диалог и поповер выпадали из шкалы 8/16/24.
        '.rt-BaseDialogContent': {'borderRadius': surface},
        '.rt-PopoverContent': {'borderRadius': surface},
        '.rt-SelectContent': {'borderRadius': surface},
        '.rt-DropdownMenuContent': {'borderRadius': surface},
        '.rt-HoverCardContent': {'borderRadius': surface},
    }


def geometry_style(ui: UiConfig) -> ComponentStyle:
    """Объявить CSS-переменные геометрии для статических `assets/*.css`.

    Токены нужны и Python-компонентам, и таблицам ассетов: без переменных
    `anchors.css`/`motion.css` держали бы собственные толщины, задержки и
    отступы и расходились бы с конфигом при изменении шкалы.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Global style для `rx.App(style=...)` с размерами и радиусами.
    """
    return {
        f'{VAR_PREFIX}border-hairline': ui.borders.hairline,
        f'{VAR_PREFIX}border-focus': ui.borders.focus,
        f'{VAR_PREFIX}border-accent': ui.borders.accent,
        f'{VAR_PREFIX}radius-control': ui.radii.control,
        f'{VAR_PREFIX}radius-card': ui.radii.card,
        f'{VAR_PREFIX}radius-pill': ui.radii.pill,
        f'{VAR_PREFIX}space-xs': ui.spacing.gap_xs,
        f'{VAR_PREFIX}space-sm': ui.spacing.gap_sm,
        f'{VAR_PREFIX}size-composer': ui.sizes.composer_height,
        f'{VAR_PREFIX}size-row': ui.sizes.row,
    }


def motion_style(ui: UiConfig) -> ComponentStyle:
    """Объявить длительности и кривую анимации `--sis-motion-*`.

    `assets/motion.css` берёт значения отсюда, иначе те же 400 ms жили бы в
    двух местах. Переменная работает в `animation`, но не в media query —
    поэтому breakpoints остаются символами кода, а motion приходит из конфига.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        Global style для `rx.App(style=...)` с длительностями и `easing`.
    """
    return {
        f'{VAR_PREFIX}motion-fast': ui.motion.fast,
        f'{VAR_PREFIX}motion-base': ui.motion.base,
        f'{VAR_PREFIX}motion-slow': ui.motion.slow,
        f'{VAR_PREFIX}motion-easing': ui.motion.easing,
    }


def page_background_css(ui: UiConfig) -> str:
    """Покрасить корень Radix цветом `surface_page`.

    `theme.has_background = false` выключает серый Radix, но тогда у корня нет
    фона вовсе: холст остался бы прозрачным и в тёмной теме показывал белое
    полотно. Значение берётся из токена, тёмная половина объявляется на том же
    узле: `RadixThemesColorModeProvider` ставит класс `dark` именно сюда.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        CSS-правило для `<style>` в `<head>`; пустая строка, если токен Radix.
    """
    token = ui.tokens[TokenName.SURFACE_PAGE]
    if token.light is None:
        return ''
    # Порталы Radix рендерятся отдельным узлом `.radix-themes`, но без класса
    # `dark`: правило без `data-is-root-theme` красило бы их светлым холстом,
    # и всплывающая поверхность получала бы светлый фон в тёмной теме.
    css = f'.radix-themes.radix-themes[data-is-root-theme="true"]{{background-color:{token.light}}}'
    if token.dark is not None:
        css += f'.radix-themes.radix-themes.dark[data-is-root-theme="true"]{{background-color:{token.dark}}}'
    return css


def selection_css() -> str:
    """Покрасить выделение текста собственным нейтральным токеном.

    `selection_bg`/`selection_text` — отдельная роль: выделение больше не
    использует коралл действия. Переменные объявлены на `body` и наследуются,
    поэтому правило не дублирует светлую и тёмную половины.
    """
    return '::selection{background-color:var(--sis-selection-bg);color:var(--sis-selection-text)}'


def composer_field_css() -> str:
    """Поле ввода: тонкий скроллбар темы и цвет подсказки из токена.

    Стилизация `::-webkit-scrollbar` выключает overlay-полосу Chromium: без
    неё при шестой строке текст обрезан, а признака прокрутки не видно. Трек
    прозрачный, поэтому полоса не спорит с фоном поля в обеих темах.

    Цвет подсказки Radix объявляет классом на самом поле, и `style` компонента
    проигрывает по порядку вставки. Селектор с `body` поднимает специфичность
    без `!important`, а роль `text_placeholder` остаётся единственным
    источником цвета.

    Returns:
        CSS-правила для `<style>` в `<head>`.
    """
    return (
        'body textarea[data-chat-input]::placeholder{color:var(--sis-text-placeholder);opacity:1}'
        # Radix рисует кольцо фокуса на обёртке поля (2px `--focus-8`): рамку
        # держит карточка композера, и второе кольцо спорит с ней. Глобальное
        # правило `:focus-visible` не должно вернуть его полю.
        '.radix-themes.radix-themes .rt-TextAreaRoot:has(textarea[data-chat-input]):focus-within{outline:none}'
        '.radix-themes.radix-themes textarea[data-chat-input]:focus'
        ',.radix-themes.radix-themes textarea[data-chat-input]:focus-visible{outline:none}'
        # Идёт запись: микрофон читается как активное действие, а не как иконка.
        '[data-composer-action="mic"][data-recording="true"]{'
        'color:var(--sis-danger-text);background:var(--sis-danger-bg)}'
        # Стандартные `scrollbar-width/color` в Chromium отменяют
        # `::-webkit-scrollbar`, и полоса остаётся overlay: видна только в
        # момент прокрутки. Поэтому ветки разведены по поддержке селектора.
        '@supports selector(::-webkit-scrollbar){'
        'textarea[data-chat-input]::-webkit-scrollbar{'
        'width:var(--sis-space-sm);height:var(--sis-space-sm)}'
        'textarea[data-chat-input]::-webkit-scrollbar-track{background:transparent}'
        'textarea[data-chat-input]::-webkit-scrollbar-thumb{'
        'background:var(--sis-border-strong);border-radius:var(--sis-radius-pill)}}'
        '@supports not selector(::-webkit-scrollbar){'
        'textarea[data-chat-input]{scrollbar-width:thin;'
        'scrollbar-color:var(--sis-border-strong) transparent}}'
    )


def accent_scale_css(ui: UiConfig) -> str:
    """Собрать CSS, который заменяет заливку Radix-акцента бренд-цветом.

    Solid-акцент Radix строится на шаге 9 палитры `accent_color`, а объявлен он
    на самом узле темы в селекторе `[data-accent-color='tomato']`. Поэтому
    переопределение должно жить в стилевой таблице и иметь большую
    специфичность: `app.style` попадает в `body`, где переменную перекрывает
    объявление самого `.radix-themes`, а `style` на Theme `_render` теряет.
    Удвоенный класс даёт специфичность выше селектора Radix и не зависит от
    порядка загрузки.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        CSS-правило для `<style>` в `<head>`; пустая строка, если все значения
        акцента — Radix-ссылки.
    """
    declarations: list[str] = []
    dark_declarations: list[str] = []
    for css_name, token_name in _ACCENT_SCALE.items():
        token = ui.tokens[token_name]
        if token.light is None:
            continue
        declarations.append(f'{css_name}:{token.light}')
        if token.dark is not None:
            dark_declarations.append(f'{css_name}:{token.dark}')
    css: list[str] = []
    if declarations:
        css.append('.radix-themes.radix-themes{' + ';'.join(declarations) + '}')
    if dark_declarations:
        css.append('.radix-themes.radix-themes.dark{' + ';'.join(dark_declarations) + '}')
    return ''.join(css)


def _token_declarations(tokens: dict[TokenName, ColorToken], *, side: str) -> list[str]:
    """CSS-объявления токенов одной стороны схемы (`light`/`dark`)."""
    return [
        f'{VAR_PREFIX}{name.value.replace("_", "-")}:{getattr(token, side)}'
        for name, token in tokens.items()
        if getattr(token, side) is not None
    ]


def _accent_declarations(tokens: dict[TokenName, ColorToken], *, side: str) -> list[str]:
    """CSS-объявления Radix-акцента схемы: значения берутся из её токенов."""
    declarations: list[str] = []
    for css_name, token_name in _ACCENT_SCALE.items():
        value = getattr(tokens[token_name], side)
        if value is not None:
            declarations.append(f'{css_name}:{value}')
    return declarations


def palette_override_css(ui: UiConfig) -> str:
    """Переопределить токены для схем, отличных от схемы поставки.

    Схема — предпочтение пользователя, а не сборки, поэтому значения всех
    палитр попадают в CSS сразу, а активная выбирается атрибутом
    `html[data-sis-palette="<имя>"]` (его ставит `assets/palette.js` из
    состояния). Селекторы с атрибутом специфичнее правил схемы поставки
    (`body`, `:root`, `.radix-themes`), иначе значения по умолчанию перебивали
    бы выбор пользователя.

    Тёмные значения объявляются и на корне через `:has(.radix-themes.dark)`, и
    на самом узле `.radix-themes`: портал получает класс `dark` на корне
    документа, а не на своём узле.

    Args:
        ui: Валидированная конфигурация оформления.

    Returns:
        CSS-правила для `<style>` в `<head>`; пустая строка, если схема одна.
    """
    if len(ui.palettes) <= 1:
        return ''
    rules: list[str] = []
    for name, palette in ui.palettes.items():
        if name == ui.default_palette:
            continue
        scope = f'html[data-sis-palette="{name}"]'
        light = [*_token_declarations(palette.tokens, side='light'), *shadow_declarations(ui)]
        dark = _token_declarations(palette.tokens, side='dark')
        if light:
            rules.append(f'{scope},{scope} body,{scope} .radix-themes{{{";".join(light)}}}')
        if dark:
            rules.append(
                f'{scope}:has(.radix-themes.dark),'
                f'{scope}:has(.radix-themes.dark) body,'
                f'{scope}:has(.radix-themes.dark) .radix-themes,'
                f'{scope} .radix-themes.dark{{{";".join(dark)}}}'
            )
        rules.extend(_palette_page_rules(scope, palette))
        rules.extend(_palette_accent_rules(scope, palette))
    return ''.join(rules)


def _palette_page_rules(scope: str, palette: PaletteSection) -> list[str]:
    """Холст схемы: фон корня Radix, иначе остаётся цвет схемы поставки."""
    page = palette.tokens[TokenName.SURFACE_PAGE]
    rules: list[str] = []
    if page.light is not None:
        rules.append(f'{scope} .radix-themes.radix-themes[data-is-root-theme="true"]{{background-color:{page.light}}}')
    if page.dark is not None:
        rules.append(
            f'{scope} .radix-themes.radix-themes.dark[data-is-root-theme="true"]{{background-color:{page.dark}}}'
        )
    return rules


def _palette_accent_rules(scope: str, palette: PaletteSection) -> list[str]:
    """Заливка Radix-акцента схемы: те же шаги, что переопределяет базовая схема."""
    rules: list[str] = []
    light = _accent_declarations(palette.tokens, side='light')
    dark = _accent_declarations(palette.tokens, side='dark')
    if light:
        rules.append(f'{scope} .radix-themes.radix-themes{{{";".join(light)}}}')
    if dark:
        rules.append(f'{scope} .radix-themes.radix-themes.dark{{{";".join(dark)}}}')
    return rules


def build_theme(ui: UiConfig | None = None) -> rx.Component:
    """Собрать app-level `rx.theme` из конфигурации.

    Args:
        ui: Конфигурация оформления; по умолчанию — закэшированный `UiConfig`.

    Returns:
        Theme-компонент для `RadixThemesPlugin(theme=...)`.
    """
    settings = UiConfig.load() if ui is None else ui
    theme = settings.theme
    return cast(
        'rx.Component',
        rx.theme(
            appearance=theme.appearance,
            accent_color=settings.accent_color,
            gray_color=settings.gray_color,
            radius=theme.radius,
            scaling=theme.scaling,
            panel_background=theme.panel_background,
            has_background=theme.has_background,
        ),
    )
