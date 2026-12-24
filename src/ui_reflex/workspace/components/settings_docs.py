"""Секция документации настроек."""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.headings import eyebrow, page_lead, page_title, section_title
from src.ui_reflex.design.layout import (
    BORDERS,
    ICONS,
    LAYOUT,
    RADII,
    SIZES,
    SPACE,
    TABLE_OF_CONTENTS_LINE_HEIGHT,
    TYPE,
    narrow_container,
)
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, MARKDOWN_STYLE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.components.helpers import (
    _empty_state,
    _local_notice,
)
from src.ui_reflex.workspace.docs_state import DocsState


def _doc_row(item: Any) -> rx.Component:
    """Пункт оглавления: подпись, необязательная группа и признак выбора."""
    selected = DocsState.docs_selected == item['path']
    component: rx.Component = rx.el.button(
        rx.vstack(
            rx.text(
                item['label'],
                font_size=TYPE.body,
                white_space='nowrap',
                overflow='hidden',
                text_overflow='ellipsis',
                width='100%',
            ),
            rx.cond(
                item['group'] != '',
                rx.text(item['group'], font_size=TYPE.micro, color=TOKENS.text_subtle),
                rx.fragment(),
            ),
            spacing='0',
            align_items='start',
            width='100%',
        ),
        type='button',
        on_click=DocsState.open_doc(item['path']),
        aria_label=t('workspace.docs.open_document'),
        custom_attrs={
            'data-doc': item['path'],
            'title': item['label'],
            'aria-current': rx.cond(selected, 'page', 'false'),
        },
        width='100%',
        min_height=SIZES.row,
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        margin='0',
        border='none',
        border_left=rx.cond(
            selected,
            f'{BORDERS.accent} solid {TOKENS.accent_text}',
            f'{BORDERS.accent} solid transparent',
        ),
        border_radius=RADII.control,
        display='flex',
        align_items='center',
        justify_content='flex-start',
        text_align='left',
        font_family='inherit',
        # Оглавление справки — основная навигация, а не подпись: держим рабочий кегль.
        font_size=TYPE.body,
        line_height=TABLE_OF_CONTENTS_LINE_HEIGHT,
        cursor='pointer',
        background=rx.cond(selected, TOKENS.accent_subtle_bg, 'transparent'),
        color=rx.cond(selected, TOKENS.accent_text, TOKENS.text_primary),
        _hover={'background': rx.cond(selected, TOKENS.accent_subtle_bg, TOKENS.surface_muted_bg)},
        _focus_visible=focus_outline(),
    )
    return component


def _docs_content() -> rx.Component:
    """Справка: оглавление слева, выбранный документ — читаемой колонкой."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.vstack(
                eyebrow(t('workspace.docs.eyebrow')),
                page_title(t('workspace.docs.title'), aria_label=t('workspace.docs.title')),
                page_lead(t('workspace.docs.subtitle')),
                spacing='2',
                align_items='start',
                flex='1',
                min_width='0',
            ),
            rx.cond(
                DocsState.has_docs_document,
                rx.button(
                    rx.hstack(
                        rx.icon('arrow-left', size=ICONS.sm),
                        rx.text(t('workspace.docs.back_to_toc')),
                        spacing='2',
                        align='center',
                    ),
                    type='button',
                    size='1',
                    variant='ghost',
                    color_scheme='gray',
                    on_click=DocsState.close_doc,
                ),
                rx.fragment(),
            ),
            width='100%',
            spacing='4',
            align='start',
            justify='between',
            wrap='wrap',
        ),
        rx.cond(
            DocsState.docs_notice != '',
            _local_notice(
                DocsState.docs_notice,
                DocsState.docs_notice_kind,
                max_width=LAYOUT.reading_width,
            ),
        ),
        rx.flex(
            # На узком экране первой идёт страница, а оглавление — после неё:
            # 13 ссылок перед текстом отодвигали сам документ за пределы экрана.
            rx.box(
                rx.cond(
                    DocsState.has_docs_document,
                    rx.vstack(
                        section_title(DocsState.docs_title),
                        # Документация — доверенный файл репозитория, но сырой HTML
                        # всё равно не рендерим: разметку задаёт markdown.
                        narrow_container(
                            rx.markdown(
                                DocsState.docs_body,
                                use_raw=False,
                                style=MARKDOWN_STYLE,
                                component_map=MARKDOWN_COMPONENT_MAP,
                                width='100%',
                            ),
                            width=LAYOUT.reading_width,
                        ),
                        custom_attrs={
                            'id': 'docs-content',
                            'data-doc-path': DocsState.docs_selected,
                        },
                        spacing='3',
                        width='100%',
                        align_items='start',
                    ),
                    _empty_state(
                        t('workspace.docs.empty_title'),
                        t('workspace.docs.empty_hint'),
                        icon='book-open',
                    ),
                ),
                width='100%',
                padding_left=rx.breakpoints(initial='0', md=SPACE.gap_md),
                order=rx.breakpoints(initial='1', md='2'),
            ),
            rx.box(
                rx.vstack(
                    rx.text(t('workspace.docs.toc'), font_size=TYPE.meta, color=TOKENS.text_secondary),
                    rx.cond(
                        DocsState.has_docs,
                        rx.vstack(rx.foreach(DocsState.docs, _doc_row), spacing='1', width='100%'),
                        _empty_state(
                            t('workspace.docs.unavailable_title'),
                            t('workspace.docs.notice_unavailable'),
                            icon='book-open',
                        ),
                    ),
                    spacing='2',
                    width='100%',
                    align_items='start',
                ),
                width=rx.breakpoints(initial='100%', md=LAYOUT.docs_nav_width),
                min_width=rx.breakpoints(initial='0', md=LAYOUT.docs_nav_min_width),
                padding_right=rx.breakpoints(initial='0', md=SPACE.gap_sm),
                padding_bottom=rx.breakpoints(initial=SPACE.gap_md, md='0'),
                border_right=rx.breakpoints(initial='none', md=f'{BORDERS.hairline} solid {TOKENS.border_default}'),
                border_bottom=rx.breakpoints(initial=f'{BORDERS.hairline} solid {TOKENS.border_default}', md='none'),
                order=rx.breakpoints(initial='2', md='1'),
            ),
            direction=rx.breakpoints(initial='column', md='row'),
            width='100%',
            align='start',
            spacing='4',
        ),
        spacing='4',
        width='100%',
        align_items='start',
    )
    return component
