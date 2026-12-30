"""Реплика ленты чата: разметка сообщения без привязки к состоянию.

Лента нужна двум страницам: рабочему чату и read-only просмотру по ссылке.
Раньше разметка жила в `chat.components` и ссылалась на `ChatState.is_busy`
ради скрытия оценки, поэтому публичная страница тянула приватное состояние.
Здесь блок знает только данные строки, а действия передаёт вызывающий: чат —
оценки, ссылка — ничего.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.charts import plotly_chart
from src.ui_reflex.blocks.citations import citation_chips
from src.ui_reflex.charts.plotly_spec import extract_plotly_charts, strip_plotly_blocks_streaming
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, MARKDOWN_STYLE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = ['answer_action', 'copy_button', 'message_bubble']

#: Глиф действия под ответом: один размер у копии и обеих оценок.
_ANSWER_ICON = ICONS.sm

#: Пресс-таргет действия: палец на узком экране шире, чем мышь.
_ANSWER_TARGET = rx.breakpoints(initial=SIZES.touch_min, md=SIZES.touch_compact)


def answer_action(
    icon: str,
    *,
    label: Any,
    attrs: dict[str, Any],
    on_click: Any | None = None,
    background: Any = 'transparent',
    color: Any = TOKENS.text_muted,
) -> rx.Component:
    """Действие под ответом: одна иконка, тултип и доступное имя в ряду.

    Копирование и оценка — обратимые действия без подписи, поэтому имя даёт
    `aria-label`, а смысл — тултип под кнопкой. Размеры общие: 32 px на широком
    экране и 44 px до `md`, иначе на 390 px палец попадал бы в соседнюю кнопку.
    """
    button: rx.Component = rx.button(
        rx.icon(icon, size=_ANSWER_ICON, flex_shrink='0'),
        type='button',
        on_click=on_click,
        variant='ghost',
        size='1',
        background=background,
        color=color,
        aria_label=label,
        width=_ANSWER_TARGET,
        height=_ANSWER_TARGET,
        min_width=_ANSWER_TARGET,
        min_height=_ANSWER_TARGET,
        padding='0',
        # Ghost-вариант Radix компенсирует padding отрицательным margin: без
        # обнуления кнопка шире своей ячейки на 8 px и включает горизонтальную
        # прокрутку ленты на узком экране.
        margin='0',
        flex_shrink='0',
        _focus_visible=focus_outline(),
        custom_attrs=attrs,
    )
    component: rx.Component = rx.tooltip(button, content=label, side='bottom')
    return component


def copy_button() -> rx.Component:
    """Копировать ответ: текст берёт клиентский обработчик из DOM сообщения.

    `data-copied-label` несёт локализованное «Скопировано»: `transcript.js`
    ставит его в `title` на время отметки, не читая каталог i18n сам.
    """
    return answer_action(
        'copy',
        label=t('chat.copy'),
        attrs={'data-answer-action': 'copy', 'data-copied-label': t('chat.copied')},
    )


def _assistant_role_row() -> rx.Component:
    """Подпись ответа: иконка горы и роль; у вопроса своей подписи нет."""
    component: rx.Component = rx.hstack(
        rx.icon('mountain', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
        rx.text(
            t('chat.role.assistant'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
        ),
        spacing='2',
        align='center',
    )
    return component


def _continuation_marker() -> rx.Component:
    """Метка продолжения по результатам фоновых задач над ответом ассистента."""
    component: rx.Component = rx.hstack(
        rx.icon('bot', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
        rx.text(
            t('chat.continuation.label'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
        ),
        spacing='1',
        align='center',
        custom_attrs={'data-continuation-label': 'true'},
    )
    return component


def _charts_block(charts: Any) -> rx.Component:
    """Графики ответа после markdown: статический список или `Var` ленты."""
    if isinstance(charts, list):
        if not charts:
            return rx.fragment()
        return rx.box(
            rx.vstack(*(plotly_chart(chart) for chart in charts), spacing='3', width='100%'),
            width='100%',
            custom_attrs={'data-message-charts': 'true'},
        )
    chart_list = charts.to(list[dict[str, Any]])
    return rx.cond(
        chart_list.length() > 0,
        rx.box(
            rx.foreach(chart_list, plotly_chart),
            width='100%',
            custom_attrs={'data-message-charts': 'true'},
        ),
        rx.fragment(),
    )


def _resolve_content(item: Any, text_override: Any) -> tuple[Any, Any]:
    """Текст и графики реплики: статический ответ без `charts` парсится сразу."""
    if not isinstance(item, dict):
        return (item['text'] if text_override is None else text_override), item.get('charts', [])
    if item['role'] == 'user' or text_override is not None:
        return (item['text'] if text_override is None else text_override), []
    if item.get('streaming') == '1':
        return strip_plotly_blocks_streaming(str(item.get('text') or '')), []
    if 'charts' in item:
        return item['text'], item.get('charts') or []
    # Статический вызов без нормализованной ленты: вырезаем график
    # из markdown здесь, чтобы JSON не показался кодом.
    return extract_plotly_charts(str(item.get('text') or ''))


def _message_charts(item: Any, charts: Any, is_user: Any) -> Any:
    """Графики только у ответа ассистента и не во время потока."""
    if isinstance(item, dict):
        return rx.fragment() if is_user or not charts else _charts_block(charts)
    return rx.cond(
        is_user,
        rx.fragment(),
        rx.cond(
            item.get('streaming', '') == '1',
            rx.fragment(),
            _charts_block(charts),
        ),
    )


def _attached_file_chip(file_row: Any) -> rx.Component:
    """Компактный чип прикреплённого текстового файла у реплики пользователя."""
    component: rx.Component = rx.hstack(
        rx.icon('paperclip', size=ICONS.sm, flex_shrink='0'),
        rx.text(
            file_row['filename'],
            font_size=TYPE.micro,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            min_width='0',
        ),
        spacing='1',
        align='center',
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.pill,
        max_width='100%',
        min_width='0',
        custom_attrs={'data-attached-file-chip': file_row['filename']},
    )
    return component


def _attached_files_row(item: Any, *, is_user: Any) -> Any:
    """Ряд чипов прикреплённых файлов у пользовательской реплики; без файлов — пусто."""
    if isinstance(item, dict):
        files = item.get('attached_files') or []
        if not files or item.get('role') != 'user':
            return rx.fragment()
        return rx.hstack(
            *(_attached_file_chip(dict(row)) for row in files),
            spacing='1',
            wrap='wrap',
            width='100%',
            custom_attrs={'data-attached-files': 'true'},
        )
    files = item.get('attached_files', []).to(list[dict[str, str]])
    return rx.cond(
        is_user,
        rx.cond(
            files.length() > 0,
            rx.hstack(
                rx.foreach(files, _attached_file_chip),
                spacing='1',
                wrap='wrap',
                width='100%',
                custom_attrs={'data-attached-files': 'true'},
            ),
            rx.fragment(),
        ),
        rx.fragment(),
    )


def message_bubble(item: Any, **options: Any) -> rx.Component:
    """Отрисовать сообщение пользователя/ассистента.

    Вопрос пользователя — короткая реплика справа в мягкой заливке с волоском:
    единственный «тёплый» объект переписки отделяет реплику от ответа. Ответ —
    не пузырь, а читательская колонка без фона: это текст, а не сообщение чата.

    Дополнительные данные идут keyword-only через `options`, потому что
    `rx.foreach` допускает у функции рендера не больше двух параметров: второй
    позиционный он занял бы индексом элемента.

    Args:
        item: Строка сообщения (`role`, `text`, `caveat`).
        **options: `feedback` — ряд оценок под ответом (`None` — страница только
            для чтения); `user_actions` — действие под репликой пользователя
            (`None` — read-only/без действий); `attrs` — дополнительные `data-*`
            пузыря; `text` — переопределение текста, когда потоковый ответ живёт
            отдельной переменной состояния; `citation_open` — обработчик открытия
            Evidence Drawer (`None` — чипы источников не строятся); `citation_expanded` —
            реактивный признак открытой шторки именно этого источника.

    Returns:
        Разметка реплики с копией ответа и переданными действиями.
    """
    feedback = options.get('feedback')
    user_actions = options.get('user_actions')
    attrs = options.get('attrs')
    text_override = options.get('text')
    citation_open = options.get('citation_open')
    citation_expanded = options.get('citation_expanded')
    is_user = item['role'] == 'user'
    text, charts = _resolve_content(item, text_override)
    charts_row = _message_charts(item, charts, is_user)
    citations_row: rx.Component = (
        citation_chips(item, on_open=citation_open, expanded=citation_expanded)
        if citation_open is not None
        else rx.fragment()
    )
    actions: list[Any] = [copy_button()]
    if feedback is not None:
        actions.append(feedback)
    # Для статической строки ветку выбираем сразу: у вопроса в дереве не
    # должно оставаться даже скрытой подписи ассистента.
    role_row: Any
    if isinstance(item, dict):
        role_row = rx.fragment() if is_user else _assistant_role_row()
    else:
        role_row = rx.cond(is_user, rx.fragment(), _assistant_role_row())

    def _user_action_row() -> rx.Component:
        return rx.hstack(
            user_actions,
            spacing='1',
            justify='end',
            align='center',
            wrap='nowrap',
            width='100%',
        )

    user_row: list[Any] = []
    if user_actions is not None:
        if isinstance(item, dict):
            if is_user:
                user_row.append(_user_action_row())
        else:
            user_row.append(rx.cond(is_user, _user_action_row()))
    component: rx.Component = rx.box(
        rx.vstack(
            rx.cond(item.get('continuation', '') == '1', _continuation_marker()),
            role_row,
            _attached_files_row(item, is_user=is_user),
            rx.cond(
                item.get('caveat', '') != '',
                rx.text(
                    item.get('caveat', ''),
                    font_size=TYPE.meta,
                    color=TOKENS.text_muted,
                    role='note',
                    padding='0.4em 0.6em',
                    border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                    border_radius=RADII.surface,
                    width='100%',
                ),
            ),
            rx.markdown(
                text,
                width='100%',
                # Ответ модели — недоверенный контент: сырой HTML не рендерим.
                use_raw=False,
                # Ответ читается отдельной шкалой: 15 px при интерлиньяже 1.75.
                font_size=TYPE.markdown_font_size,
                line_height=TYPE.markdown_line_height,
                style=MARKDOWN_STYLE,
                component_map=MARKDOWN_COMPONENT_MAP,
                custom_attrs={'data-message-text': 'true'},
            ),
            charts_row,
            citations_row,
            *user_row,
            rx.cond(
                item['role'] == 'assistant',
                rx.hstack(
                    *actions,
                    spacing='1',
                    justify='end',
                    align='center',
                    # Действия остаются одной строкой: перенос превращал бы ряд
                    # из трёх иконок в две строки управления на узком экране.
                    wrap='nowrap',
                    width='100%',
                ),
            ),
            align_items='start',
            spacing='2',
            width='100%',
        ),
        padding=rx.cond(is_user, '0.875rem 1.125rem', '0'),
        border=rx.cond(is_user, f'{BORDERS.hairline} solid {TOKENS.border_default}', 'none'),
        # Скругление пузыря: три угла карточки и «хвост» из compact — форма
        # читается как реплика, оставаясь внутри шкалы радиусов.
        border_radius=rx.cond(
            is_user,
            f'{RADII.card} {RADII.card} {RADII.compact} {RADII.card}',
            RADII.card,
        ),
        background=rx.cond(is_user, TOKENS.message_user_bg, 'transparent'),
        width=rx.cond(is_user, 'fit-content', '100%'),
        # Вопрос прижат вправо и не занимает всю ленту; ответ — колонка 720.
        max_width=rx.cond(is_user, COMPONENTS.bubble_max_width, LAYOUT.content_width),
        margin_left=rx.cond(is_user, 'auto', '0'),
        custom_attrs={'data-message': item['role'], **(attrs or {})},
    )
    return component
