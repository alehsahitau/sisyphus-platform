"""Общий композер: поле хода, параметры ответа и единственное действие отправки.

Композер используется в ленте чата, на стартовом экране «Сегодня» и в виджете
поддержки, поэтому живёт отдельно от `chat.components`: обратный импорт запрещён,
иначе модуль начнёт зависеть от ленты, истории и HITL ради одного поля ввода.
Состояние приходит параметром `state`; по умолчанию — основной чат. Отправка
всегда идёт через `send` привязанного состояния, поэтому диалог поддержки не
смешивается с основным разговором.

Модель и глубина остаются в поповере `Параметры`: в поле ввода нет второй
строки настроек, поэтому на узком экране композер не растёт. Выбранные значения
показывает триггер — на широком экране текстом, ниже `md` остаётся иконка.
`data-model-select` и `data-reasoning-select` живут на элементах выбора, как и
раньше.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.chat.composer_actions import composer_action, mic_status
from src.ui_reflex.chat.models import REASONING_ORDER
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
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

    Видимой подписи нет: чип читается по значению, а доступное имя и подсказку
    дают `aria-label` и `title`, поэтому выбор модели не превращается в
    отдельную панель над полем.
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


def _mode_menu(*, show_label: bool = False, state: Any = ChatState) -> rx.Component:
    """Параметры ответа: модель и глубина — в поповере, а не в строке ввода.

    `show_label` включает видимую подпись «Параметры» и живые значения выбора
    для композера-карточки; в шапке панели чата остаётся иконка с `aria-label`,
    чтобы строка состояния не конкурировала с действиями раздела.
    """
    trigger: list[Any] = [rx.icon('sliders-horizontal', size=ICONS.md)]
    if show_label:
        trigger.append(
            rx.text(
                t('chat.composer.settings'),
                font_size='inherit',
                display=rx.breakpoints(initial='none', md='inline'),
            )
        )
        # Живая подпись выбора видна без поповера; ниже `md` и в виджете
        # поддержки остаётся иконка — там ширины хватает только на неё.
        trigger.append(
            rx.cond(
                state.selected_model_label != '',
                rx.text(
                    state.selected_model_label + ' · ' + state.selected_reasoning,
                    font_size='inherit',
                    color=TOKENS.text_muted,
                    max_width='10rem',
                    min_width='0',
                    overflow='hidden',
                    text_overflow='ellipsis',
                    white_space='nowrap',
                    display=rx.breakpoints(initial='none', md='inline-block'),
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
                aria_label=f'{t("chat.model")} · {t("chat.reasoning")}',
                custom_attrs={'data-composer-settings': 'true'},
            ),
        ),
        rx.popover.content(
            rx.vstack(
                rx.text(t('chat.model'), font_size=TYPE.meta, color=TOKENS.text_muted),
                _mode_chip(
                    state.model_labels,
                    value=state.selected_model_label,
                    on_change=state.select_model_label,
                    label=t('chat.model'),
                    data_attr='data-model-select',
                    width='100%',
                    state=state,
                ),
                rx.text(t('chat.reasoning'), font_size=TYPE.meta, color=TOKENS.text_muted),
                _mode_chip(
                    list(REASONING_ORDER),
                    value=state.selected_reasoning,
                    on_change=state.set_selected_reasoning,
                    label=t('chat.reasoning'),
                    data_attr='data-reasoning-select',
                    width='100%',
                    state=state,
                ),
                spacing='2',
                width='100%',
            ),
            side='bottom',
            align='end',
            width=LAYOUT.nav_width,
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


def _send_button(*, label_key: str, action: str) -> rx.Component:
    """Кнопка отправки: форма отправляет ход или ставит сообщение в очередь."""
    component: rx.Component = rx.tooltip(
        rx.button(
            rx.icon('arrow-up', size=ICONS.lg),
            type='submit',
            aria_label=t(label_key),
            custom_attrs={'data-action': action},
            background=TOKENS.accent_solid,
            color=TOKENS.on_accent,
            border_radius=RADII.control,
            min_width=SIZES.touch_min,
            min_height=SIZES.touch_min,
            padding='0',
            flex_shrink='0',
            _hover={'background': TOKENS.accent_solid_hover},
        ),
        content=t(label_key),
        side='top',
    )
    return component


def _submit_slot(*, state: Any = ChatState) -> rx.Component:
    """Отправка в покое; во время запуска — стоп и «в очередь».

    Пока агент работает, форма остаётся доступной: Enter или стрелка ставят
    сообщение в durable-очередь, а квадрат останавливает запуск. В «подготовке»
    сервер очередь ещё не принимает, поэтому рядом со «Стоп» действия нет.
    Квадрат 44×44 — норма доступности.
    """
    component: rx.Component = rx.cond(
        state.can_cancel,
        rx.hstack(
            rx.tooltip(
                rx.button(
                    rx.icon('square', size=ICONS.sm, fill='currentColor'),
                    type='button',
                    on_click=state.cancel_run,
                    variant='soft',
                    color_scheme='gray',
                    background=TOKENS.surface_muted_bg,
                    color=TOKENS.text_primary,
                    border=f'{BORDERS.hairline} solid {TOKENS.border_control}',
                    _hover={'background': TOKENS.surface_sunken},
                    aria_label=t('chat.stop'),
                    custom_attrs={'data-action': 'cancel-run'},
                    border_radius=RADII.control,
                    min_width=SIZES.touch_min,
                    min_height=SIZES.touch_min,
                    padding='0',
                    flex_shrink='0',
                ),
                content=t('chat.stop'),
                side='top',
            ),
            rx.cond(
                state.can_queue,
                _send_button(label_key='chat.queue', action='queue'),
                rx.fragment(),
            ),
            spacing='1',
            align='center',
            flex_shrink='0',
        ),
        _send_button(label_key='chat.send', action='send'),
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


def _composer_footer(*, state: Any = ChatState, compact: bool = False) -> rx.Component:
    """Нижний ряд: скрепка, контекст, параметры, микрофон и отправка.

    Все действия стоят под полем одной строкой: поле не делит ширину с
    кнопками и растёт на всю карточку. Микрофон — левее отправки: он рядом с
    основным действием, но не занимает его место. Ряд не переносится: на узком
    экране ширину освобождают подписи чипов. `compact` скрывает подписи всегда —
    в виджете поддержки (420 px) подписи с иконками уже не помещаются.
    """
    component: rx.Component = rx.hstack(
        composer_action('attach'),
        _context_chip(compact=compact, state=state),
        _mode_menu(show_label=not compact, state=state),
        rx.spacer(),
        mic_status(),
        composer_action('mic'),
        _submit_slot(state=state),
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


def composer_card(*, dock: bool, state: Any = ChatState, compact: bool = False) -> rx.Component:
    """Композер-карточка: поле, чипы и действия отправки/очереди.

    `dock=True` — нижний док ленты чата: он не участвует в скролле транскрипта
    и держит безопасные отступы выреза экрана. На «Сегодня» композер стоит в
    потоке стартового экрана, поэтому `dock=False` и `data-composer-dock` не
    ставится: e2e чата обязан находить ровно один док. `compact` прячет подписи
    чипов — вариант для узкого виджета поддержки.
    """
    frame_style: dict[str, Any] = {
        'border': f'{BORDERS.hairline} solid {TOKENS.border_control}',
        'border_radius': RADII.panel,
        'background': TOKENS.surface_raised,
        'box_shadow': ELEVATION.raised,
        'padding': SPACE.gap_md,
        'width': '100%',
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
                _composer_field(state=state),
                _composer_footer(state=state, compact=compact),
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
