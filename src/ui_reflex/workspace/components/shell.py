"""Оболочка workspace: шапка, навигация, диспетчер разделов и страница входа."""

from __future__ import annotations

from typing import Any, Literal, cast

import reflex as rx
from reflex.style import set_color_mode

from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.ui_reflex.auth.components import auth_page
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.components import chat_view, support_launcher, support_widget
from src.ui_reflex.chat.state import CHAT_ROUTE, ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.headings import page_title
from src.ui_reflex.design.layout import BORDERS, BRAND, ICONS, LAYERS, LAYOUT, MOTION, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.i18n.state import I18nState
from src.ui_reflex.workspace.components.goals import goals_content
from src.ui_reflex.workspace.components.helpers import _empty_state, _notice
from src.ui_reflex.workspace.components.history import _history_content
from src.ui_reflex.workspace.components.inspector import inspector_drawer
from src.ui_reflex.workspace.components.mcp import _mcp_content
from src.ui_reflex.workspace.components.memory import _memory_content
from src.ui_reflex.workspace.components.notifications import notifications_popover
from src.ui_reflex.workspace.components.research import research_content
from src.ui_reflex.workspace.components.review import _review_content
from src.ui_reflex.workspace.components.settings import _docs_content, _settings_content
from src.ui_reflex.workspace.components.today import _today_content
from src.ui_reflex.workspace.navigation import (
    SECTION_GROUPS,
    SECTIONS,
    SPA_ANCHORS,
    Menu,
    section_spec,
    sections_in,
    sections_of_group,
)
from src.ui_reflex.workspace.state import WorkspaceState

#: Анимация ширины панели: одна кривая на collapse/expand.
_SIDEBAR_TRANSITION = f'width {MOTION.base} {MOTION.easing}'

#: Продуктовый флаг поддержки; читается один раз на импорт, как у композера.
SUPPORT_FEATURE = FeatureConfig.load().support_assistant


# `md` в Reflex 0.12.0 — 62em, поэтому порог совпадает с `rx.desktop_only`.
def _sidebar_display() -> Any:
    """Порог постоянного сайдбара: от `md` (62em)."""
    return rx.breakpoints(initial='none', md='flex')


def _mobile_display() -> Any:
    """Порог мобильной шапки: до `md` (62em)."""
    return rx.breakpoints(initial='flex', md='none')


def _label_display() -> Any:
    """Видимость подписи пункта в зависимости от состояния сайдбара."""
    return rx.cond(WorkspaceState.sidebar_open, 'block', 'none')


def _nav_item(
    section: str,
    *,
    width: Any = '100%',
    labels_visible: Any | None = None,
    center_when_collapsed: bool = True,
    tooltip_when_collapsed: bool = True,
    close_mobile: bool = False,
) -> rx.Component:
    """Пункт раздела: одна ссылка, ведущая на канонический маршрут.

    Иконка видна всегда; подпись скрывается через `display`, чтобы геометрия
    hstack не прыгала при анимации ширины. В схлопнутом сайдбаре название
    доступно тултипом справа.
    """
    display = _label_display() if labels_visible is None else labels_visible
    justify: Any = rx.cond(WorkspaceState.sidebar_open, 'start', 'center') if center_when_collapsed else 'start'
    spec = section_spec(section)
    # Ключ каталога статический, поэтому подпись реактивна: `t()` читает словарь
    # текущей локали, а не зафиксированное на сборке имя.
    label = t(spec.label_key)
    active: Any = WorkspaceState.section == section
    inner = rx.hstack(
        rx.icon(spec.icon, size=ICONS.lg, flex_shrink='0'),
        rx.text(
            label,
            font_size=TYPE.body_sm,
            # Radix-вес `medium` = 500; выбранный пункт набирает 600 — этого
            # хватает, чтобы выбор читался без второй акцентной заливки.
            weight='medium',
            font_weight=rx.cond(active, '600', '500'),
            display=display,
            white_space='nowrap',
        ),
        align='center',
        justify=justify,
        spacing='3',
        width=width,
    )
    common = {
        'custom_attrs': {
            'data-nav': section,
            'aria-label': label,
            'aria-current': rx.cond(WorkspaceState.section == section, 'page', None),
        },
        '_focus_visible': focus_outline(),
        'width': width,
        # Ссылка — flex-контейнер того же типа, что и кнопка: у inline-элемента
        # `min_height` не применяется, и заливка активного пункта выходила за
        # строку рейла, наезжая на следующий пункт.
        'display': 'flex',
        'align_items': 'center',
        'justify_content': 'start',
        'box_sizing': 'border-box',
        'min_height': SIZES.row,
        'padding': f'{SPACE.gap_xs} {SPACE.gap_sm}',
        # Полоса слева постоянной толщины: прозрачная у обычного пункта, поэтому
        # подпись не сдвигается при выборе.
        'border_left': rx.cond(
            active,
            f'{BORDERS.accent} solid {TOKENS.accent_solid}',
            f'{BORDERS.accent} solid transparent',
        ),
        'border_radius': RADII.control,
        'background': rx.cond(active, TOKENS.nav_active_bg, 'transparent'),
        'color': rx.cond(active, TOKENS.nav_active_text, TOKENS.text_primary),
        # Наведение меняет только цвет текста: заливка остаётся у активного
        # пункта, иначе два пункта выглядят выбранными одновременно.
        '_hover': {'color': TOKENS.accent_text},
    }
    if section == 'chat':
        # Активный разговор попадает в URL: reload и Back возвращают в него.
        href: str | rx.Var[str] | None = rx.cond(
            ChatState.active_conversation != '',
            '/chat/' + ChatState.active_conversation,
            '/chat',
        )
    else:
        href = spec.route
    item: rx.Component
    extra: dict[str, Any] = {}
    if section == 'docs':
        extra['on_click'] = WorkspaceState.toggle_docs
    elif close_mobile:
        # Drawer закрывается сразу, даже если маршрут не меняется.
        extra['on_click'] = WorkspaceState.close_mobile_menu
    # Каждый раздел адресуем, поэтому пункт всегда ссылка: переход делает
    # маршрут и `_load_section`, второго загрузчика через `open_section` нет.
    item = rx.link(
        inner,
        href=href,
        underline='none',
        **common,
        **extra,
    )
    if not tooltip_when_collapsed:
        return item
    # В схлопнутом виде подпись дублируем тултипом справа — как у Perplexity.
    return rx.cond(
        WorkspaceState.sidebar_open,
        item,
        rx.tooltip(item, content=label, side='right'),
    )


def _support_nav_item(
    *,
    labels_visible: Any | None = None,
    tooltip_when_collapsed: bool = True,
) -> rx.Component:
    """Служебный пункт «Помощь»: действие, а не раздел реестра.

    Поддержка живёт в плавающем окне со своим состоянием, поэтому пункт не
    получает маршрут и не попадает в `SECTION_REGISTRY`: клик открывает виджет,
    не уводя основной чат. `data-nav` остаётся стабильным селектором,
    `data-nav-href` — на случай будущего горячего ключа.
    """
    state = SUPPORT_FEATURE
    if state is FeatureState.OFF:
        return cast('rx.Component', rx.fragment())
    enabled = state is FeatureState.ON
    label = t('nav.support')
    active: Any = SupportChatState.support_widget_open
    display = _label_display() if labels_visible is None else labels_visible
    justify: rx.Var[Literal['start', 'center']] = rx.cond(WorkspaceState.sidebar_open, 'start', 'center')
    inner = rx.hstack(
        rx.icon('life_buoy', size=ICONS.lg, flex_shrink='0'),
        rx.text(
            label,
            font_size=TYPE.body_sm,
            weight='medium',
            font_weight=rx.cond(active, '600', '500'),
            display=display,
            white_space='nowrap',
        ),
        align='center',
        justify=justify,
        spacing='3',
        width='100%',
    )
    button = rx.el.button(
        inner,
        type='button',
        on_click=WorkspaceState.open_support if enabled else None,
        cursor='pointer' if enabled else 'not-allowed',
        font_family='inherit',
        font_size='inherit',
        margin='0',
        border='none',
        text_align='left',
        display='flex',
        align_items='center',
        justify_content='start',
        box_sizing='border-box',
        width='100%',
        min_height=SIZES.row,
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        border_left=rx.cond(
            active,
            f'{BORDERS.accent} solid {TOKENS.accent_solid}',
            f'{BORDERS.accent} solid transparent',
        ),
        border_radius=RADII.control,
        background=rx.cond(active, TOKENS.nav_active_bg, 'transparent'),
        color=rx.cond(active, TOKENS.nav_active_text, TOKENS.text_primary if enabled else TOKENS.text_muted),
        _hover={'color': TOKENS.accent_text} if enabled else {},
        _focus_visible=focus_outline() if enabled else {},
        custom_attrs={
            'data-nav': 'support',
            'data-nav-href': CHAT_ROUTE,
            'aria-label': label,
            'aria-disabled': 'false' if enabled else 'true',
        },
    )
    content = label if enabled else f'{label} — {t("nav.support_soon")}'
    if not tooltip_when_collapsed:
        return cast('rx.Component', button)
    item: rx.Component = rx.cond(
        WorkspaceState.sidebar_open,
        button,
        rx.tooltip(button, content=content, side='right'),
    )
    return item


def _brand(*, labels_visible: Any | None = None, center_when_collapsed: bool = True) -> rx.Component:
    """Знак бренда: коралловый квадрат и wordmark в шапке рейла.

    Форма знака (`10 10 10 3`) — рисунок логотипа, а не элемент шкалы
    поверхностей, поэтому она задаётся через `style`, а радиусы компонентов
    приходят из `RADII.*`.
    """
    display = _label_display() if labels_visible is None else labels_visible
    justify: Any = rx.cond(WorkspaceState.sidebar_open, 'start', 'center') if center_when_collapsed else 'start'
    component: rx.Component = rx.hstack(
        rx.box(
            rx.icon('mountain', size=ICONS.lg, color=TOKENS.on_brand, flex_shrink='0'),
            width='31px',
            height='34px',
            display='flex',
            align_items='center',
            justify_content='center',
            flex_shrink='0',
            background=TOKENS.accent_brand,
            style={'border_radius': '10px 10px 10px 3px'},
        ),
        rx.vstack(
            rx.text(BRAND.name, size='5', weight='bold', line_height='1.2', display=display, white_space='nowrap'),
            rx.text(
                t('nav.personal_space'),
                font_size=TYPE.micro,
                letter_spacing='0.08em',
                text_transform='uppercase',
                color=TOKENS.text_muted,
                display=display,
                white_space='nowrap',
            ),
            spacing='0',
            align_items='start',
            justify='center',
        ),
        align='center',
        justify=justify,
        spacing='2',
        width='100%',
        padding_x=SPACE.gap_sm,
        padding_y=SPACE.gap_xs,
    )
    return component


def _sidebar_toggle() -> rx.Component:
    """Кнопка свернуть/развернуть внизу панели."""
    justify: rx.Var[Literal['start', 'center']] = rx.cond(WorkspaceState.sidebar_open, 'start', 'center')
    button = rx.button(
        rx.hstack(
            rx.icon('panel-left', size=ICONS.lg, flex_shrink='0'),
            rx.text(t('nav.sidebar_collapse'), size='2', display=_label_display(), white_space='nowrap'),
            align='center',
            justify=justify,
            spacing='2',
            width='100%',
        ),
        on_click=WorkspaceState.toggle_sidebar,
        variant='ghost',
        color_scheme='gray',
        width='100%',
        justify='start',
        margin='0',
        min_height=SIZES.touch_compact,
        custom_attrs={
            'data-sidebar-toggle': 'true',
            'aria-expanded': rx.cond(WorkspaceState.sidebar_open, 'true', 'false'),
            'aria-label': t('nav.sidebar_toggle_aria'),
        },
    )
    component: rx.Component = rx.cond(
        WorkspaceState.sidebar_open,
        button,
        rx.tooltip(button, content=t('nav.sidebar_expand'), side='right'),
    )
    return component


#: Геометрия строки меню аккаунта: одна ось, полная ширина и hover на всю строку.
_PROFILE_MENU_ROW: dict[str, Any] = {
    'display': 'flex',
    'align_items': 'center',
    'justify_content': 'start',
    'width': '100%',
    'box_sizing': 'border-box',
    'min_height': SIZES.touch_compact,
    'padding': f'{SPACE.gap_xs} {SPACE.gap_sm}',
    'border_radius': RADII.control,
}


def _profile_menu_header() -> rx.Component:
    """Шапка меню: аватар, имя владельца и подпись пространства.

    Повторяет личность из триггера, но без крупного заголовка: в 224 px меню
    имя и подпись читаются одной строкой и не спорят с пунктами.
    """
    component: rx.Component = rx.hstack(
        rx.avatar(
            fallback=PrincipalState.avatar_initials,
            size='2',
            radius='full',
            variant='soft',
            flex_shrink='0',
        ),
        rx.vstack(
            rx.text(
                PrincipalState.username,
                font_size=TYPE.body_sm,
                weight='medium',
                overflow='hidden',
                text_overflow='ellipsis',
                white_space='nowrap',
                max_width='100%',
            ),
            rx.text(
                t('nav.personal_space'),
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='nowrap',
            ),
            spacing='0',
            align_items='start',
            flex='1',
            min_width='0',
        ),
        align='center',
        spacing='2',
        width='100%',
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
    )
    return component


def _profile_menu_link(label_key: str, *, icon: str, href: str, item: str) -> rx.Component:
    """Пункт-ссылка меню: иконка, подпись и общая геометрия строки.

    `Popover.Close` в Radix Themes рендерится через `asChild`, поэтому строка
    остаётся одним `<a>`: клик и переходит по адресу, и закрывает меню, без
    вложенной кнопки и второго tab-stop.
    """
    component: rx.Component = rx.popover.close(
        rx.link(
            rx.hstack(
                rx.icon(icon, size=ICONS.md, flex_shrink='0'),
                rx.text(t(label_key), font_size=TYPE.body_sm, white_space='nowrap'),
                align='center',
                spacing='2',
                width='100%',
            ),
            href=href,
            underline='none',
            color=TOKENS.text_primary,
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            _focus_visible=focus_outline(),
            custom_attrs={'data-profile-menu-item': item},
            **_PROFILE_MENU_ROW,
        )
    )
    return component


def _profile_menu_logout() -> rx.Component:
    """Выход: danger-тон и отдельная группа после разделителя.

    Нативный `<button>` вместо Radix: ghost-вариант центрирует содержимое и
    компенсирует padding отрицательными margin, из-за чего строка выхода
    выпадала из общей оси меню.
    """
    component: rx.Component = rx.popover.close(
        rx.el.button(
            rx.hstack(
                rx.icon('log-out', size=ICONS.md, flex_shrink='0'),
                rx.text(t('nav.logout'), font_size=TYPE.body_sm, white_space='nowrap'),
                align='center',
                spacing='2',
                width='100%',
            ),
            type='button',
            on_click=PrincipalState.logout,
            border='none',
            background='transparent',
            color=TOKENS.danger_text,
            cursor='pointer',
            font_family='inherit',
            font_size=TYPE.body_sm,
            text_align='left',
            _hover={'background': TOKENS.danger_bg},
            _focus_visible=focus_outline(),
            custom_attrs={'data-profile-menu-item': 'logout'},
            **_PROFILE_MENU_ROW,
        )
    )
    return component


def _profile_menu() -> rx.Component:
    """Личность владельца внизу рейла: аватар, имя и вход в настройки.

    Popover сам держит Escape, клик вне и возврат фокуса, поэтому состояние
    открытия живёт в DOM Radix и не требует websocket-раунда. Пункты меню
    размечены `data-profile-menu-item`, чтобы e2e не зависел от видимой подписи.
    """
    display = _label_display()
    component: rx.Component = rx.popover.root(
        rx.popover.trigger(
            rx.button(
                rx.avatar(
                    fallback=PrincipalState.avatar_initials,
                    size='2',
                    radius='full',
                    variant='soft',
                    flex_shrink='0',
                ),
                rx.vstack(
                    rx.text(
                        PrincipalState.username,
                        size='2',
                        weight='medium',
                        truncate=True,
                        display=display,
                        white_space='nowrap',
                        max_width='100%',
                    ),
                    rx.text(
                        t('nav.personal_space'),
                        font_size=TYPE.micro,
                        color=TOKENS.text_muted,
                        display=display,
                        white_space='nowrap',
                    ),
                    spacing='0',
                    align_items='start',
                    flex='1',
                    min_width='0',
                ),
                variant='ghost',
                width='100%',
                padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
                justify='start',
                custom_attrs={
                    'aria-label': t('nav.profile_aria'),
                    'title': t('nav.profile_aria'),
                },
                _focus_visible=focus_outline(),
            ),
        ),
        rx.popover.content(
            rx.vstack(
                _profile_menu_header(),
                rx.vstack(
                    _profile_menu_link('nav.settings', icon='settings', href='/profile/settings', item='settings'),
                    rx.separator(width='100%', margin_y=SPACE.gap_xs),
                    _profile_menu_logout(),
                    spacing='1',
                    width='100%',
                    align_items='stretch',
                ),
                spacing='2',
                width='100%',
                align_items='stretch',
            ),
            side='bottom',
            align='end',
            width=LAYOUT.nav_width,
            padding=SPACE.gap_sm,
            background=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            custom_attrs={'data-profile-menu': 'true', 'aria-label': t('nav.profile_menu')},
        ),
    )
    return component


def _nav_group_label(label_key: str, *, labels_visible: Any | None = None) -> rx.Component:
    """Подпись группы рейла: мелкий капс с разрядкой, как eyebrow макета."""
    display = _label_display() if labels_visible is None else labels_visible
    component: rx.Component = rx.text(
        t(label_key),
        font_size=TYPE.micro,
        letter_spacing='0.08em',
        text_transform='uppercase',
        color=TOKENS.text_muted,
        display=display,
        white_space='nowrap',
        padding_x=SPACE.gap_sm,
        padding_top=SPACE.gap_sm,
    )
    return component


def _nav_groups(*, labels_visible: Any | None = None, close_mobile: bool = False) -> rx.Component:
    """Пункты рейла по визуальным группам с подписями.

    Группа задаёт только порядок и заголовок блока; видимость раздела
    определяет `Menu`, поэтому скрытые разделы сюда не попадают.
    """
    blocks: list[rx.Component] = []
    for group, label_key in SECTION_GROUPS:
        members = sections_of_group(group)
        if not members:
            continue
        blocks.append(
            rx.vstack(
                _nav_group_label(label_key, labels_visible=labels_visible),
                *[
                    _nav_item(
                        section,
                        labels_visible=labels_visible,
                        center_when_collapsed=not close_mobile,
                        tooltip_when_collapsed=not close_mobile,
                        close_mobile=close_mobile,
                    )
                    for section in members
                ],
                spacing='1',
                width='100%',
                align_items='start',
            ),
        )
    component: rx.Component = rx.vstack(*blocks, spacing='1', width='100%', align_items='start')
    return component


def _mobile_menu() -> rx.Component:
    """Мобильное меню — выезжающий слева drawer."""
    component: rx.Component = rx.box(
        rx.drawer.root(
            rx.drawer.trigger(
                rx.button(
                    rx.icon('menu', size=ICONS.xl),
                    variant='ghost',
                    aria_label=t('nav.open_menu'),
                    custom_attrs={
                        'data-mobile-menu': 'true',
                        'aria-expanded': rx.cond(WorkspaceState.mobile_menu_open, 'true', 'false'),
                    },
                ),
            ),
            rx.drawer.overlay(z_index=LAYERS.drawer),
            rx.drawer.portal(
                rx.drawer.content(
                    rx.vstack(
                        _brand(labels_visible='block', center_when_collapsed=False),
                        rx.vstack(
                            _nav_groups(labels_visible='block', close_mobile=True),
                            rx.separator(width='100%'),
                            *[
                                _nav_item(
                                    section,
                                    labels_visible='block',
                                    center_when_collapsed=False,
                                    tooltip_when_collapsed=False,
                                    close_mobile=True,
                                )
                                for section in sections_in(Menu.SECONDARY)
                            ],
                            rx.separator(width='100%'),
                            *[
                                _nav_item(
                                    section,
                                    labels_visible='block',
                                    center_when_collapsed=False,
                                    tooltip_when_collapsed=False,
                                    close_mobile=True,
                                )
                                for section in sections_in(Menu.UTILITY)
                            ],
                            _support_nav_item(labels_visible='block', tooltip_when_collapsed=False),
                            rx.separator(width='100%'),
                            spacing='1',
                            width='100%',
                            flex='1',
                            min_height='0',
                            overflow_y='auto',
                            align_items='start',
                        ),
                        height='100%',
                        width='100%',
                        spacing='3',
                        padding='0.75rem',
                        custom_attrs={'data-mobile-nav': 'true'},
                    ),
                    top='auto',
                    right='auto',
                    height='100%',
                    width=LAYOUT.drawer_width,
                    background=TOKENS.surface_chrome,
                    custom_attrs={
                        'aria-label': t('nav.menu_aria'),
                        'aria-modal': 'true',
                    },
                ),
                width='100%',
            ),
            direction='left',
            open=WorkspaceState.mobile_menu_open,
            on_open_change=WorkspaceState.set_mobile_menu_open,
        ),
        display=_mobile_display(),
    )
    return component


def _section_title() -> Any:
    """Подпись текущего раздела: ключи каталога статические, выбор — по state."""
    return rx.match(
        WorkspaceState.section,
        *[(section, t(section_spec(section).label_key)) for section in SECTIONS],
        t('nav.today'),
    )


def _theme_toggle() -> rx.Component:
    """Выбор темы: светлая, тёмная или как в системе.

    `appearance = "inherit"` в `config/ui.toml` означает, что по умолчанию
    приложение следует `prefers-color-scheme`. Пункт «Система» возвращает к
    этому режиму после явного выбора; значение хранится в `localStorage`
    браузера, поэтому серверное состояние и websocket-раунд не нужны.
    """
    trigger = rx.dropdown_menu.trigger(
        rx.button(
            # Иконка выбирается CSS, а не сервером: ночь определяется по часам
            # устройства клиента, а тема — классом `.dark`. Видимы обе, показ
            # переключают `assets/time-of-day.css` и `assets/time-of-day.js`.
            rx.el.span(
                rx.icon('sun', size=ICONS.lg),
                custom_attrs={'data-theme-icon': 'sun', 'aria-hidden': 'true'},
            ),
            rx.el.span(
                rx.icon('moon', size=ICONS.lg),
                custom_attrs={'data-theme-icon': 'moon', 'aria-hidden': 'true'},
            ),
            variant='ghost',
            size='2',
            min_width=SIZES.touch_min,
            min_height=SIZES.touch_min,
            padding='0',
            margin='0',
            border_radius=RADII.control,
            background='transparent',
            aria_label=t('nav.theme_toggle'),
            _hover={'background': TOKENS.surface_muted_bg},
            _focus_visible=focus_outline(),
        ),
        custom_attrs={'data-theme-toggle': 'true'},
    )
    # Готовый `rx.color_mode.button(allow_system=True)` подписывает пункты
    # по-английски (Light/Dark/System) — в русском интерфейсе это дефект
    # локализации. Меню собирается своё, а событие берётся из Reflex.
    component: rx.Component = rx.dropdown_menu.root(
        trigger,
        rx.dropdown_menu.content(
            rx.dropdown_menu.item(t('nav.theme_light'), on_click=set_color_mode('light')),
            rx.dropdown_menu.item(t('nav.theme_dark'), on_click=set_color_mode('dark')),
            rx.dropdown_menu.item(t('nav.theme_system'), on_click=set_color_mode('system')),
        ),
    )
    return component


def _header() -> rx.Component:
    """Верхняя закреплённая панель: где я и что можно сделать.

    Слева — крошка «Личное пространство» и заголовок раздела; справа — тема и
    триггер инспектора. Бренд живёт в рейле, меню аккаунта — в его футере,
    поэтому в шапке нет второй копии «Документации».
    """
    component: rx.Component = rx.el.header(
        rx.hstack(
            _mobile_menu(),
            rx.vstack(
                rx.text(
                    t('nav.personal_space'),
                    font_size=TYPE.micro,
                    letter_spacing='0.08em',
                    text_transform='uppercase',
                    color=TOKENS.text_muted,
                    white_space='nowrap',
                ),
                rx.text(
                    _section_title(),
                    font_size=TYPE.meta,
                    weight='medium',
                    font_weight='600',
                    color=TOKENS.text_primary,
                    white_space='nowrap',
                ),
                spacing='0',
                align_items='start',
                justify='center',
                height='100%',
            ),
            rx.spacer(),
            notifications_popover(),
            _theme_toggle(),
            inspector_drawer(),
            width='100%',
            height='100%',
            align_items='center',
            spacing='3',
            padding_x=SPACE.gap_lg,
        ),
        rx.el.div(
            id='logout-error',
            style={'display': 'none', 'color': TOKENS.danger_text, 'font_size': '0.75rem'},
        ),
        position='sticky',
        top='0',
        z_index=LAYERS.header,
        width='100%',
        height=LAYOUT.header_height,
        background=TOKENS.surface_chrome,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        custom_attrs={'data-header': 'true'},
    )
    return component


def _sidebar() -> rx.Component:
    """Закреплённый слева рейл разделов; схлопывается до иконок.

    Верх — бренд, ниже — группы пунктов с подписями, в футере — служебные
    ссылки, личность владельца и переключатель ширины. Активный пункт
    сохраняет левую акцентную полосу: это проектное требование, а не деталь
    макета.
    """
    secondary = sections_in(Menu.SECONDARY)
    secondary_block: rx.Component = (
        rx.vstack(
            rx.separator(width='100%'),
            *[_nav_item(section) for section in secondary],
            spacing='1',
            width='100%',
            align_items='start',
        )
        if secondary
        else rx.fragment()
    )
    component: rx.Component = rx.el.nav(
        _brand(),
        rx.vstack(
            _nav_groups(),
            secondary_block,
            spacing='1',
            width='100%',
            flex='1',
            min_height='0',
            overflow_y='auto',
            align_items='start',
        ),
        rx.separator(width='100%'),
        rx.vstack(
            *[_nav_item(section) for section in sections_in(Menu.UTILITY)],
            spacing='1',
            width='100%',
            align_items='start',
        ),
        _profile_menu(),
        _sidebar_toggle(),
        height='100dvh',
        width=rx.cond(WorkspaceState.sidebar_open, LAYOUT.nav_width, LAYOUT.nav_collapsed_width),
        flex_shrink='0',
        display=_sidebar_display(),
        flex_direction='column',
        align_items='start',
        gap=SPACE.gap_md,
        padding_top=SPACE.gap_lg,
        padding_bottom=SPACE.gap_md,
        # В схлопнутом рейле боковые отступы уже: иначе 18 px иконка не
        # помещается в 56 px вместе с padding пункта.
        padding_x=rx.cond(WorkspaceState.sidebar_open, SPACE.gap_md, SPACE.gap_xs),
        overflow_x='hidden',
        background=TOKENS.surface_chrome,
        border_right=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        position='sticky',
        top='0',
        z_index=LAYERS.sidebar,
        class_name='sidebar-panel',
        style={'transition': _SIDEBAR_TRANSITION},
        custom_attrs={'data-sidebar': 'true', 'aria-label': t('nav.rail_aria')},
    )
    return component


def _hidden_nav_targets() -> rx.Component:
    """SPA-ссылки для разделов без видимого пункта рейла.

    Горячая клавиша находит скрытый `<a>` и кликает его, поэтому переход остаётся
    клиентским и не теряет черновик чата. «Документация» и «Настройки» — видимые
    ссылки и якорей не требуют. Ссылки исключены из tab-порядка и скрыты от
    скринридера.
    """
    links = [
        rx.link(
            t(section_spec(section).label_key),
            href=section_spec(section).route,
            underline='none',
            on_click=WorkspaceState.close_mobile_menu,
            custom_attrs={'data-nav-target': section, 'aria-hidden': 'true', 'tabindex': '-1'},
            position='absolute',
            width='1px',
            height='1px',
            overflow='hidden',
        )
        for section in SPA_ANCHORS
    ]
    component: rx.Component = rx.box(*links, width='0', height='0', overflow='hidden')
    return component


def _placeholder_content(title: Any, text: Any) -> rx.Component:
    """Честный экран для раздела, который ещё не реализован."""
    component: rx.Component = rx.vstack(
        page_title(title),
        _notice(),
        _empty_state(t('workspace.placeholder.designed'), text),
        spacing='5',
        width='100%',
    )
    return component


def _content() -> rx.Component:
    """Выбрать предметное окно по активному разделу."""
    component: rx.Component = rx.match(
        WorkspaceState.section,
        ('today', _today_content()),
        ('memory', _memory_content()),
        ('mcp', _mcp_content()),
        ('history', _history_content()),
        ('chat', chat_view()),
        ('docs', _docs_content()),
        ('settings', _settings_content()),
        ('goals', goals_content()),
        ('research', research_content()),
        ('review', _review_content()),
        _placeholder_content(t('workspace.placeholder.unknown_title'), t('workspace.placeholder.unknown')),
    )
    return component


def _login_page() -> rx.Component:
    """Вход, регистрация и восстановление — одна карточка без дублей форм."""
    component: rx.Component = auth_page()
    return component


def _authenticated_shell() -> rx.Component:
    """Навигация и предметное окно для проверенной сессии."""
    component: rx.Component = rx.box(
        _hidden_nav_targets(),
        # Skip-link первым в tab-порядке: с клавиатуры можно сразу уйти из меню.
        # Нативный `<a>` обязателен: `rx.link` обрабатывает переход как SPA-маршрут
        # и не переводит фокус на `#workspace-main`, а браузер это делает.
        rx.el.a(
            t('nav.to_content'),
            href='#workspace-main',
            # Браузерный переход по фрагменту не забирает фокус у ссылки в этом
            # приложении, поэтому цель фокусируется явно (клиентский скрипт).
            on_click=rx.call_script("document.getElementById('workspace-main')?.focus()"),
            position='absolute',
            left='-9999px',
            top='0',
            padding='0.5em 1em',
            background=TOKENS.surface_chrome,
            border_radius=RADII.control,
            z_index=LAYERS.critical,
            _focus={'left': '0.5em', 'top': '0.5em'},
        ),
        rx.hstack(
            _sidebar(),
            rx.vstack(
                _header(),
                # Кадр раздела: definite height от `100dvh`-колонки. Он только
                # клипует, поэтому шапка и сайдбар не участвуют в прокрутке.
                rx.box(
                    # У чата регион не прокручивается (скроллит транскрипт), у
                    # остальных — единственный вертикальный скроллер раздела.
                    rx.box(
                        # Колонка продукта: одна ширина `content_width` для
                        # ленты, композера и карточек; отступы — на скроллере,
                        # поэтому полоса прокрутки стоит у края области.
                        rx.el.main(
                            _content(),
                            width='100%',
                            # Чат — рабочая поверхность с инспектором: 720 ленты
                            # плюс 320 панели шире читательской колонки. Прочие
                            # экраны расширяют свои кластеры вместе с макетом.
                            max_width=rx.cond(
                                WorkspaceState.section == 'chat',
                                LAYOUT.workspace_max_width,
                                rx.cond(
                                    # Проверка держит вторую колонку (область
                                    # изменения), поэтому читательской ширины мало.
                                    WorkspaceState.section == 'review',
                                    LAYOUT.workspace_max_width,
                                    LAYOUT.content_width,
                                ),
                            ),
                            margin='0 auto',
                            display='flex',
                            flex_direction='column',
                            flex='1',
                            min_height='0',
                            custom_attrs={'id': 'workspace-main', 'tabindex': '-1'},
                        ),
                        flex='1',
                        min_height='0',
                        min_width='0',
                        width='100%',
                        max_width=LAYOUT.workspace_max_width,
                        margin='0 auto',
                        display='flex',
                        flex_direction='column',
                        padding_x=rx.breakpoints(
                            initial=SPACE.gap_md,
                            sm=SPACE.gap_lg,
                            md=LAYOUT.page_padding,
                        ),
                        # Чат занимает всю высоту области: вертикальный отступ
                        # отнимал бы место у ленты на низком вьюпорте.
                        padding_y=rx.cond(WorkspaceState.section == 'chat', '0', LAYOUT.page_padding),
                        overflow_y=rx.cond(WorkspaceState.section == 'chat', 'hidden', 'auto'),
                        # Скрытый `input` Radix Checkbox абсолютный: без своего
                        # containing block он растягивает корень и даёт полосу фона.
                        position='relative',
                        custom_attrs={'data-workspace-scroll': 'true'},
                    ),
                    flex='1',
                    min_height='0',
                    min_width='0',
                    width='100%',
                    height='100%',
                    overflow='hidden',
                    display='flex',
                    flex_direction='column',
                ),
                spacing='0',
                width='100%',
                min_width='0',
                height='100dvh',
                overflow='hidden',
            ),
            width='100%',
            height='100dvh',
            align_items='stretch',
            spacing='0',
        ),
        support_launcher(),
        support_widget(),
        width='100%',
        height='100dvh',
        overflow='hidden',
        background=TOKENS.surface_page,
        custom_attrs={'data-locale': I18nState.locale, 'data-palette': PrincipalState.palette},
    )
    return component


def _boot_page() -> rx.Component:
    """Кадр до проверки сессии: нейтральный скелет вместо чужого экрана.

    Пререндер HTML не знает cookie-сессию, поэтому `authenticated=False` там
    означает «ещё не проверено». Форма входа по этому дефолту мигала бы перед
    вошедшим пользователем (`auth-flash`), а рабочая оболочка — перед анонимом.
    Кадр намеренно не несёт `data-palette`: `palette.js` запоминает
    первый увиденный атрибут как подсказку и «отравил» бы выбор пользователя
    схемой поставки.
    """
    widths = ('100%', '92%', '76%')
    component: rx.Component = rx.box(
        rx.vstack(
            *[rx.skeleton(height=SIZES.row, width=widths[index % len(widths)]) for index in range(3)],
            spacing='2',
            width='100%',
            max_width=LAYOUT.content_width,
        ),
        width='100%',
        height='100dvh',
        overflow='hidden',
        display='flex',
        align_items='center',
        justify_content='center',
        padding=LAYOUT.page_padding,
        background=TOKENS.surface_page,
        role='status',
        aria_busy='true',
        aria_label=t('common.loading'),
        custom_attrs={'data-boot': 'true'},
    )
    return component


def workspace_page() -> rx.Component:
    """Страница рабочей области: проверка сессии, вход либо навигация + окно.

    Внешняя ветка — `auth_checked`, а не `is_hydrated`: гидратация заканчивается
    только после чтения всех read-моделей и мигает на SPA-переходах, тогда как
    проверка сессии происходит один раз и переживает переход между разделами.
    """
    component: rx.Component = rx.cond(
        PrincipalState.auth_checked,
        rx.cond(
            PrincipalState.authenticated,
            _authenticated_shell(),
            _login_page(),
        ),
        _boot_page(),
    )
    return component
