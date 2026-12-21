"""Страницы shell: мобильное меню, выбор раздела, вход, загрузка и workspace_page."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.auth.components import auth_page
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.components import chat_view, support_launcher, support_widget
from src.ui_reflex.design.headings import page_title
from src.ui_reflex.design.layout import LAYERS, LAYOUT, RADII, SIZES, SPACE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.i18n.state import I18nState
from src.ui_reflex.workspace.components.goals import goals_content
from src.ui_reflex.workspace.components.helpers import _SKELETON_WIDTHS, _empty_state, _notice
from src.ui_reflex.workspace.components.history import _history_content
from src.ui_reflex.workspace.components.mcp import _mcp_content
from src.ui_reflex.workspace.components.memory import _memory_content
from src.ui_reflex.workspace.components.research import research_content
from src.ui_reflex.workspace.components.review import _review_content
from src.ui_reflex.workspace.components.settings import _docs_content, _settings_content
from src.ui_reflex.workspace.components.shell_chrome import (
    _header,
    _sidebar,
)
from src.ui_reflex.workspace.components.shell_navigation import (
    _hidden_nav_targets,
)
from src.ui_reflex.workspace.components.today import _today_content
from src.ui_reflex.workspace.state import WorkspaceState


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
    вошедшим пользователем (`auth-flash`), а оболочка с профилем — перед
    анонимом. Кадр намеренно не несёт `data-palette`: `palette.js` запоминает
    первый увиденный атрибут как подсказку и «отравил» бы выбор пользователя
    схемой поставки.
    """
    component: rx.Component = rx.box(
        rx.vstack(
            *[
                rx.skeleton(height=SIZES.row, width=_SKELETON_WIDTHS[index % len(_SKELETON_WIDTHS)])
                for index in range(3)
            ],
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
