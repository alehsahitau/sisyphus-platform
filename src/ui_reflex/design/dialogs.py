"""Диалоги подтверждения для разрушающих действий.

Radix держит открытие диалога на клиенте: обработчик вызывается только после
явного нажатия кнопки в диалоге. Компонент общий для разделов и чата, чтобы
подтверждение отзыва ссылок и удаления конфигураций выглядело одинаково.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.design.layout import TYPE
from src.ui_reflex.i18n import t

__all__ = ['confirm_dialog']

#: Подпись по умолчанию — Var каталога: вычисляется один раз при импорте, поэтому
#: значение остаётся реактивным и не нарушает запрет на вызов в аргументах.
_DEFAULT_CONFIRM_LABEL: Any = t('common.delete')


def confirm_dialog(
    trigger: rx.Component,
    *,
    title: Any,
    description: Any,
    on_confirm: Any,
    confirm_label: Any = _DEFAULT_CONFIRM_LABEL,
    confirm_attrs: dict[str, Any] | None = None,
    confirm_color_scheme: Literal['red', 'gray'] = 'red',
) -> rx.Component:
    """Обернуть кнопку-триггер диалогом подтверждения.

    Args:
        trigger: Кнопка, открывающая диалог; её обработчик не вызывается.
        title: Заголовок диалога.
        description: Последствия действия простыми словами.
        on_confirm: Событие, выполняющее действие после подтверждения.
        confirm_label: Подпись подтверждающей кнопки.
        confirm_attrs: Дополнительные `data-*`-атрибуты подтверждения.
        confirm_color_scheme: Цвет подтверждения: `red` — удаление данных,
            `gray` — неразрушающий отказ (предложение не применяется).
    """
    component: rx.Component = rx.alert_dialog.root(
        rx.alert_dialog.trigger(trigger),
        rx.alert_dialog.content(
            rx.alert_dialog.title(title),
            rx.alert_dialog.description(description, font_size=TYPE.body),
            rx.hstack(
                rx.alert_dialog.cancel(rx.button(t('common.cancel'), variant='soft', color_scheme='gray', size='1')),
                rx.alert_dialog.action(
                    rx.button(
                        confirm_label,
                        color_scheme=confirm_color_scheme,
                        size='1',
                        on_click=on_confirm,
                        custom_attrs=confirm_attrs or {},
                    ),
                ),
                spacing='2',
                justify='end',
                width='100%',
            ),
            size='2',
        ),
    )
    return component
