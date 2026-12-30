"""Панель чата: статус/связь, шапка, лента, уведомления и инспектор."""

from __future__ import annotations

from typing import Any

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.application.events import RunStatus
from src.ui_reflex.chat.branch import branch_card
from src.ui_reflex.chat.components_activity import (
    _activity_announcer,
    _live_run_row,
    _report_problem_button,
    _steps_group,
    _steps_group_style,
    _terminal_status_row,
)
from src.ui_reflex.chat.components_approvals import _approval_receipt, _approvals_dock
from src.ui_reflex.chat.components_background_tasks import background_tasks_dock
from src.ui_reflex.chat.components_citations import citation_drawer
from src.ui_reflex.chat.components_fork_groups import _fork_groups_dock
from src.ui_reflex.chat.components_history import _history_drawer, _history_sidebar
from src.ui_reflex.chat.components_messages import _message_bubble
from src.ui_reflex.chat.components_rewrite import rewrite_dialog
from src.ui_reflex.chat.components_steer_triage import _steer_proposals_dock
from src.ui_reflex.chat.composer import composer_card
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.welcome import welcome_block
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.fonts import FONT_MONO
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.notices import notice
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.projection import RUN_STATUS_KEYS, RUN_STATUS_TONES

#: Ключи каталога для статусов запуска: единственный источник — проекция.
_STATUS_KEYS: dict[str, str] = RUN_STATUS_KEYS


#: Цвет точки по роли состояния; роли приходят из единой карты `RUN_STATUS_TONES`.
_TONE_DOT_COLORS: dict[str, str] = {
    'neutral': TOKENS.text_subtle,
    'accent': TOKENS.accent_text,
    'warning': TOKENS.warning_text,
    'success': TOKENS.success_text,
    'danger': TOKENS.danger_text,
}

#: Статус → цвет точки выводится из общей карты, поэтому `cancelled` и
#: `running` больше не расходятся между чатом и workspace.
_STATUS_DOT_COLORS: dict[str, str] = {status: _TONE_DOT_COLORS[tone] for status, tone in RUN_STATUS_TONES.items()}


def _timeline_item(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Элемент плоской ленты: сообщение, группа шагов, квитанция HITL или статус.

    Ключ стабилен внутри элемента (индекс сообщения, id запуска у группы,
    id квитанции): дельта ответа не должна пересоздавать соседнюю группу шагов
    и сбрасывать её раскрытие.
    """
    # Для обычного словаря ветку выбираем до сборки: `rx.cond` построил бы обе
    # и упал на полях отсутствующего вида.
    if isinstance(item, dict):
        kind = item.get('kind')
        if kind == 'steps':
            body: rx.Component = _steps_group(item, state=state)
            key: Any = item.get('run_id')
        elif kind == 'live':
            body = _live_run_row(item)
            key = f'live:{item.get("run_id", "")}'
        elif kind == 'receipt':
            body = _approval_receipt(item)
            key = item.get('receipt_id', '')
        elif kind == 'status':
            body = _terminal_status_row(item, state=state)
            key = f'{item.get("index", "")}:status'
        else:
            body = _message_bubble(item, state=state)
            key = item.get('index', '')
    else:
        body = rx.match(
            item['kind'],
            ('steps', _steps_group(item, state=state)),
            ('live', _live_run_row(item)),
            ('receipt', _approval_receipt(item)),
            ('status', _terminal_status_row(item, state=state)),
            _message_bubble(item, state=state),
        )
        key = rx.match(
            item['kind'],
            ('steps', item['run_id']),
            ('live', 'live:' + item['run_id']),
            ('receipt', item['receipt_id']),
            ('status', item['index'] + ':status'),
            item['index'],
        )
    component: rx.Component = rx.box(body, key=key, width='100%')
    return component


def _share_link_row(item: Any) -> rx.Component:
    """Строка ссылки: статус, срок и продление ещё на 24 часа."""
    component: rx.Component = rx.hstack(
        rx.vstack(
            rx.hstack(
                status_badge(item['status_label'], 'neutral', size='1'),
                rx.text(t('chat.share.until'), font_size=TYPE.meta, color=TOKENS.text_subtle),
                timestamp(
                    item['expires_at_iso'],
                    locale_var=ChatState.locale,
                    emphasis='subtle',
                    chip=True,
                ),
                spacing='2',
                align='center',
            ),
            spacing='0',
            align_items='start',
        ),
        rx.spacer(),
        rx.button(
            t('chat.share.extend'),
            on_click=ChatState.extend_share_link(item['share_id']),
            size='1',
            variant='soft',
            color_scheme='gray',
            custom_attrs={'data-share-action': 'extend'},
        ),
        width='100%',
        spacing='2',
        align='center',
    )
    return component


def _status_badge() -> rx.Component:
    """Статус запуска: точка и подпись без плотной заливки.

    Заливка в шапке спорила с единственным акцентом экрана — кнопкой отправки,
    поэтому состояние передаётся формой точки и текстом, а не плашкой.
    """
    component: rx.Component = rx.hstack(
        rx.box(
            width='0.5rem',
            height='0.5rem',
            flex_shrink='0',
            border_radius=RADII.pill,
            background=rx.match(ChatState.status, *_STATUS_DOT_COLORS.items(), TOKENS.text_subtle),
        ),
        rx.text(
            rx.match(
                ChatState.status,
                *[(status, t(key)) for status, key in _STATUS_KEYS.items()],
                t('chat.status_idle'),
            ),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='nowrap',
        ),
        spacing='1',
        align='center',
        flex_shrink='0',
        custom_attrs={'data-status-badge': 'true'},
    )
    return component


def _connection_badge() -> rx.Component:
    """Транспортное состояние наблюдения: текст и точка, без одной лишь заливки.

    Бейдж не заменяет серверный статус запуска: `reconnecting` — временная
    потеря канала, `detached` — наблюдение остановлено и финал неизвестен.
    """
    component: rx.Component = rx.cond(
        ChatState.connection_status != 'connected',
        rx.hstack(
            rx.box(
                width='0.5rem',
                height='0.5rem',
                flex_shrink='0',
                border_radius=RADII.pill,
                background=rx.match(
                    ChatState.connection_status,
                    ('detached', TOKENS.danger_text),
                    TOKENS.warning_text,
                ),
            ),
            rx.text(
                rx.match(
                    ChatState.connection_status,
                    ('reconnecting', t('chat.connection.reconnecting')),
                    ('detached', t('chat.connection.detached')),
                    t('chat.connection.detached'),
                ),
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
                white_space='nowrap',
            ),
            spacing='1',
            align='center',
            flex_shrink='0',
            role='status',
            aria_live='polite',
            custom_attrs={'data-connection-badge': ChatState.connection_status},
        ),
    )
    return component


def _panel_header() -> rx.Component:
    """Шапка панели: тема разговора, статус запуска и действия раздела иконками.

    Тема — единственный `h1` рабочего экрана. В приветствии первый уровень держит
    стартовый блок, поэтому в шапке заголовок не рендерится: два `h1` на экране
    ломают структуру документа для скринридера. Без темы (новый чат) остаётся
    название раздела из каталога.

    Модель и глубина живут в чипе «Параметры» композера, поэтому в шапке нет
    второго места для тех же настроек. Отмена запуска — в композере рядом с
    полем: одно действие — один владелец.
    """
    topic_text = rx.cond(ChatState.conversation_title != '', ChatState.conversation_title, t('chat.role.assistant'))
    topic: rx.Component = rx.heading(
        topic_text,
        as_='h1',
        font_size=TYPE.lead,
        weight='medium',
        line_height=TYPE.heading_line_height,
        # `truncate` нет в props Radix Heading этой версии: многоточие задаётся явно.
        min_width='0',
        overflow='hidden',
        text_overflow='ellipsis',
        white_space='nowrap',
        # Обрезанная тема раскрывается в тултипе, а не теряется в многоточии.
        title=topic_text,
    )
    component: rx.Component = rx.hstack(
        rx.cond(ChatState.status != 'idle', _status_badge(), rx.fragment()),
        _connection_badge(),
        rx.cond(~ChatState.is_welcome, topic, rx.fragment()),
        # Предупреждение о выборе модели остаётся видимым: прятать его в
        # поповер нельзя, иначе ошибка конфигурации не видна до клика.
        rx.cond(
            ChatState.model_notice != '',
            rx.text(
                ChatState.model_notice,
                font_size=TYPE.meta,
                color=TOKENS.warning_text,
                truncate=True,
                min_width='0',
                # Полный текст доступен в тултипе: на 390 предупреждение обрезано.
                title=ChatState.model_notice,
            ),
            rx.fragment(),
        ),
        rx.spacer(),
        _history_drawer(),
        rx.cond(
            ChatState.share_enabled,
            rx.tooltip(
                rx.button(
                    rx.icon('share-2', size=ICONS.md),
                    on_click=ChatState.create_share_link,
                    disabled=~ChatState.can_share,
                    variant='ghost',
                    color_scheme='gray',
                    color=TOKENS.text_secondary,
                    size='2',
                    min_width=SIZES.touch_min,
                    min_height=SIZES.touch_min,
                    padding='0',
                    margin='0',
                    aria_label=t('chat.share.action'),
                    custom_attrs={'data-share-action': 'create'},
                    _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
                ),
                content=t('chat.share.action'),
                side='bottom',
            ),
        ),
        rx.tooltip(
            rx.button(
                rx.icon('plus', size=ICONS.md),
                on_click=ChatState.new_chat,
                disabled=ChatState.is_busy,
                variant='ghost',
                color_scheme='gray',
                color=TOKENS.text_secondary,
                size='2',
                min_width=SIZES.touch_min,
                min_height=SIZES.touch_min,
                padding='0',
                margin='0',
                aria_label=t('chat.new'),
                custom_attrs={'data-action': 'new-chat'},
                _hover={'background': TOKENS.surface_muted_bg, 'color': TOKENS.text_primary},
            ),
            content=t('chat.new'),
            side='bottom',
        ),
        width='100%',
        align='center',
        spacing='2',
    )
    return component


def _welcome_area(*, support: bool = False) -> rx.Component:
    """Стартовый экран виджета поддержки (без ленты и её скролла).

    Виджет живёт в отдельной плавающей панели фиксированной высоты, поэтому
    приветствие прижато к композеру снизу и не спорит с ним за центр.
    """
    component: rx.Component = rx.center(
        welcome_block(support=support),
        flex='1',
        min_height='0',
        overflow_y='auto',
        width='100%',
        align='end',
        # Композер стал ниже, поэтому разрыв задаёт отступ, а не остаток высоты.
        padding_bottom=SPACE.gap_md,
        custom_attrs={'data-mode': 'welcome'},
    )
    return component


def _welcome_stage() -> rx.Component:
    """Пустой основной чат: приветствие, агент, подсказки и композер одним блоком.

    В отличие от виджета поддержки, основной пустой чат держит композер в том
    же оптически центрированном столбце, что и заголовок со стартовыми
    карточками. После первого хода композер переезжает в нижний док, а лента
    занимает всю высоту панели. Внешний скролл нужен только на низких окнах и
    телефонах: при нехватке высоты `margin: auto` схлопывается, и верх блока
    остаётся достижимым.
    """
    component: rx.Component = rx.box(
        rx.vstack(
            rx.cond(ChatState.has_branch_card, branch_card(state=ChatState)),
            rx.cond(
                ChatState.has_background_tasks | ChatState.background_tasks_error,
                background_tasks_dock(embedded=True),
                rx.fragment(),
            ),
            welcome_block(),
            composer_card(dock=True),
            spacing='5',
            align_items='center',
            width='100%',
            max_width=LAYOUT.welcome_max_width,
            style={'marginTop': 'auto', 'marginBottom': 'auto'},
            padding_y=SPACE.gap_lg,
        ),
        flex='1',
        min_height='0',
        width='100%',
        overflow_y='auto',
        display='flex',
        flex_direction='column',
        custom_attrs={'data-mode': 'welcome', 'data-welcome-stage': 'true'},
    )
    return component


def _composer_docks() -> rx.Component:
    """Общий контейнер доков над композером: один предел высоты и один скролл."""
    visible = (
        ChatState.has_approvals
        | ChatState.has_steer_proposals
        | ChatState.has_fork_groups
        | ChatState.fork_groups_watching
        | ChatState.has_background_tasks
        | ChatState.background_tasks_error
    )
    component: rx.Component = rx.cond(
        visible,
        rx.vstack(
            rx.cond(
                ChatState.has_background_tasks | ChatState.background_tasks_error,
                background_tasks_dock(embedded=True),
                rx.fragment(),
            ),
            rx.cond(ChatState.has_approvals, _approvals_dock(embedded=True)),
            rx.cond(ChatState.has_steer_proposals, _steer_proposals_dock(embedded=True)),
            rx.cond(
                ChatState.has_fork_groups | ChatState.fork_groups_watching,
                _fork_groups_dock(embedded=True),
            ),
            spacing='3',
            width='100%',
            min_width='0',
            max_width='100%',
            max_height=COMPONENTS.approvals_max_height,
            overflow_y='auto',
            overflow_x='hidden',
            padding_y=SPACE.gap_sm,
            custom_attrs={'data-composer-docks': 'true'},
        ),
        rx.fragment(),
    )
    return component


def _working_stage() -> rx.Component:
    """Рабочий чат: область ленты с кнопкой «Вниз», доки и композер."""
    component: rx.Component = rx.fragment(
        rx.box(
            _transcript(),
            # Кнопка должна стоять после ленты в DOM: CSS-сосед выбирает её по
            # `data-unpinned` на узле транскрипта.
            _scroll_to_bottom_button(),
            # Лента и полоса кнопки — flex-колонка: кнопка вне скролла и не
            # перекрывает видимый текст ответа.
            display='flex',
            flex_direction='column',
            flex='1',
            min_height='0',
            width='100%',
        ),
        _composer_docks(),
        composer_card(dock=True),
    )
    return component


def _transcript(
    state: Any = ChatState,
    *,
    empty_key: str = 'chat.activity.empty',
) -> rx.Component:
    """Единственный скролл-владелец чата: плоская лента сообщений и шагов.

    Лента — один `rx.foreach` по `ChatState.timeline`: сообщения и группы шагов
    идут в порядке чтения, поэтому шаги стоят перед ответом своего запуска, а не
    отдельной панелью. План задачи (`todos`) живёт во вкладке инспектора, а не
    на потолке скролла. Высота не задаётся: `flex=1` забирает остаток панели, а
    композер остаётся в доке и не участвует в прокрутке.

    Контейнер даёт `rx.auto_scroll` (`div` с `overflow='auto'` и нативным
    прижатием к низу, пока пользователь у границы). Своё «прижатие» на новый
    ввод и паузу при чтении истории держит `assets/transcript.js`: у компонента
    нет внешнего переключателя, а `ResizeObserver` пересоздаётся на каждый
    рендер, поэтому листенер вешается на узел `data-transcript` один раз.
    """
    component: rx.Component = rx.auto_scroll(
        rx.vstack(
            _steps_group_style(),
            rx.cond(state.has_branch_card, branch_card(state=state)),
            rx.foreach(state.timeline, lambda item: _timeline_item(item, state=state)),
            rx.cond(
                (~state.has_messages) & (~state.has_activity),
                rx.text(t(empty_key), font_size=TYPE.body, color=TOKENS.text_subtle),
            ),
            spacing='4',
            width='100%',
        ),
        # Live-region вне группы шагов: сама группа `aria-live="off"`, иначе
        # каждый шаг дублировал бы озвучку сообщений.
        _activity_announcer(state=state),
        role='log',
        # Пока ответ пишется, лента молчит: иначе скринридер читал бы каждую
        # дельту; значимые шаги по-прежнему озвучивает `_activity_announcer`.
        aria_live=rx.cond(state.is_busy, 'off', 'polite'),
        aria_busy=state.is_busy,
        aria_label=t('chat.activity.messages_aria'),
        flex='1',
        min_height='0',
        width='100%',
        padding_top=SPACE.gap_md,
        # Кнопка «Вниз» живёт в отдельной полосе под лентой, поэтому нижний
        # резерв внутри скролла не нужен: текст не уходит под кнопку.
        padding_bottom=SPACE.gap_md,
        overflow_x='hidden',
        custom_attrs={'data-transcript': 'true', 'data-mode': 'working'},
    )
    return component


def _share_notice() -> rx.Component:
    """Сообщение панели ссылок: отказ объявляется сразу, успех — вежливо."""
    component: rx.Component = notice(ChatState.share_notice, ChatState.share_notice_kind)
    return component


def _panel_notice(state: Any = ChatState) -> rx.Component:
    """Служебное сообщение панели: роль и live-режим выводятся из тона.

    Ошибка объявляется сразу (`role='alert'`), успех и информация — вежливо.
    Фиксированный `assertive`/`polite` сделал бы один из исходов либо тихим,
    либо навязчивым.
    """
    component: rx.Component = notice(state.notice, state.notice_kind, on_close=state.dismiss_notice)
    return component


def _scroll_to_bottom_button() -> rx.Component:
    """Кнопка «Вниз»: возврат к низу ленты, когда скролл откреплён.

    Видимость включает CSS по атрибуту `data-unpinned`, который ставит
    `assets/transcript.js` на узел `[data-transcript]`; поэтому per-render
    состояния нет. Кнопка — отдельная полоса под скроллом в flex-колонке
    ленты: она не перекрывает текст ответа, а скрытое состояние сохраняет
    высоту полосы, чтобы лента не прыгала при появлении кнопки.
    """
    component: rx.Component = rx.button(
        rx.icon('arrow-down', size=ICONS.md),
        aria_label=t('chat.activity.scroll_to_bottom'),
        variant='ghost',
        padding='0',
        # Ghost-кнопка компенсирует padding отрицательным margin: внутри потока
        # это дало бы +8 px и горизонтальный скролл, поэтому margin обнулён.
        margin='0',
        width=COMPONENTS.icon_tile,
        height=COMPONENTS.icon_tile,
        min_width=COMPONENTS.icon_tile,
        min_height=COMPONENTS.icon_tile,
        align_self='center',
        flex_shrink='0',
        border_radius=RADII.pill,
        background=TOKENS.surface_card,
        color=TOKENS.text_muted,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        box_shadow=ELEVATION.card,
        _hover={'background': TOKENS.surface_raised},
        _focus_visible=focus_outline(),
        custom_attrs={'data-transcript-action': 'bottom'},
    )
    return component


def _chat_panel() -> rx.Component:
    """Центральная панель чата: шапка, лента, HITL и закреплённый композер."""
    component: rx.Component = rx.flex(
        _panel_header(),
        rx.cond(
            ChatState.notice_visible,
            # Тон задаёт режим объявления: ошибка — сразу, статус — вежливо.
            _panel_notice(ChatState),
        ),
        rx.cond(
            (ChatState.status == RunStatus.DEGRADED.value)
            & (ChatState.has_activity == False)  # noqa: E712 - Var-сравнение
            & (ChatState.outcome_run_id != ''),
            rx.hstack(
                rx.spacer(),
                _report_problem_button(
                    run_id=ChatState.outcome_run_id,
                    status=RunStatus.DEGRADED.value,
                    detail=ChatState.notice,
                ),
                width='100%',
                spacing='2',
                align='center',
                wrap='wrap',
            ),
            rx.fragment(),
        ),
        rx.cond(
            ChatState.show_share_panel,
            rx.box(
                rx.vstack(
                    rx.cond(
                        ChatState.share_notice != '',
                        _share_notice(),
                    ),
                    rx.cond(
                        ChatState.has_share_link,
                        rx.hstack(
                            rx.text(
                                ChatState.share_url,
                                font_size=TYPE.meta,
                                font_family=FONT_MONO,
                                word_break='break-all',
                                custom_attrs={'data-share-url': 'true'},
                                width='100%',
                            ),
                            rx.button(
                                t('chat.share.copy'),
                                on_click=rx.set_clipboard(ChatState.share_url),
                                size='1',
                                variant='soft',
                                color_scheme='gray',
                                custom_attrs={'data-share-action': 'copy'},
                            ),
                            spacing='2',
                            width='100%',
                            align='center',
                        ),
                    ),
                    rx.cond(
                        ChatState.has_share_links,
                        rx.vstack(
                            rx.foreach(ChatState.share_links, _share_link_row),
                            spacing='1',
                            width='100%',
                        ),
                    ),
                    rx.cond(
                        ChatState.share_enabled,
                        confirm_dialog(
                            rx.button(
                                t('chat.share.revoke'),
                                size='1',
                                variant='ghost',
                                color_scheme='gray',
                                color=TOKENS.text_secondary,
                                custom_attrs={'data-share-action': 'revoke'},
                            ),
                            title=t('chat.share.revoke_title'),
                            description=t('chat.share.revoke_description'),
                            on_confirm=ChatState.revoke_share_links,
                            confirm_label=t('chat.share.revoke_confirm'),
                            confirm_attrs={'data-share-action': 'revoke-confirm'},
                        ),
                    ),
                    spacing='1',
                    align_items='start',
                    width='100%',
                ),
                role='status',
                padding=SPACE.gap_md,
                border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
                border_radius=RADII.card,
                box_shadow=ELEVATION.card,
                width='100%',
            ),
        ),
        rx.cond(ChatState.is_welcome, _welcome_stage(), _working_stage()),
        citation_drawer(ChatState, surface='main'),
        rewrite_dialog(),
        direction='column',
        align='stretch',
        spacing='3',
        flex='1',
        height='100%',
        min_height='0',
        min_width='0',
        width='100%',
        max_width=LAYOUT.content_width,
        margin='0 auto',
        # Панель остаётся containing block для оверлеев и статусных элементов.
        position='relative',
        custom_attrs={'data-chat-panel': 'true', 'data-chat-surface': 'main'},
    )
    return component


def _inspector_panel() -> rx.Component:
    """Инспектор контекста; импорт отложен из-за цикла пакета компонентов.

    `workspace.components` при инициализации импортирует `history`, который
    импортирует `chat.components`; модульный импорт инспектора здесь замыкал бы
    цикл на частично загруженном модуле чата.
    """
    from src.ui_reflex.workspace.components.inspector import inspector_panel  # noqa: PLC0415 - разрыв цикла

    component: rx.Component = inspector_panel()
    return component


def chat_view() -> rx.Component:
    """Раздел «Чат»: колонка истории, рабочая панель ассистента и инспектор.

    Панель — единственный владелец вертикального скролла раздела: транскрипт
    растягивается, композер закреплён в доке. Высота приходит от app-shell.
    Постоянная колонка истории (260 px) появляется от `105em` (1680 px) и только
    при наличии разговоров; ниже порога история открывается шторкой из шапки.
    Статичный инспектор от `xl` (1536 px) пристыкован к правому краю окна, а
    колонка ленты центрируется в свободной части.
    """
    component: rx.Component = rx.flex(
        rx.cond(ChatState.has_conversations, _history_sidebar(), rx.fragment()),
        _chat_panel(),
        _inspector_panel(),
        direction='row',
        width='100%',
        height='100%',
        flex='1',
        min_height='0',
        align='stretch',
        spacing='0',
    )
    return component
