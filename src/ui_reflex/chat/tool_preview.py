"""Раскрываемое превью tool-вызова: аргументы и результат.

Общий строитель для чата и «Истории»: обе ленты читают одни и те же поля
`args_preview`/`result_preview`, поэтому вид и ограничения не расходятся.
Содержимое показывается только текстом: HTML/Markdown инструмента не
исполняется.

Своего скролла у блоков нет: прокрутка принадлежит ленте, иначе в одной
колонке появляется третий вложенный скроллер и раскрытие начинает вытеснять
ответ.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import RADII, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['tool_preview_sections']


def _preview_block(label: Any, value: Any, truncated: Any) -> rx.Component:
    """Один блок превью: подпись, маркер усечения и текст без своей прокрутки."""
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(label, font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.cond(
                truncated == '1',
                rx.text(t('chat.tool_preview.truncated'), font_size=TYPE.meta, color=TOKENS.text_subtle),
            ),
            spacing='1',
            align='center',
        ),
        rx.el.pre(
            value,
            white_space='pre-wrap',
            word_break='break-word',
            font_family=FONT_MONO,
            font_size=TYPE.meta,
            margin='0.35em 0 0',
            padding='0.5em',
            background=TOKENS.surface_muted_bg,
            border_radius=RADII.compact,
            color=TOKENS.text_secondary,
        ),
        spacing='1',
        width='100%',
        align_items='start',
    )
    return component


def tool_preview_sections(item: Any) -> rx.Component:
    """Секции аргументов и результата для строки действия.

    Args:
        item: Строка `ChatView.activity`/`run_activity` с полями
            `args_preview`, `result_preview`, `args_truncated`,
            `result_truncated`.

    Returns:
        Вертикальный стек раскрываемых блоков; пустые секции не рендерятся.
    """
    component: rx.Component = rx.vstack(
        rx.cond(
            item['args_preview'] != '',
            _preview_block(t('chat.tool_preview.args'), item['args_preview'], item['args_truncated']),
            rx.fragment(),
        ),
        rx.cond(
            item['result_preview'] != '',
            rx.vstack(
                _preview_block(t('chat.tool_preview.result'), item['result_preview'], item['result_truncated']),
                rx.text(
                    t('chat.tool_preview.untrusted'),
                    font_size=TYPE.meta,
                    color=TOKENS.text_subtle,
                ),
                spacing='1',
                width='100%',
                align_items='start',
            ),
            rx.fragment(),
        ),
        spacing='1',
        width='100%',
        align_items='start',
    )
    return component
