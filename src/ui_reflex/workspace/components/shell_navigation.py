"""Навигация shell: меню разделов, рейл, группы и скрытые SPA-якоря."""

from __future__ import annotations

from typing import Any, Literal, cast

import reflex as rx

from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, ICONS, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.navigation import (
    SECTION_GROUPS,
    SPA_ANCHORS,
    conversation_route,
    section_route,
    section_spec,
    sections_of_group,
)
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

#: Продуктовый флаг поддержки; читается один раз на импорт, как у композера.
SUPPORT_FEATURE = FeatureConfig.load().support_assistant


# `md` в Reflex 0.12.0 — 62em, поэтому порог совпадает с `rx.desktop_only`.
def _sidebar_display() -> Any:
    """Порог постоянного сайдбара: от `md` (62em)."""
    return rx.breakpoints(initial='none', md='flex')


def _mobile_display() -> Any:
    """Порог мобильной шапки: до `md` (62em)."""
    return rx.breakpoints(initial='flex', md='none')


def _sidebar_support_display() -> Any:
    """Порог пункта «Помощь» в боковой панели: только от `md` (62em) до `lg` (80em)."""
    return rx.breakpoints(initial='none', md='block', lg='none')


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
    children: list[Any] = [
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
    ]
    # Живые счётчики агентной среды: ожидающие решения и активные запуски
    # видны в рейле, а не только на открытом разделе.
    if section == 'today':
        children.append(
            rx.box(
                rx.cond(
                    RunsState.pending_count > 0,
                    status_badge(RunsState.pending_count, 'warning', size='1'),
                    rx.fragment(),
                ),
                margin_left='auto',
                display=display,
                flex_shrink='0',
            )
        )
    elif section == 'chat':
        children.append(
            rx.box(
                rx.cond(
                    RunsState.active_runs_count > 0,
                    status_badge(RunsState.active_runs_count, 'accent', size='1'),
                    rx.fragment(),
                ),
                margin_left='auto',
                display=display,
                flex_shrink='0',
            )
        )
    inner = rx.hstack(
        *children,
        align='center',
        justify=justify,
        spacing='3',
        width=width,
    )
    common: dict[str, Any] = {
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
        href: Any = rx.cond(
            ChatState.active_conversation != '',
            conversation_route(ChatState.active_conversation),
            section_route('chat'),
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
            'data-nav-href': section_route('chat'),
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


def _sidebar_support_item() -> rx.Component:
    """Пункт «Помощь» в боковой панели только на ширине от `md` до `lg`.

    Ниже `md` (62em) вход живёт в мобильном меню, начиная с `lg` (80em) — в
    плавающей кнопке `support_launcher`. На `[md, lg)` оба скрыты.
    """
    if SUPPORT_FEATURE is FeatureState.OFF:
        return cast('rx.Component', rx.fragment())
    component: rx.Component = rx.box(
        _support_nav_item(),
        width='100%',
        display=_sidebar_support_display(),
        custom_attrs={'data-sidebar-support': 'true'},
    )
    return component


def _nav_group_label(label_key: str, *, labels_visible: Any | None = None) -> rx.Component:
    """Подпись группы рейла: мелкий капс с разрядкой, как eyebrow макета."""
    display = _label_display() if labels_visible is None else labels_visible
    component: rx.Component = rx.text(
        t(label_key),
        font_size=TYPE.micro,
        letter_spacing=TYPE.eyebrow_tracking,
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
