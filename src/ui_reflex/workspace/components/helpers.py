"""Общие строители workspace: уведомление, пустое состояние, поле формы и строка списка.

Пустое состояние и плотная строка живут здесь, потому что одинаково выглядят во
всех разделах: рамка, отступы и следующий шаг не должны расходиться от экрана к
экрану. Форма получает постоянную подпись над полем: `placeholder` — пример
значения, а не имя поля.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.design.layout import (
    BORDERS,
    COMPONENTS,
    ICONS,
    LAYOUT,
    SPACE,
    TYPE,
    narrow_container,
)
from src.ui_reflex.design.notices import notice
from src.ui_reflex.design.surfaces import SKELETON_WIDTHS, SURFACE_PLAIN_PANEL, skeleton_rows, surface_style
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.workspace.state import WorkspaceState

__all__ = [
    'FORM_MAX_WIDTH',
    '_SKELETON_WIDTHS',
    '_empty_or_skeleton',
    '_empty_row',
    '_empty_state',
    '_form_field',
    '_form_panel',
    '_kv',
    '_list_row',
    '_local_notice',
    '_notice',
    '_primary',
    '_skeleton',
    '_visible_poll_trigger',
]

#: Одна колонка формы: поля не растягиваются на всю ширину карточки.
FORM_MAX_WIDTH = LAYOUT.form_width

#: Потолок пустого состояния: короткая карточка, а не полоса на весь экран.
_EMPTY_MAX_WIDTH = LAYOUT.panel_width

#: Знак пустого состояния: заметно, но не громче заголовка раздела.
_EMPTY_ICON = COMPONENTS.empty_icon


def _local_notice(text: Any, kind: Any, *, max_width: str | None = None) -> rx.Component:
    """Локальное сообщение раздела: тон и `role` собирает `design.notices`.

    Имя сохранено: на него ссылаются разделы и тесты, а контракт сообщения
    (пара токенов, `data-notice`, режим объявления) живёт в одном месте.
    """
    component: rx.Component = notice(text, kind, max_width=max_width)
    return component


def _notice() -> rx.Component:
    """Служебное сообщение workspace: тон выбирает палитру, а не одна жёлтая плашка.

    Тон приходит из состояния: серверные ошибки не привязаны к полю, поэтому
    `aria-invalid` не выставляется.
    """
    component: rx.Component = rx.cond(
        WorkspaceState.notice != '',
        notice(WorkspaceState.notice, WorkspaceState.notice_kind, on_close=WorkspaceState.dismiss_notice),
    )
    return component


def _visible_poll_trigger(
    handler: Any,
    *,
    poll_id: str,
    interval_ms: int | Any,
    extra_attrs: dict[str, str] | None = None,
) -> rx.Component:
    """Скрытый триггер опроса: таймер ведёт `assets/visible-poll.js` на видимой вкладке.

    `interval_ms` — литерал для обычного polling или Var активного режима
    LISTEN/NOTIFY (тогда ветку меняет `rx.cond`, и скрипт заново читает DOM).
    """
    interval: Any = interval_ms if isinstance(interval_ms, rx.Var) else str(interval_ms)
    attrs: dict[str, Any] = {
        'data-visible-poll': poll_id,
        'data-poll-interval': interval,
        'tabindex': '-1',
        'aria-hidden': 'true',
    }
    if extra_attrs:
        attrs.update(extra_attrs)
    component: rx.Component = rx.el.button(
        type='button',
        on_click=handler,
        style={'display': 'none'},
        custom_attrs=attrs,
    )
    return component


#: Общие ширины строк скелетона для разделов и стартового кадра.
_SKELETON_WIDTHS: tuple[str, ...] = SKELETON_WIDTHS


def _skeleton(rows: int = 3) -> rx.Component:
    """Плейсхолдер первичной загрузки: строки вместо утверждения «данных нет».

    Разные ширины не дают блоку читаться как таблица. `aria-busy` сообщает
    скринридеру, что содержимое ещё грузится, а не отсутствует.
    """
    component: rx.Component = skeleton_rows(rows)
    return component


def _empty_or_skeleton(placeholder: Any) -> Any:
    """Пустой раздел во время первичной загрузки показывает скелетон, а не «пусто».

    Скелетон живёт только в ветке «строк ещё нет»: при обновлении уже
    заполненного раздела он не появляется и не мигает на каждом тике опроса
    (у чата свой поллинг, у разделов — ручное обновление).
    """
    return rx.cond(WorkspaceState.loading, _skeleton(), placeholder)


def _empty_state(title: Any, text: Any, *, icon: str = 'inbox', action: Any | None = None) -> rx.Component:
    """Сплошная карточка пустого состояния с одним следующим шагом.

    Подписи принимают `Var`: текст пустого состояния переводится каталогом и
    обновляется при смене языка без пересборки компонента. `action` — ровно одно
    действие: второе объяснение остаётся обычным текстом, иначе пустой экран
    конкурирует сам с собой.
    """
    body: list[Any] = [
        # Знак 32 px вместо плитки 44 px: пустой экран сообщает о себе текстом,
        # а не самым громким объектом раздела.
        rx.icon(icon, size=_EMPTY_ICON, color=TOKENS.text_muted, flex_shrink='0'),
        rx.vstack(
            rx.text(title, font_size=TYPE.lead, weight='medium', color=TOKENS.text_primary),
            rx.text(text, font_size=TYPE.body_sm, color=TOKENS.text_secondary),
            spacing='1',
            align_items='start',
            flex='1',
            min_width='0',
        ),
    ]
    if action is not None:
        body.append(action)
    card: rx.Component = rx.box(
        rx.hstack(*body, spacing='4', align='center', wrap='wrap', width='100%'),
        role='region',
        aria_label=t('common.empty_state'),
        custom_attrs={'data-empty-state': 'true'},
        **surface_style(SURFACE_PLAIN_PANEL),
    )
    component: rx.Component = narrow_container(card, width=_EMPTY_MAX_WIDTH)
    return component


def _empty_row(icon: str, title: Any, hint: Any) -> rx.Component:
    """Пустая группа одной строкой: пустой группы не нужна отдельная карточка.

    Используется внутри раздела, где другие группы уже заполнены: экран не
    показывает несколько равноправных пустых блоков.
    """
    component: rx.Component = rx.hstack(
        rx.icon(icon, size=ICONS.md, color=TOKENS.text_subtle, flex_shrink='0'),
        rx.text(title, font_size=TYPE.body_sm, weight='medium', color=TOKENS.text_primary),
        rx.text(hint, font_size=TYPE.body_sm, color=TOKENS.text_muted),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
        padding_y=SPACE.gap_sm,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
    )
    return component


def _form_field(
    label: Any,
    control: Any,
    *,
    hint: Any | None = None,
    for_id: str | None = None,
    width: str = '100%',
) -> rx.Component:
    """Поле формы: постоянная подпись над контролом, подсказка под ним.

    Подпись связана с контролом через `html_for`/`id`, поэтому поле остаётся
    доступным по имени после ввода значения. `hint` — пример или правило, а не
    замена подписи; при известном `for_id` подсказка получает `id`, а контрол —
    `aria-describedby`.

    `aria-invalid` здесь не выставляется: серверные ошибки живут в общем
    уведомлении раздела и не привязаны к конкретному полю, поэтому пометка
    «неверно» на поле была бы ложью.
    """
    hint_id = f'{for_id}-hint' if for_id else None
    if hint_id is not None and hint is not None:
        # Подсказка связана с контролом по id: без этого скринридер читает пример
        # значения как отдельный текст и не знает, к какому полю он относится.
        control = control.set(custom_attrs={**(control.custom_attrs or {}), 'aria-describedby': hint_id})
    parts: list[Any] = [
        rx.el.label(
            label,
            html_for=for_id,
            font_size=TYPE.meta,
            weight='medium',
            color=TOKENS.text_secondary,
            margin_bottom=SPACE.gap_xs,
        ),
        control,
    ]
    if hint is not None:
        parts.append(rx.text(hint, id=hint_id, font_size=TYPE.meta, color=TOKENS.text_muted, margin_top=SPACE.gap_xs))
    component: rx.Component = rx.vstack(
        *parts,
        spacing='0',
        align_items='start',
        width=width,
        max_width=FORM_MAX_WIDTH,
    )
    return component


def _form_panel(
    title: Any,
    body: Any,
    *,
    action: Any | None = None,
    max_width: str = FORM_MAX_WIDTH,
    centered: bool = True,
) -> rx.Component:
    """Карточка формы: заголовок, поля одной колонкой и строка действий.

    Ширина ограничена: форма читается сверху вниз, а не растягивается на всю
    рабочую область. Действие вынесено в конец, чтобы у формы был один primary.
    `centered=False` оставляет карточку на левой направляющей раздела: форма не
    смещается внутрь колонки и держит общую ось с заголовком и списками.
    """
    rows: list[Any] = [rx.text(title, font_size=TYPE.lead, weight='medium', color=TOKENS.text_primary), body]
    if action is not None:
        rows.append(action)
    card: rx.Component = rx.box(
        rx.vstack(*rows, spacing='3', align_items='start', width='100%'),
        **surface_style(SURFACE_PLAIN_PANEL),
    )
    if centered:
        return narrow_container(card, width=max_width)
    component: rx.Component = rx.box(
        card,
        width='100%',
        max_width=max_width,
        min_width='0',
        custom_attrs={'data-narrow-column': 'true'},
    )
    return component


def _primary(label: Any, **props: Any) -> rx.Component:
    """Главное действие формы на акцентных токенах.

    Radix `solid` берёт цвет из палитры темы; явная пара «фон + текст» держит
    кнопку акцентной в обеих темах, а не только в светлой.
    """
    defaults: dict[str, Any] = {
        'type': 'submit',
        'variant': 'solid',
        'background': TOKENS.accent_solid,
        'color': TOKENS.on_accent,
        '_hover': {'background': TOKENS.accent_solid_hover},
    }
    component: rx.Component = rx.button(label, **{**defaults, **props})
    return component


def _list_row(*children: Any, key: Any = None) -> rx.Component:
    """Плотная строка списка с разделителем снизу вместо отдельной карточки.

    `key` — стабильный идентификатор элемента `rx.foreach`: без него после
    удаления строки её хуки выполняются для последнего элемента списка.
    """
    component: rx.Component = rx.hstack(
        *children,
        spacing='3',
        align='center',
        width='100%',
        padding_y=SPACE.gap_sm,
        border_bottom=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        key=key,
    )
    return component


def _kv(label: Any, value: Any) -> rx.Component:
    """Строка «параметр — значение» для настроек; подпись может быть `Var`."""
    component: rx.Component = rx.hstack(
        rx.text(label, font_size=TYPE.body, color=TOKENS.text_muted, width='190px'),
        rx.text(value, font_size=TYPE.body, weight='medium'),
        spacing='3',
        width='100%',
    )
    return component
