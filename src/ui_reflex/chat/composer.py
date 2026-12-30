"""Общий композер: поле хода, параметры ответа и единственное действие отправки.

Композер используется в ленте чата, на стартовом экране «Сегодня» и в виджете
поддержки, поэтому живёт отдельно от `chat.components`: обратный импорт запрещён,
иначе модуль начнёт зависеть от ленты, истории и HITL ради одного поля ввода.
Состояние приходит параметром `state`; по умолчанию — основной чат. Отправка
всегда идёт через `send` привязанного состояния, поэтому диалог поддержки не
смешивается с другим разговором.

Модель и глубина остаются в поповере настроек ответа: в поле ввода нет второй
строки настроек, поэтому на узком экране композер не растёт. Триггер показывает
короткую подпись модели и локализованный уровень глубины на широком экране,
ниже `md` остаётся иконка. `data-model-select` и `data-reasoning-select` живут
на элементах выбора, как и раньше.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.chat.attachments_ui import attachment_trigger, attachments_preview_strip
from src.ui_reflex.chat.composer_actions import composer_action, mic_status
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.brand_icons import brand_icon
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYERS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = ['composer_card']

#: Высота меню контекста: длинный список прокручивается внутри.
_CONTEXT_PANEL_MAX_HEIGHT = '26rem'

#: Строка меню контекста: та же геометрия, что у пунктов меню списков.
_CONTEXT_OPTION_ROW: dict[str, Any] = {
    'display': 'flex',
    'align_items': 'center',
    'justify_content': 'start',
    'width': '100%',
    'box_sizing': 'border-box',
    'min_height': SIZES.touch_compact,
    'padding': f'{SPACE.gap_xs} {SPACE.gap_sm}',
    'border': 'none',
    'border_radius': RADII.control,
    'background': 'transparent',
    'color': TOKENS.text_primary,
    'cursor': 'pointer',
    'font_family': 'inherit',
    'font_size': TYPE.body_sm,
    'text_align': 'left',
}


def _mode_chip(
    options: Any,
    *,
    value: Any,
    on_change: Any,
    label: Any,
    data_attr: str,
    width: Any,
    state: Any = ChatState,
) -> rx.Component:
    """Компактный чип режима внутри композера.

    Видимой подписи нет: чип читается по значению, а доступное имя включает и
    назначение, и выбранный уровень; `title` дублирует подсказку.
    """
    component: rx.Component = rx.select(
        options,
        value=value,
        on_change=on_change,
        size='1',
        radius='full',
        variant='soft',
        color_scheme='gray',
        disabled=state.is_busy,
        width=width,
        flex_shrink='0',
        custom_attrs={data_attr: 'true', 'aria-label': label, 'title': label},
    )
    return component


def _model_option_row(item: Any) -> rx.Component:
    """Строка low-level селектора модели: бренд, подпись и hover-возможности.

    Радикс-селект принимает только `list[str]` в high-level API, поэтому строка
    собрана вручную. Видимая мета остаётся и на узком экране/таче, а полная
    подсказка живёт в тултипе и `title`; бренд-иконка декоративна, имя модели
    рядом всегда текстовое.
    """
    label_block = rx.vstack(
        rx.text(
            item['label'],
            font_size=TYPE.body_sm,
            color=TOKENS.text_primary,
            truncate=True,
            white_space='nowrap',
            width='100%',
        ),
        rx.cond(
            item['meta'] != '',
            rx.text(
                item['meta'],
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.fragment(),
        ),
        spacing='0',
        align_items='start',
        flex='1',
        min_width='0',
    )
    content = rx.hstack(
        brand_icon(item['brand'], size=ICONS.sm),
        label_block,
        spacing='2',
        align='center',
        width='100%',
        min_width='0',
    )
    # `model_capabilities_text` всегда возвращает непустую строку (даже при
    # неизвестных возможностях — «Возможности модели не указаны»).
    tooltip_content = item['capabilities']
    hoverable = rx.tooltip(content, content=tooltip_content, side='right', delay_duration=200)
    component: rx.Component = rx.select.item(
        hoverable,
        value=item['value'],
        custom_attrs={
            'data-model-option': item['id'],
            'data-model-brand': item['brand'],
            'data-model-capabilities': tooltip_content,
            'title': tooltip_content,
        },
    )
    return component


def _capabilities_id(state: Any) -> str:
    """Уникальный id скрытого описания возможностей для поверхности state."""
    surface = str(getattr(state, '__name__', 'composer') or 'composer').lower()
    return f'model-capabilities-{surface}'


def _model_select(*, state: Any = ChatState) -> rx.Component:
    """Low-level выбор модели: брендовая иконка в триггере и строках списка.

    High-level `rx.select` умеет только текстовые строки, поэтому бренд и
    метаданные возможностей требуют `rx.select.root/trigger/content/item`.
    `data-model-select` остаётся на триггере, `title` — полная подпись модели,
    доступное имя включает выбранную модель, описание связано через
    `aria-describedby` со скрытым текстом возможностей.
    """
    capabilities_id = _capabilities_id(state)
    trigger = rx.select.trigger(
        rx.hstack(
            brand_icon(state.selected_model_brand, size=ICONS.sm),
            rx.text(
                rx.cond(
                    state.selected_model_compact_label != '',
                    state.selected_model_compact_label,
                    t('chat.model'),
                ),
                font_size=TYPE.body_sm,
                color=TOKENS.text_primary,
                truncate=True,
                white_space='nowrap',
                min_width='0',
                flex='1',
                text_align='left',
            ),
            spacing='2',
            align='center',
            width='100%',
            min_width='0',
        ),
        placeholder=t('chat.model'),
        variant='soft',
        color_scheme='gray',
        radius='full',
        width='100%',
        flex_shrink='0',
        custom_attrs={
            'data-model-select': 'true',
            'data-selected-model': state.selected_model,
            'aria-label': state.model_select_aria_label,
            'title': state.selected_model_label,
            'aria-describedby': capabilities_id,
        },
    )
    content = rx.select.content(
        rx.select.group(
            rx.select.label(t('chat.model')),
            rx.foreach(state.model_option_views, _model_option_row),
        ),
        position='popper',
        side='bottom',
        align='start',
        side_offset=4,
        max_height='22rem',
        overflow_y='auto',
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        z_index=LAYERS.popover,
    )
    component: rx.Component = rx.select.root(
        trigger,
        content,
        value=state.selected_model_label,
        on_change=state.select_model_label,
        disabled=state.is_busy,
        size='1',
    )
    return component


def _mode_menu(*, show_label: bool = False, state: Any = ChatState) -> rx.Component:
    """Параметры ответа: модель и глубина — в поповере, а не в строке ввода.

    `show_label` включает короткую живую подпись выбора для композера-карточки;
    в шапке панели чата и в узком виджете поддержки остаётся иконка с
    `aria-label`, чтобы строка состояния не конкурировала с действиями.
    """
    trigger: list[Any] = [rx.icon('sliders-horizontal', size=ICONS.md)]
    if show_label:
        # Модель и глубина видны без поповера; ниже `md` и в виджете поддержки
        # остаётся иконка — там ширины хватает только на неё.
        trigger.append(
            rx.cond(
                state.selected_model_compact_label != '',
                rx.text(
                    state.selected_model_compact_label + ' · ' + state.selected_reasoning_label,
                    font_size='inherit',
                    color=TOKENS.text_muted,
                    truncate=True,
                    white_space='nowrap',
                    max_width='10rem',
                    min_width='0',
                    display=rx.breakpoints(initial='none', md='inline'),
                ),
                rx.fragment(),
            )
        )
    component: rx.Component = rx.popover.root(
        rx.popover.trigger(
            rx.button(
                *trigger,
                # Нейтральный серый, как у чипов: коралловый акцент значит
                # «основное действие», а не «настройки ответа».
                variant='soft',
                color_scheme='gray',
                size='1',
                min_height=SIZES.touch_compact,
                gap=SPACE.gap_xs,
                title=state.selected_model_label,
                aria_label=t('chat.composer.settings'),
                custom_attrs={'data-composer-settings': 'true'},
            ),
        ),
        rx.popover.content(
            rx.vstack(
                rx.text(t('chat.model'), font_size=TYPE.meta, color=TOKENS.text_muted),
                _model_select(state=state),
                rx.text(
                    state.selected_model_capabilities,
                    id=_capabilities_id(state),
                    display='none',
                ),
                rx.text(t('chat.reasoning'), font_size=TYPE.meta, color=TOKENS.text_muted),
                _mode_chip(
                    state.reasoning_labels,
                    value=state.selected_reasoning_label,
                    on_change=state.select_reasoning_label,
                    label=state.reasoning_select_aria_label,
                    data_attr='data-reasoning-select',
                    width='100%',
                    state=state,
                ),
                rx.text(
                    t('chat.hotkeys'),
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                    white_space='normal',
                    width='100%',
                ),
                spacing='2',
                width='100%',
            ),
            side='bottom',
            align='end',
            width=COMPONENTS.popover_width,
            max_width='calc(100vw - 32px)',
            z_index=LAYERS.popover,
            padding=SPACE.gap_md,
            background=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            custom_attrs={'data-composer-menu': 'true'},
        ),
    )
    return component


def _context_option(
    *,
    kind: str,
    item_id: Any,
    label: Any,
    icon: str,
    meta: Any,
    state: Any,
) -> rx.Component:
    """Строка меню контекста: клик прикрепляет объект и закрывает поповер."""
    component: rx.Component = rx.popover.close(
        rx.el.button(
            rx.hstack(
                rx.icon(icon, size=ICONS.md, flex_shrink='0'),
                rx.vstack(
                    rx.text(
                        label,
                        font_size=TYPE.body_sm,
                        color=TOKENS.text_primary,
                        truncate=True,
                        width='100%',
                    ),
                    rx.cond(
                        meta != '',
                        rx.text(
                            meta,
                            font_size=TYPE.micro,
                            color=TOKENS.text_muted,
                            truncate=True,
                            width='100%',
                        ),
                        rx.fragment(),
                    ),
                    spacing='0',
                    align_items='start',
                    flex='1',
                    min_width='0',
                ),
                spacing='2',
                align='center',
                width='100%',
            ),
            type='button',
            on_click=state.attach_context(kind, item_id, label),
            custom_attrs={'data-context-option': kind, 'data-context-id': item_id},
            _hover={'background': TOKENS.surface_muted_bg},
            _focus_visible=focus_outline(),
            **_CONTEXT_OPTION_ROW,
        )
    )
    return component


def _context_object_option(item: Any, *, state: Any) -> rx.Component:
    """Подтверждённый объект платформы с нейтральной ссылкой `context_ref`."""
    component: rx.Component = _context_option(
        kind='goal',
        item_id=item['context_ref'],
        label=item['title'],
        icon='target',
        meta=item['context_ref'],
        state=state,
    )
    return component


def _context_empty(key: str) -> rx.Component:
    """Честное пустое состояние меню контекста."""
    component: rx.Component = rx.text(
        t(key),
        font_size=TYPE.body_sm,
        color=TOKENS.text_muted,
        white_space='normal',
    )
    return component


def _context_panel(*, state: Any) -> rx.Component:
    """Меню контекста: подтверждённые объекты платформы через `context_ref`."""
    component: rx.Component = rx.popover.content(
        rx.vstack(
            rx.text(
                t('chat.composer.context_menu'),
                font_size=TYPE.meta,
                weight='medium',
                color=TOKENS.text_muted,
            ),
            rx.cond(
                state.has_context_options,
                rx.vstack(
                    rx.foreach(state.context_options, lambda item: _context_object_option(item, state=state)),
                    spacing='1',
                    width='100%',
                ),
                _context_empty('common.empty_state'),
            ),
            spacing='2',
            align_items='start',
            width='100%',
        ),
        side='top',
        align='start',
        width=COMPONENTS.popover_width,
        max_height=_CONTEXT_PANEL_MAX_HEIGHT,
        z_index=LAYERS.popover,
        overflow_y='auto',
        padding=SPACE.gap_sm,
        background=TOKENS.surface_card,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        custom_attrs={'data-context-menu': 'true', 'aria-label': t('chat.composer.context_menu')},
    )
    return component


def _context_trigger(*, compact: bool) -> rx.Component:
    """Триггер меню контекста: кнопка, а не ссылка — клик не уводит с чата."""
    children: list[Any] = [rx.icon('circle-user', size=ICONS.md, flex_shrink='0')]
    if not compact:
        children.append(
            rx.text(
                t('chat.composer.context'),
                font_size='inherit',
                display=rx.breakpoints(initial='none', md='inline'),
            )
        )
    component: rx.Component = rx.popover.trigger(
        rx.button(
            *children,
            type='button',
            variant='soft',
            color_scheme='gray',
            size='1',
            min_height=SIZES.touch_compact,
            padding_x=SPACE.gap_sm,
            gap=SPACE.gap_xs,
            flex_shrink='0',
            border_radius=RADII.control,
            aria_label=t('chat.composer.context'),
            custom_attrs={'data-composer-context': 'true'},
        )
    )
    return component


def _context_chip(*, compact: bool = False, state: Any = ChatState) -> rx.Component:
    """Чип «Контекст»: поповер подтверждённых объектов без ухода с чата.

    Список показывает только подтверждённые объекты платформы с нейтральной
    ссылкой `context_ref`. Пустое меню честно говорит об отсутствии объектов.
    `compact` — только иконка: в виджете поддержки ширины на подписи чипов не
    хватает, имя остаётся в `aria-label`.
    """
    component: rx.Component = rx.popover.root(
        _context_trigger(compact=compact),
        _context_panel(state=state),
        on_open_change=state.refresh_context_options,
    )
    return component


def _context_attachment_chip(*, state: Any = ChatState) -> rx.Component:
    """Чип прикреплённого объекта над полем: иконка, имя и снятие.

    Серверного поля прикрепления в команде хода нет, поэтому чип остаётся
    подсказкой черновика: текст хода не меняется. Кнопка снятия — `type='button'`,
    иначе внутри формы она отправила бы сообщение вместо снятия.
    """
    icon = rx.match(
        state.attached_context_kind,
        ('goal', rx.icon('target', size=ICONS.sm)),
        rx.icon('paperclip', size=ICONS.sm),
    )
    component: rx.Component = rx.hstack(
        icon,
        rx.text(
            state.attached_context_label,
            font_size=TYPE.meta,
            color=TOKENS.text_primary,
            truncate=True,
            max_width='100%',
            min_width='0',
        ),
        rx.button(
            rx.icon('x', size=ICONS.sm),
            type='button',
            on_click=state.clear_context,
            variant='ghost',
            color_scheme='gray',
            color=TOKENS.text_secondary,
            size='1',
            aria_label=t('chat.composer.context_remove'),
            title=t('chat.composer.context_remove'),
            custom_attrs={'data-context-remove': 'true'},
            margin='0',
            padding='0',
            min_width=SIZES.touch_compact,
            min_height=SIZES.touch_compact,
            flex_shrink='0',
            _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
        ),
        spacing='1',
        align='center',
        width='fit-content',
        max_width='100%',
        min_width='0',
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.pill,
        custom_attrs={'data-context-chip': 'true'},
    )
    return component


def _context_send_blocked_hint(*, state: Any = ChatState) -> rx.Component:
    """Честная подсказка, почему отправка с вложениями сейчас заблокирована."""
    component: rx.Component = rx.text(
        state.context_send_hint,
        font_size=TYPE.micro,
        color=TOKENS.warning_text,
        white_space='normal',
        width='100%',
        custom_attrs={'data-context-send-blocked': 'true', 'data-context-send-hint': 'true'},
    )
    return component


def _send_button(*, state: Any = ChatState) -> rx.Component:
    """Главная кнопка отправки: ход, очередь или недоступное действие без текста.

    Во время запуска та же кнопка ставит сообщение в durable-очередь и
    подсказывается ключом «В очередь». Без текста и в `accepted` она остаётся
    в DOM выключенной, чтобы форма и e2e видели один и тот же слот действия.
    """
    label = rx.cond(state.can_queue, t('chat.queue'), t('chat.send'))
    hint = rx.cond(
        state.context_send_blocked,
        state.context_send_hint,
        rx.cond(state.can_queue, t('chat.queue_hint'), label),
    )
    component: rx.Component = rx.tooltip(
        rx.button(
            rx.icon('arrow-up', size=ICONS.lg),
            type='submit',
            disabled=~state.can_submit_draft,
            aria_label=label,
            custom_attrs={'data-action': 'send'},
            background=rx.cond(state.can_submit_draft, TOKENS.accent_solid, TOKENS.surface_muted_bg),
            color=rx.cond(state.can_submit_draft, TOKENS.on_accent, TOKENS.text_muted),
            border_radius=RADII.control,
            min_width=SIZES.touch_min,
            min_height=SIZES.touch_min,
            padding='0',
            flex_shrink='0',
            _hover=rx.cond(
                state.can_submit_draft,
                {'background': TOKENS.accent_solid_hover},
                {'background': TOKENS.surface_muted_bg},
            ),
            _disabled={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_muted},
        ),
        content=hint,
        side='top',
    )
    return component


def _submit_slot(*, state: Any = ChatState) -> rx.Component:
    """Одна главная кнопка справа: отправка или остановка запуска.

    Роль кнопки решает состояние: при запуске с пустым черновиком и в
    `accepted` показывается графитовый «Стоп», с непустым черновиком в
    `running` — отправка в очередь. На паузе HITL «Стоп» скрыт: решение
    важнее отмены, а сервер очередь принимает. В покое и терминальных
    статусах кнопка отправляет новый ход.
    """
    stop: rx.Component = rx.tooltip(
        rx.button(
            rx.icon('square', size=ICONS.sm, fill='currentColor'),
            type='button',
            on_click=state.cancel_run,
            variant='soft',
            color_scheme='gray',
            background=TOKENS.text_primary,
            color=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_control}',
            _hover={'background': TOKENS.text_secondary},
            aria_label=t('chat.stop'),
            custom_attrs={'data-action': 'cancel-run'},
            border_radius=RADII.control,
            min_width=SIZES.touch_min,
            min_height=SIZES.touch_min,
            padding='0',
            flex_shrink='0',
        ),
        content=t('chat.stop_hint'),
        side='top',
    )
    component: rx.Component = rx.cond(
        state.shows_stop_control,
        stop,
        _send_button(state=state),
    )
    return component


def _composer_field(*, state: Any = ChatState) -> rx.Component:
    """Поле ввода: Enter отправляет, Shift+Enter добавляет строку.

    Рамку рисует контейнер: граница Radix складывалась с внешней и давала
    двойной контур ниже порога 3:1. Высота растёт вместе с текстом до
    `composer_field_max_rows` строк, дальше включается внутренняя прокрутка:
    ручной resize отключён, потому что он ломает эту договорённость и позволяет
    вытеснить ленту. Расчёт делает `assets/composer_autosize.js` — только он
    знает фактический line-height браузера.
    """
    component: rx.Component = rx.text_area(
        name='prompt',
        value=state.draft,
        on_change=state.set_draft,
        placeholder=t('chat.composer.placeholder'),
        enter_key_submit=True,
        rows='1',
        resize='none',
        width='100%',
        min_width='0',
        min_height='2.5rem',
        overflow_y='hidden',
        aria_label=t('chat.composer.aria'),
        custom_attrs={
            'data-chat-input': 'true',
            'data-composer-max-rows': str(COMPONENTS.composer_field_max_rows),
        },
        border='none',
        background='transparent',
        box_shadow='none',
        padding=f'{SPACE.gap_xs} {SPACE.gap_sm}',
        _focus={'box_shadow': 'none', 'outline': 'none'},
        style={'::placeholder': {'color': TOKENS.text_placeholder}},
    )
    return component


def _composer_footer(
    *,
    state: Any = ChatState,
    compact: bool = False,
    show_context: bool = True,
) -> rx.Component:
    """Нижний ряд: скрепка, контекст, параметры, микрофон и отправка.

    Все действия стоят под полем одной строкой: поле не делит ширину с
    кнопками и растёт на всю карточку. Микрофон — левее отправки: он рядом с
    основным действием, но не занимает его место. Ряд не переносится: на узком
    экране ширину освобождают подписи чипов. `compact` скрывает подписи всегда —
    в виджете поддержки (420 px) подписи с иконками уже не помещаются.
    `show_context=False` убирает меню «Контекст» и вложения на поверхностях,
    где они не поддерживаются.
    """
    attach_control = (
        attachment_trigger(state=state)
        if show_context and state.supports_file_attachments()
        else composer_action('attach')
    )
    actions: list[Any] = [attach_control]
    if show_context and state.supports_composer_context():
        actions.append(_context_chip(compact=compact, state=state))
    actions.extend(
        [
            _mode_menu(show_label=not compact, state=state),
            rx.spacer(),
            mic_status(),
            composer_action('mic'),
            _submit_slot(state=state),
        ]
    )
    component: rx.Component = rx.hstack(
        *actions,
        width='100%',
        spacing='2',
        align='center',
        # Без переноса: отправка обязана остаться крайней справа, а микрофон —
        # левее неё. На узком экране ширину освобождают подписи чипов, а не
        # вторая строка с главным действием.
        wrap='nowrap',
    )
    return component


def _outbox(*, state: Any = ChatState) -> rx.Component:
    """Сообщения, ждущие доставки: заголовок с доставкой и текст очереди.

    Действие одно на всю очередь: «Отправить сейчас» вливает все сообщения по
    порядку, поэтому кнопка стоит в заголовке, а не у каждой строки — иначе
    несколько одинаковых кнопок обещали бы адресную отправку. На паузе HITL
    сервер отклоняет немедленную доставку, поэтому кнопки нет: вместо неё
    подсказка, когда очередь уйдёт.
    """
    component: rx.Component = rx.vstack(
        rx.hstack(
            rx.text(t('chat.outbox.title'), font_size=TYPE.micro, color=TOKENS.text_muted),
            rx.spacer(),
            rx.cond(
                state.can_steer,
                rx.button(
                    t('chat.outbox.send_now'),
                    type='button',
                    size='1',
                    variant='soft',
                    color_scheme='gray',
                    on_click=state.deliver_queued_now,
                    title=t('chat.outbox.send_now_hint'),
                    custom_attrs={'data-action': 'send-now'},
                ),
                rx.text(
                    state.outbox_hint,
                    font_size=TYPE.micro,
                    color=TOKENS.text_muted,
                    text_align='right',
                ),
            ),
            spacing='2',
            align='center',
            width='100%',
        ),
        rx.foreach(
            state.outbox,
            lambda item: rx.text(
                item['text'],
                font_size=TYPE.body_sm,
                color=TOKENS.text_primary,
                width='100%',
                min_width='0',
                # Перенос, а не многоточие: в очереди видно весь текст,
                # который уйдёт агенту (на 390 px в том числе).
                white_space='normal',
                overflow_wrap='anywhere',
            ),
        ),
        spacing='1',
        align_items='start',
        width='100%',
        custom_attrs={'data-outbox': 'true'},
    )
    return component


def _queue_notice(*, state: Any = ChatState) -> rx.Component:
    """Подсказка о судьбе черновика: при запуске сообщение встанет в очередь.

    Черновики с вложениями в очередь не попадают. Для них показываем только
    причину блокировки отправки.
    """
    component: rx.Component = rx.cond(
        state.can_queue & state.has_draft & ~state.context_send_blocked,
        rx.text(
            t('chat.composer.queue_notice'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
            custom_attrs={'data-composer-queue-notice': 'true'},
        ),
        rx.fragment(),
    )
    return component


def composer_card(
    *,
    dock: bool,
    state: Any = ChatState,
    compact: bool = False,
    show_context: bool = True,
) -> rx.Component:
    """Композер-карточка: поле, чипы и единственная кнопка отправки или остановки.

    `dock=True` — нижний док ленты чата: он не участвует в скролле транскрипта
    и держит безопасные отступы выреза экрана. На «Сегодня» композер стоит в
    потоке стартового экрана, поэтому `dock=False` и `data-composer-dock` не
    ставится: e2e чата обязан находить ровно один док. `compact` прячет подписи
    чипов — вариант для узкого виджета поддержки. `show_context=False` убирает
    меню контекста и вложения на поверхностях без этих возможностей.
    """
    frame_style: dict[str, Any] = {
        'border': f'{BORDERS.hairline} solid {TOKENS.border_control}',
        'border_radius': RADII.panel,
        'background': TOKENS.surface_raised,
        'box_shadow': ELEVATION.raised,
        'padding': SPACE.gap_md,
        'width': '100%',
        # Видимый фокус карточки при фокусе внутри: поле ввода своего контура
        # не рисует, поэтому граница и кольцо принадлежат оболочке композера.
        '_focus_within': {
            'border_color': TOKENS.focus_ring,
            'box_shadow': f'0 0 0 {BORDERS.focus} {TOKENS.focus_ring}, {ELEVATION.raised}',
        },
    }
    if dock:
        frame_style.update(
            {
                'max_width': LAYOUT.composer_max_width,
                'margin': '0 auto',
                'min_height': SIZES.composer_height,
                # Вырез экрана добавляется к базовому отступу, а не заменяет его:
                # `env()` без `viewport-fit=cover` равен 0, и прежняя запись
                # обнуляла padding — карточка прилипала к рамке и краю экрана.
                'padding_bottom': f'max({SPACE.gap_md}, env(safe-area-inset-bottom))',
                'padding_left': f'max({SPACE.gap_md}, env(safe-area-inset-left))',
                'padding_right': f'max({SPACE.gap_md}, env(safe-area-inset-right))',
            }
        )
    attrs: dict[str, Any] = {'data-composer-card': 'true'}
    if dock:
        attrs['data-composer-dock'] = 'true'
    component: rx.Component = rx.box(
        rx.form(
            rx.vstack(
                rx.cond(state.has_outbox, _outbox(state=state)),
                rx.cond(state.has_context_attachment, _context_attachment_chip(state=state)),
                rx.cond(state.has_chat_attachments, attachments_preview_strip(state=state)),
                rx.cond(state.context_send_blocked, _context_send_blocked_hint(state=state)),
                _composer_field(state=state),
                _queue_notice(state=state),
                _composer_footer(state=state, compact=compact, show_context=show_context),
                spacing='2',
                width='100%',
            ),
            on_submit=state.send,
            reset_on_submit=False,
            width='100%',
        ),
        custom_attrs=attrs,
        **frame_style,
    )
    return component
