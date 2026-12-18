"""Компоненты Reflex-чата: список чатов, сообщения, карточка HITL, статус и отмена."""

from __future__ import annotations

from typing import Any

import reflex as rx

# Композер живёт в отдельном модуле: `_submit_slot` остаётся реэкспортом для
# прежней точки импорта тестов, обратной зависимости от ленты нет.
from src.ui_reflex.blocks.chat import answer_action, copy_button, message_bubble
from src.ui_reflex.blocks.conversations import conversation_row
from src.ui_reflex.chat.activity_state import activity_expanded_by_default
from src.ui_reflex.chat.composer import _submit_slot, composer_card
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.chat.tool_preview import tool_preview_sections
from src.ui_reflex.chat.welcome import welcome_block
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.dialogs import confirm_dialog
from src.ui_reflex.design.focus import focus_outline
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, LAYERS, LAYOUT, RADII, SIZES, SPACE, TYPE
from src.ui_reflex.design.links import link_button
from src.ui_reflex.design.markdown import MARKDOWN_COMPONENT_MAP, MARKDOWN_STYLE
from src.ui_reflex.design.notices import notice
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t
from src.ui_reflex.projection import RUN_STATUS_TONES

__all__ = ['_submit_slot', 'chat_view', 'support_launcher', 'support_widget']

#: Стартовое раскрытие групп шагов из настроек UI-адаптера. Нативные
#: `<details>` дальше не зависят от сервера: каждая группа раскрывается сама.
_ACTIVITY_OPEN_DEFAULT = activity_expanded_by_default()


def _copy_button() -> rx.Component:
    """Копировать ответ: разметка действия общая с read-only просмотром."""
    return copy_button()


def _feedback_button(item: Any, *, value: str, icon: str, label: Any, state: Any = ChatState) -> rx.Component:
    """Кнопка лайка/дизлайка с активным состоянием из истории; подпись — `Var` каталога.

    `aria-pressed` есть только у оценки: это переключатель, а не одноразовое
    действие, и состояние обязано читаться скринридером.
    """
    active = item.get('rating', '0') == value
    return answer_action(
        icon,
        label=label,
        on_click=state.rate_message(item.get('run_id', ''), value),
        attrs={
            'data-feedback': 'up' if value == '1' else 'down',
            'aria-pressed': rx.cond(active, 'true', 'false'),
        },
        background=rx.cond(active, TOKENS.nav_active_bg, 'transparent'),
        color=rx.cond(active, TOKENS.nav_active_text, TOKENS.text_muted),
    )


def _feedback_row(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Оценки ответа: скрыты, пока run не сохранён или ещё выполняется.

    Во время run ответ не записан: оценка была бы отклонена сервером.
    """
    component: rx.Component = rx.cond(
        (item.get('run_id', '') != '') & (state.is_busy == False),  # noqa: E712 - Var-сравнение
        rx.hstack(
            _feedback_button(item, value='1', icon='thumbs-up', label=t('chat.feedback.up'), state=state),
            _feedback_button(item, value='-1', icon='thumbs-down', label=t('chat.feedback.down'), state=state),
            spacing='1',
            wrap='nowrap',
            flex_shrink='0',
        ),
        rx.fragment(),
    )
    return component


def _message_bubble(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Реплика ленты с действиями чата: разметка живёт в `blocks.chat`.

    Здесь остаётся только привязка к `ChatState`: публичный просмотр по ссылке
    берёт `message_bubble` напрямую и не тянет приватное состояние. Признак
    потока переводится в `data-streaming` пузыря: DOM-сглаживание адресует
    ровно один ответ, а не всю ленту. Рассуждения хода показываются над
    репликой отдельным сворачиваемым блоком.
    """
    attrs = {'data-streaming': rx.cond(item.get('streaming', '') == '1', 'true', 'false')}
    if isinstance(item, dict):
        bubble: rx.Component = message_bubble(item, feedback=_feedback_row(item, state=state), attrs=attrs)
        if not item.get('reasoning'):
            return bubble
        component: rx.Component = _with_reasoning(item, bubble)
        return component
    return rx.cond(
        item.get('reasoning', '') != '',
        _with_reasoning(
            item,
            message_bubble(item, feedback=_feedback_row(item, state=state), attrs=attrs),
        ),
        message_bubble(item, feedback=_feedback_row(item, state=state), attrs=attrs),
    )


def _conversation_item(item: Any) -> rx.Component:
    """Строка списка чатов: общий вид строки разговора с подсветкой открытого.

    Высота строки постоянна: заголовок обрезается многоточием, а время стоит
    справа, поэтому список читается как плотный указатель, а не как карточки.
    Ссылка остаётся владельцем `data-conversation`, удаление — отдельной
    кнопкой, чтобы случайное нажатие не открывало разговор.
    """
    component: rx.Component = conversation_row(
        item,
        locale_var=ChatState.locale,
        on_delete=ChatState.delete_conversation(item['conversation_id']),
        variant='sidebar',
        on_open=ChatState.close_history,
        active=ChatState.active_conversation == item['conversation_id'],
    )
    return component


def _approval_card(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Карточка подтверждения: внешний вызов или обращение в поддержку.

    Внешний вызов показывает аргументы, обращение — тему, текст и метки:
    подменять их diff'ом значило бы обещать правку существующего текста.
    Неизвестный вид рисует нейтральную карточку с тем же действием решения.
    """
    is_tool = item['kind'] == 'mcp_tool'
    is_support = item['kind'] == 'support_issue'
    component: rx.Component = rx.card(
        rx.vstack(
            rx.hstack(
                rx.badge(
                    rx.cond(
                        is_support,
                        f'{t("chat.approval.support_issue")} {item.get("issue_title", "")}',
                        rx.cond(
                            is_tool,
                            f'{t("chat.approval.tool")} {item["tool"]}',
                            item['kind_label'],
                        ),
                    )
                ),
                rx.cond(
                    is_support,
                    rx.badge(item.get('issue_repo', ''), variant='soft'),
                    rx.cond(
                        is_tool,
                        status_badge(t('chat.approval.external_call'), 'warning'),
                        rx.badge(item['base_version'], variant='soft'),
                    ),
                ),
                rx.cond(
                    item['origin_subagent'] != '',
                    rx.badge(
                        f'{t("chat.approval.subagent")} {item["origin_subagent"]}',
                        variant='soft',
                        color_scheme='violet',
                    ),
                    rx.fragment(),
                ),
                width='100%',
            ),
            rx.text(item['rationale'], size='2', color=TOKENS.text_secondary),
            rx.cond(
                is_support,
                rx.vstack(
                    rx.text(t('chat.approval.issue_body'), size='2', weight='bold'),
                    rx.box(
                        rx.text(item['after_text'], white_space='pre-wrap', size='1'),
                        padding='0.5em',
                        background=TOKENS.surface_muted_bg,
                        border_radius=RADII.control,
                        width='100%',
                    ),
                    rx.cond(
                        item.get('issue_labels', '') != '',
                        rx.text(f'{t("chat.approval.issue_labels")}: {item.get("issue_labels", "")}', size='1'),
                        rx.fragment(),
                    ),
                    spacing='1',
                    width='100%',
                ),
                rx.cond(
                    is_tool,
                    rx.vstack(
                        rx.text(t('chat.approval.call_args'), size='2', weight='bold'),
                        rx.box(
                            rx.text(item['after_text'], white_space='pre-wrap', size='1'),
                            padding='0.5em',
                            background=TOKENS.surface_muted_bg,
                            border_radius=RADII.control,
                            width='100%',
                        ),
                        spacing='1',
                        width='100%',
                    ),
                    rx.box(
                        rx.text(item['after_text'], white_space='pre-wrap', size='1'),
                        padding='0.5em',
                        background=TOKENS.surface_muted_bg,
                        border_radius=RADII.control,
                        width='100%',
                    ),
                ),
            ),
            rx.hstack(
                rx.button(
                    rx.cond(is_support, t('chat.approval.send_issue'), t('chat.approval.approve')),
                    on_click=state.decide(item['proposal_id'], 'approve'),
                    background=TOKENS.success_solid,
                    color=TOKENS.on_success,
                    disabled=state.deciding,
                    _hover={'background': TOKENS.success_solid_hover},
                ),
                rx.button(
                    t('chat.approval.reject'),
                    on_click=state.decide(item['proposal_id'], 'reject'),
                    background=TOKENS.danger_bg,
                    color=TOKENS.danger_text,
                    disabled=state.deciding,
                    _hover={'background': TOKENS.surface_muted_bg},
                ),
                # Отдельная проверка: аргументы, основание и область на адресуемой
                # странице. Ссылка — один узел `<a>`, а не кнопка внутри ссылки:
                # иначе на одно действие приходится два tab-stop.
                link_button(
                    'chat.approval.review',
                    href=f'/review/{item["proposal_id"]}',
                    icon='shield_check',
                    variant='ghost',
                    size='sm',
                    data_action='open-review',
                    custom_attrs={'data-proposal': item['proposal_id']},
                ),
                spacing='2',
            ),
            # Пока решение пишется, все карточки неактивны: подпись объясняет
            # паузу, а не оставляет кнопки «сломанными».
            rx.cond(
                state.deciding,
                rx.text(t('chat.approval.deciding'), size='1', color=TOKENS.text_muted),
            ),
            spacing='3',
            width='100%',
        ),
        width='100%',
        border_radius=RADII.card,
        box_shadow=ELEVATION.card,
        padding=SPACE.gap_md,
        aria_busy=state.deciding,
    )
    return component


def _approval_receipt(item: Any) -> rx.Component:
    """Компактная строка-квитанция решения HITL из журнала (`approval.resolved`)."""
    color = rx.cond(
        item['tone'] == 'rejected',
        TOKENS.danger_text,
        rx.cond(item['tone'] == 'approved', TOKENS.success_text, TOKENS.text_secondary),
    )
    component: rx.Component = rx.hstack(
        rx.text(item['label'], font_size=TYPE.meta, color=color),
        spacing='1',
        align='center',
        width='100%',
        padding_x='0.25em',
        custom_attrs={'data-approval-receipt': item['receipt_id']},
    )
    return component


def _history_list() -> rx.Component:
    """Список сохранённых разговоров: общий для постоянной колонки и мобильной шторки."""
    component: rx.Component = rx.vstack(
        rx.text(t('chat.history_title'), size='2', weight='bold', color=TOKENS.text_muted),
        rx.cond(
            ChatState.has_conversations,
            rx.vstack(
                rx.foreach(ChatState.conversations, _conversation_item),
                spacing='1',
                width='100%',
            ),
            rx.text(t('chat.history_empty'), size='1', color=TOKENS.text_subtle),
        ),
        spacing='3',
        align_items='start',
        width='100%',
    )
    return component


def _history_sidebar() -> rx.Component:
    """Левая колонка десктопа: история разговоров со своим скроллом.

    Ниже `md` колонка скрыта: там историю открывает шторка в шапке панели,
    поэтому третьей полосы прокрутки на 768–991 px нет.
    """
    component: rx.Component = rx.vstack(
        _history_list(),
        width=LAYOUT.chat_sidebar_width,
        min_width=LAYOUT.chat_sidebar_min_width,
        height='100%',
        min_height='0',
        flex_shrink='0',
        overflow_y='auto',
        padding=SPACE.gap_sm,
        # Колонка — отдельная поверхность: без неё история читается как
        # плавающий текст на фоне страницы.
        background=TOKENS.surface_card,
        border_right=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        # Пустая колонка отнимает четверть ширины у приветствия. Условие стоит
        # внутри `md`-значения: вложенный объект `{{initial, md}}` в css невалиден,
        # и колонка оставалась видимой на мобильном, оставляя композеру ~100 px.
        display=rx.breakpoints(initial='none', md=rx.cond(ChatState.has_conversations, 'flex', 'none')),
    )
    return component


def _history_drawer() -> rx.Component:
    """Шторка истории разговоров; внутри только список, без нового чата.

    Постоянной колонки истории в чате больше нет: на 1280 рейл 224, панель
    чата 720 и инспектор 320 не помещаются вместе, а на 992–1279 колонка
    отнимала бы у ленты ещё 260 px. Поэтому история живёт в шторке на любой
    ширине, а её место справа занимает контекст разговора.
    """
    component: rx.Component = rx.drawer.root(
        rx.drawer.trigger(
            rx.button(
                rx.icon('history', size=ICONS.lg),
                variant='ghost',
                aria_label=t('chat.history_chats'),
                custom_attrs={'data-history-trigger': 'true'},
                min_width=SIZES.touch_min,
                min_height=SIZES.touch_min,
            ),
        ),
        rx.drawer.overlay(z_index=LAYERS.drawer),
        rx.drawer.portal(
            rx.drawer.content(
                rx.vstack(
                    rx.text(t('chat.history_chats'), size='4', weight='bold'),
                    rx.box(
                        _history_list(),
                        width='100%',
                        flex='1',
                        min_height='0',
                        overflow_y='auto',
                    ),
                    height='100%',
                    width='100%',
                    spacing='3',
                    padding='0.75rem',
                    align_items='start',
                    custom_attrs={'data-chat-history': 'true'},
                ),
                top='0',
                right='auto',
                height='100%',
                width=LAYOUT.drawer_width,
                background=TOKENS.surface_muted_bg,
            ),
            width='100%',
        ),
        direction='left',
        open=ChatState.history_open,
        on_open_change=ChatState.set_history_open,
    )
    return component


def _activity_icon(severity: Any) -> rx.Component:
    """Иконка тональности группы шагов: форма различает статусы без цвета."""
    component: rx.Component = rx.match(
        severity,
        (
            'running',
            rx.box(
                rx.spinner(size='1', class_name='activity-motion'),
                rx.icon('circle-dot', size=ICONS.md, class_name='activity-static'),
                display='inline-flex',
                align_items='center',
            ),
        ),
        ('error', rx.icon('circle-alert', size=ICONS.md, color=TOKENS.danger_text)),
        ('warn', rx.icon('triangle-alert', size=ICONS.md, color=TOKENS.warning_text)),
        ('wait', rx.icon('hand', size=ICONS.md)),
        ('unknown', rx.icon('circle-help', size=ICONS.md, color=TOKENS.text_muted)),
        rx.icon('circle-check', size=ICONS.md, color=TOKENS.success_text),
    )
    return component


def _activity_row(item: Any) -> rx.Component:
    """Строка шага в ленте: иконка, что сделано и длительность.

    Подпись статуса, число попыток и причина живут в заголовке только у
    отказов: сбой нельзя прятать за кликом. Аргументы и результат раскрываются
    по шагу, потому что это отдельный, более глубокий уровень деталей.
    """
    has_preview = item['args_preview'] + item['result_preview'] != ''
    status_note = rx.match(
        item['status'],
        *[
            (
                status,
                rx.hstack(
                    rx.text(item['status_label'], size='1', color=TOKENS.text_muted, flex_shrink='0'),
                    rx.cond(
                        item['detail'] != '',
                        # Причина обрезана в заголовке; полный текст — в тултипе.
                        rx.text(
                            item['detail'],
                            size='1',
                            color=TOKENS.text_muted,
                            truncate=True,
                            title=item['detail'],
                        ),
                    ),
                    spacing='1',
                    align='center',
                    flex_shrink='0',
                ),
            )
            for status in ('error', 'unknown', 'cancelled', 'empty', 'wait')
        ],
        rx.fragment(),
    )
    summary = rx.hstack(
        rx.match(
            item['status'],
            (
                'running',
                rx.box(
                    rx.spinner(size='1', class_name='activity-motion'),
                    rx.icon('circle-dot', size=ICONS.sm, class_name='activity-static'),
                    display='inline-flex',
                    align_items='center',
                ),
            ),
            ('ok', rx.icon('check', size=ICONS.sm)),
            ('empty', rx.icon('circle-minus', size=ICONS.sm, color=TOKENS.text_muted)),
            ('error', rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text)),
            ('cancelled', rx.icon('circle-stop', size=ICONS.sm)),
            ('unknown', rx.icon('circle-help', size=ICONS.sm)),
            rx.icon('circle', size=ICONS.sm),
        ),
        rx.text(item['label'], size='2', flex='1', min_width='0', truncate=True),
        status_note,
        rx.text(
            item['duration'],
            size='1',
            color=TOKENS.text_subtle,
            flex_shrink='0',
            style={'font_variant_numeric': 'tabular-nums'},
        ),
        rx.cond(has_preview, rx.icon('chevron-down', size=ICONS.sm, flex_shrink='0'), rx.fragment()),
        spacing='2',
        align='center',
        width='100%',
        min_height=SIZES.row,
        padding_x='0.25em',
        border_radius=RADII.control,
        _hover={'background': TOKENS.surface_muted_bg},
    )
    content: rx.Component = rx.cond(
        has_preview,
        rx.el.details(
            rx.el.summary(summary, cursor='pointer', width='100%', list_style='none'),
            rx.vstack(
                rx.hstack(
                    rx.text(item['status_label'], size='1', color=TOKENS.text_muted),
                    rx.cond(
                        item['attempts'] != '1',
                        rx.text(item['attempts_label'], size='1', color=TOKENS.text_muted),
                    ),
                    spacing='1',
                    align='center',
                    wrap='wrap',
                ),
                # Заголовок обрезает причину; раскрытая секция показывает её целиком.
                rx.cond(
                    item['detail'] != '',
                    rx.text(item['detail'], size='1', color=TOKENS.text_muted, white_space='normal'),
                ),
                tool_preview_sections(item),
                spacing='1',
                width='100%',
                align_items='start',
                padding_x='0.25em',
                padding_bottom='0.35em',
            ),
            width='100%',
        ),
        summary,
    )
    component: rx.Component = rx.el.li(
        content,
        key=item['row_id'],
        list_style='none',
        padding_left=rx.cond(item['scope'] == 'root', '0', '1em'),
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component


def _subagent_badge(item: Any) -> rx.Component:
    """Бейдж статуса карточки: форма различает состояния без опоры на цвет."""
    component: rx.Component = rx.match(
        item['card_status'],
        (
            'running',
            rx.box(
                rx.spinner(size='1', class_name='activity-motion'),
                rx.icon('circle-dot', size=ICONS.sm, class_name='activity-static'),
                display='inline-flex',
                align_items='center',
            ),
        ),
        ('waiting', rx.icon('hand', size=ICONS.sm)),
        ('complete', rx.icon('check', size=ICONS.sm, color=TOKENS.success_text)),
        ('cancelled', rx.icon('circle-stop', size=ICONS.sm)),
        ('error', rx.icon('circle-alert', size=ICONS.sm, color=TOKENS.danger_text)),
        rx.icon('circle', size=ICONS.sm),
    )
    return component


def _card_markdown(text: Any, *, color: Any) -> rx.Component:
    """Markdown ответа субагента: та же структура, что у реплики, компактным кеглем.

    Общий `MARKDOWN_STYLE` задаёт базовый кегль ответа (15 px): внутри карточки
    шага он оказывался крупнее её заголовка, поэтому базовый кегль и цвет
    переопределены. `use_raw=False` — текст субагента недоверенный, сырой HTML
    не рендерим.
    """
    component: rx.Component = rx.markdown(
        text,
        width='100%',
        use_raw=False,
        style={
            **MARKDOWN_STYLE,
            'font_size': TYPE.body_sm,
            'line_height': '1.55',
            'color': color,
        },
        component_map=MARKDOWN_COMPONENT_MAP,
        padding_top='0.35em',
    )
    return component


def _with_reasoning(item: Any, bubble: rx.Component) -> rx.Component:
    """Поставить сворачиваемый блок рассуждений над репликой ассистента."""
    component: rx.Component = rx.vstack(
        _reasoning_block(item),
        bubble,
        spacing='2',
        width='100%',
        align_items='start',
    )
    return component


def _reasoning_block(item: Any) -> rx.Component:
    """Рассуждения модели: нативный `<details>`, как у карточки субагента.

    `open` переводит серверный признак `reasoning_collapsed`: пока ответ не
    начался, блок раскрыт, первый токен ответа его сворачивает.
    """
    component: rx.Component = rx.el.details(
        rx.el.summary(
            rx.text(
                t('chat.activity.reasoning'),
                as_='span',
                size='1',
                color=TOKENS.text_muted,
                cursor='pointer',
            ),
            list_style='none',
            cursor='pointer',
            width='100%',
        ),
        rx.box(
            _card_markdown(item.get('reasoning', ''), color=TOKENS.text_secondary),
            border_left=f'{BORDERS.accent} solid {TOKENS.border_default}',
            padding_left='0.75em',
            width='100%',
        ),
        open=item.get('reasoning_collapsed', '1') == '0',
        width='100%',
        custom_attrs={'data-reasoning': 'true'},
    )
    return component


def subagent_card(item: Any) -> rx.Component:
    """Collapsible-карточка субагента: имя, статус, ответ и reasoning.

    `item` — строка действия с `is_subagent='1'`. `rx.foreach` отдаёт Var, а не
    Python-объект, поэтому поля читаются из строки напрямую: их состав совпадает
    с `src.ui_reflex.projection.types.SubagentCardView`.

    Секции — нативные `<details>`: раскрытие не требует серверного состояния,
    а привязка `open` к статусу автоматически сворачивает ответ завершённой
    проверки и оставляет его доступным по клику.
    """
    label = rx.cond(item['subagent'] != '', item['subagent'], t('chat.activity.default_subagent'))
    component: rx.Component = rx.el.li(
        rx.vstack(
            rx.hstack(
                _subagent_badge(item),
                rx.text(label, size='2', weight='medium', flex='1', min_width='0', truncate=True),
                rx.text(item['card_status_label'], size='1', color=TOKENS.text_muted, flex_shrink='0'),
                rx.text(
                    item['duration'],
                    size='1',
                    color=TOKENS.text_subtle,
                    flex_shrink='0',
                    style={'font_variant_numeric': 'tabular-nums'},
                ),
                spacing='2',
                align='center',
                width='100%',
            ),
            rx.cond(
                item['content'] != '',
                rx.el.details(
                    rx.el.summary(
                        rx.text(
                            t('chat.activity.subagent_answer'),
                            as_='span',
                            size='1',
                            color=TOKENS.text_muted,
                            cursor='pointer',
                        ),
                    ),
                    _card_markdown(item['content'], color=TOKENS.text_secondary),
                    open=item['card_status'] == 'running',
                    width='100%',
                ),
            ),
            rx.cond(
                item['reasoning'] != '',
                rx.el.details(
                    rx.el.summary(
                        rx.text(
                            t('chat.activity.reasoning'),
                            as_='span',
                            size='1',
                            color=TOKENS.text_muted,
                            cursor='pointer',
                        ),
                    ),
                    _card_markdown(item['reasoning'], color=TOKENS.text_muted),
                    open=item['reasoning_collapsed'] == '0',
                    width='100%',
                ),
            ),
            spacing='1',
            align_items='start',
            width='100%',
            padding='0.35em 0.5em',
            border_radius=RADII.control,
            background=TOKENS.surface_muted_bg,
        ),
        key=item['row_id'],
        list_style='none',
        custom_attrs={'data-step': 'true'},
        width='100%',
    )
    return component


def _activity_item(item: Any) -> rx.Component:
    """Строка ленты действий: карточка субагента или обычный вызов инструмента."""
    component: rx.Component = rx.cond(
        item['is_subagent'] == '1',
        subagent_card(item),
        _activity_row(item),
    )
    return component


def _activity_details(rows: Any, hidden_label: Any) -> rx.Component:
    """Раскрытый список шагов группы: без рамки и без второго скролла.

    Прокрутка принадлежит транскрипту: собственный `overflow` у списка заставлял
    бы ленту и шаги прокручиваться независимо. Строки приходят параметром,
    потому что у каждого хода свой след, а не общий текущий список.
    """
    component: rx.Component = rx.box(
        rx.el.ol(
            rx.foreach(rows, _activity_item),
            list_style='none',
            padding='0',
            margin='0',
            width='100%',
        ),
        rx.cond(
            hidden_label != '',
            rx.text(hidden_label, size='1', color=TOKENS.text_muted, padding='0.25em'),
        ),
        padding_x='0.5em',
        width='100%',
    )
    return component


def _activity_announcer(*, state: Any = ChatState) -> rx.Component:
    """Скрытая live-region: озвучивает только значимые шаги, а не каждую дельту."""
    component: rx.Component = rx.text(
        state.activity_announce,
        role='status',
        aria_live='polite',
        aria_atomic='true',
        style={
            'position': 'absolute',
            'width': '1px',
            'height': '1px',
            'padding': '0',
            'margin': '-1px',
            'overflow': 'hidden',
            'clip': 'rect(0, 0, 0, 0)',
            'white_space': 'nowrap',
            'border': '0',
        },
    )
    return component


def _steps_group(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Компактная группа шагов запуска внутри ленты.

    Свёрнутая строка — единственный видимый уровень: сводка, тональность и
    оговорка к ответу. Сами шаги раскрываются списком без собственного скролла;
    `aria-live="off"` на группе оставляет озвучку announcer'у, иначе транскрипт
    читал бы каждый вызов.

    Раскрытие — нативный `<details>`: группы не делят серверное состояние и
    раскрываются независимо, без раундтрипа. `open` задаёт только стартовое
    состояние из настройки; после монтирования им владеет браузер.

    `item` — элемент ленты вида `{'kind': 'steps', 'run_id', 'summary',
    'summary_short', 'severity', 'hidden_label', 'active'}`. Строки текущего
    хода лежат в `state.activity`, завершённых — в `state.activity_groups` по
    `run_id`. `id` включает `run_id`: шаги живут и в основной ленте, и в ленте
    виджета поддержки, и фиксированный id давал бы два элемента на документ.
    """
    details_id = f'activity-details-{item["run_id"]}'
    # `.get(..., [])` — безопасная форма: неактивная ветка `rx.cond` строится,
    # но для активной группы её ключа в карте нет и без default был бы `undefined`.
    archived_rows = state.activity_groups.get(item['run_id'], [])
    rows = rx.cond(item['active'] == '1', state.activity, archived_rows)
    hidden_label = rx.cond(item['active'] == '1', state.activity_hidden_label, item['hidden_label'])
    component: rx.Component = rx.box(
        rx.el.details(
            rx.el.summary(
                _activity_icon(item['severity']),
                rx.text(
                    item['summary'],
                    display=rx.breakpoints(initial='none', md='block'),
                    size='2',
                    truncate=True,
                    flex='1',
                    min_width='0',
                    text_align='left',
                    # Обрезанную подпись запуска можно прочитать целиком наведением.
                    title=item['summary'],
                ),
                rx.text(
                    item['summary_short'],
                    display=rx.breakpoints(initial='block', md='none'),
                    size='2',
                    truncate=True,
                    flex='1',
                    min_width='0',
                    text_align='left',
                    title=item['summary'],
                ),
                rx.icon('chevron-down', size=ICONS.md, flex_shrink='0', class_name='activity-chevron'),
                aria_label=t('chat.activity.aria'),
                custom_attrs={'data-activity': 'true', 'data-run-id': item['run_id']},
                display='flex',
                align_items='center',
                gap='0.5em',
                width='100%',
                min_height=SIZES.row,
                padding_x='0.25em',
                cursor='pointer',
                text_align='left',
                border_radius=RADII.control,
                list_style='none',
            ),
            _activity_details(rows, hidden_label),
            aria_live='off',
            open=_ACTIVITY_OPEN_DEFAULT,
            id=details_id,
            custom_attrs={'data-activity-group': 'true'},
            width='100%',
        ),
        rx.cond(
            state.answer_caveat != '',
            rx.text(
                state.answer_caveat,
                size='1',
                color=TOKENS.text_muted,
                padding_x='0.25em',
            ),
        ),
        aria_live='off',
        padding=SPACE.gap_sm,
        # Карточка `details.steps` макета: волосок и скругление отделяют
        # раскрываемые шаги от текста ответа, но не превращают их в контрол.
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.surface,
        background=TOKENS.surface_card,
        width='100%',
    )
    return component


def _steps_group_style() -> rx.Component:
    """CSS нативного раскрытия: маркер скрыт, шеврон поворачивается при `open`."""
    return rx.el.style(
        'details[data-activity-group] > summary{list-style:none;}'
        'details[data-activity-group] > summary::-webkit-details-marker{display:none;}'
        'details[data-activity-group] > summary .activity-chevron{transition:transform .15s ease;}'
        'details[data-activity-group][open] > summary .activity-chevron{transform:rotate(180deg);}'
    )


def _timeline_item(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Элемент плоской ленты: сообщение, группа шагов или квитанция HITL.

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
        elif kind == 'receipt':
            body = _approval_receipt(item)
            key = item.get('receipt_id', '')
        else:
            body = _message_bubble(item, state=state)
            key = item.get('index', '')
    else:
        body = rx.cond(
            item['kind'] == 'steps',
            _steps_group(item, state=state),
            rx.cond(
                item['kind'] == 'receipt',
                _approval_receipt(item),
                _message_bubble(item, state=state),
            ),
        )
        key = rx.cond(
            item['kind'] == 'steps',
            item['run_id'],
            rx.cond(item['kind'] == 'receipt', item['receipt_id'], item['index']),
        )
    component: rx.Component = rx.box(body, key=key, width='100%')
    return component


def _share_link_row(item: Any) -> rx.Component:
    """Строка ссылки: статус, срок и продление ещё на 24 часа."""
    component: rx.Component = rx.hstack(
        rx.vstack(
            rx.hstack(
                rx.badge(item['status_label'], variant='soft', size='1'),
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
            custom_attrs={'data-share-action': 'extend'},
        ),
        width='100%',
        spacing='2',
        align='center',
    )
    return component


#: Ключи каталога для статусов запуска: набор совпадает с `RunStatus` плюс
#: начальный `idle`. Карта явная, потому что ключ `t()` должен быть статическим.
_STATUS_KEYS: dict[str, str] = {
    'idle': 'chat.status_idle',
    'accepted': 'chat.status_accepted',
    'running': 'chat.status_running',
    'awaiting_decision': 'chat.status_awaiting_decision',
    'completed': 'chat.status_completed',
    'degraded': 'chat.status_degraded',
    'failed': 'chat.status_failed',
    'cancelled': 'chat.status_cancelled',
    'interrupted': 'chat.status_interrupted',
}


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
            size='1',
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
                size='1',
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
        line_height='1.3',
        # `truncate` нет в props Radix Heading этой версии: многоточие задаётся явно.
        min_width='0',
        overflow='hidden',
        text_overflow='ellipsis',
        white_space='nowrap',
        # Обрезанная тема раскрывается в тултипе, а не теряется в многоточии.
        title=topic_text,
    )
    component: rx.Component = rx.hstack(
        _status_badge(),
        _connection_badge(),
        rx.cond(~ChatState.is_welcome, topic, rx.fragment()),
        # Предупреждение о выборе модели остаётся видимым: прятать его в
        # поповер нельзя, иначе ошибка конфигурации не видна до клика.
        rx.cond(
            ChatState.model_notice != '',
            rx.text(
                ChatState.model_notice,
                size='1',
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
                    size='2',
                    min_width=SIZES.touch_min,
                    min_height=SIZES.touch_min,
                    aria_label=t('chat.share.action'),
                    custom_attrs={'data-share-action': 'create'},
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
                size='2',
                min_width=SIZES.touch_min,
                min_height=SIZES.touch_min,
                aria_label=t('chat.new'),
                custom_attrs={'data-action': 'new-chat'},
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
    """Стартовый экран пустого разговора (без ленты и её скролла).

    Блок прижат к композеру, а не центрируется в остатке высоты: разрыв между
    подсказками и полем ввода остаётся ритмическим (сетка), а не превращается
    в 150 px пустого поля.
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


def _transcript(state: Any = ChatState) -> rx.Component:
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
            rx.foreach(state.timeline, lambda item: _timeline_item(item, state=state)),
            rx.cond(
                (~state.has_messages) & (~state.has_activity),
                rx.text(t('chat.activity.empty'), size='2', color=TOKENS.text_subtle),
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
        padding_y='0.5em',
        custom_attrs={'data-transcript': 'true', 'data-mode': 'working'},
    )
    return component


def _approvals_dock(state: Any = ChatState) -> rx.Component:
    """Карточки HITL над композером: блокирующее действие не тонет в скролле.

    Контейнер отделяет очередь решений от ленты: карточка-поверхность и
    собственный предел высоты. Внутри — те же `_approval_card` с парами
    «подтвердить/отклонить», поэтому контракт `data-approvals` не меняется.
    """
    component: rx.Component = rx.card(
        rx.vstack(
            section_title(t('chat.approval.title')),
            rx.foreach(state.approvals, lambda item: _approval_card(item, state=state)),
            spacing='3',
            width='100%',
        ),
        max_height=COMPONENTS.approvals_max_height,
        overflow_y='auto',
        width='100%',
        padding=SPACE.gap_md,
        custom_attrs={'data-approvals': 'true'},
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
    component: rx.Component = notice(state.notice, state.notice_kind)
    return component


def _scroll_to_bottom_button() -> rx.Component:
    """Плавающая кнопка «Вниз»: возврат к низу ленты, когда скролл откреплён.

    Видимость включает CSS по атрибуту `data-unpinned`, который ставит
    `assets/transcript.js` на узел `[data-transcript]`; поэтому per-render
    состояния нет. Кнопка вне скроллящегося потока — абсолютно над композером,
    иначе она сама стала бы частью прокручиваемой ленты.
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
        border_radius=RADII.pill,
        background=TOKENS.surface_card,
        color=TOKENS.text_muted,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        box_shadow=ELEVATION.card,
        _hover={'background': TOKENS.surface_raised},
        _focus_visible=focus_outline(),
        style={
            'position': 'absolute',
            'left': '50%',
            'transform': 'translateX(-50%)',
            'z_index': LAYERS.header,
        },
        custom_attrs={'data-transcript-action': 'bottom'},
    )
    return component


def _chat_panel() -> rx.Component:
    """Центральная панель чата: шапка, лента, HITL и закреплённый композер."""
    component: rx.Component = rx.flex(
        _panel_header(),
        rx.cond(
            ChatState.notice != '',
            # Тон задаёт режим объявления: ошибка — сразу, статус — вежливо.
            _panel_notice(ChatState),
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
                                size='1',
                                font_family='monospace',
                                word_break='break-all',
                                custom_attrs={'data-share-url': 'true'},
                                width='100%',
                            ),
                            rx.button(
                                t('chat.share.copy'),
                                on_click=rx.set_clipboard(ChatState.share_url),
                                size='1',
                                variant='soft',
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
        rx.cond(ChatState.is_welcome, _welcome_area(), _transcript()),
        # Кнопка должна стоять после ленты в DOM: CSS-сосед выбирает её по
        # `data-unpinned` на узле транскрипта.
        _scroll_to_bottom_button(),
        rx.cond(ChatState.has_approvals, _approvals_dock()),
        composer_card(dock=True),
        rx.text(
            t('chat.hotkeys'),
            font_size=TYPE.micro,
            color=TOKENS.text_subtle,
            # На телефоне подсказка клавиш занимала две строки и не имела смысла.
            display=rx.breakpoints(initial='none', sm='block'),
        ),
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
        # Кнопка «Вниз» позиционируется абсолютно относительно панели.
        position='relative',
        custom_attrs={'data-chat-panel': 'true'},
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
    """Раздел «Чат»: рабочая панель ассистента и инспектор контекста.

    Панель — единственный владелец вертикального скролла раздела: транскрипт
    растягивается, композер закреплён в доке. Высота приходит от app-shell.
    Третья колонка — инспектор от `lg`; ниже он скрыт и открывается шторкой
    из шапки панели. Колонка ленты сжимается (`min_width='0'`), поэтому на
    1280 она занимает ~688 px, а не выталкивает панель за экран.
    """
    component: rx.Component = rx.flex(
        _chat_panel(),
        _inspector_panel(),
        direction='row',
        width='100%',
        height='100%',
        flex='1',
        min_height='0',
        align='stretch',
        spacing='0',
        max_width=LAYOUT.workspace_max_width,
        margin='0 auto',
    )
    return component


def support_launcher() -> rx.Component:
    """Круглая кнопка «Помощь» в правом нижнем углу рабочей области.

    На мобильном кнопку заменяет строка «Помощь» в drawer: фиксированный
    виджет перекрыл бы композер. Кнопка скрыта, пока панель открыта.
    """
    component: rx.Component = rx.cond(
        SupportChatState.support_widget_open,
        rx.fragment(),
        rx.box(
            rx.button(
                rx.icon('message_circle', size=ICONS.xl),
                on_click=SupportChatState.start_support,
                aria_label=t('chat.support.launcher'),
                width=SIZES.touch_min,
                height=SIZES.touch_min,
                padding='0',
                margin='0',
                border_radius=RADII.pill,
                background=TOKENS.accent_solid,
                color=TOKENS.on_accent,
                box_shadow=ELEVATION.card,
                _hover={'background': TOKENS.accent_solid},
                _focus_visible=focus_outline(),
                custom_attrs={'data-support-launcher': 'true'},
            ),
            position='fixed',
            right=LAYOUT.page_padding,
            bottom=LAYOUT.page_padding,
            z_index=LAYERS.drawer,
            display=rx.breakpoints(initial='none', md='flex'),
        ),
    )
    return component


def support_widget() -> rx.Component:
    """Плавающая панель поддержки поверх текущего экрана."""
    component: rx.Component = rx.cond(
        SupportChatState.support_widget_open,
        rx.box(
            rx.vstack(
                rx.hstack(
                    rx.icon('life_buoy', size=ICONS.md, color=TOKENS.accent_text),
                    rx.text(t('chat.support.title'), font_size=TYPE.body_sm, weight='bold'),
                    rx.box(flex='1'),
                    rx.button(
                        rx.icon('x', size=ICONS.md),
                        on_click=SupportChatState.close_support_widget,
                        aria_label=t('chat.support.close'),
                        variant='ghost',
                        size='2',
                        padding='0',
                        margin='0',
                        min_width=SIZES.touch_min,
                        min_height=SIZES.touch_min,
                        custom_attrs={'data-support-close': 'true'},
                    ),
                    width='100%',
                    align='center',
                    spacing='2',
                ),
                rx.cond(
                    SupportChatState.notice != '',
                    _panel_notice(SupportChatState),
                ),
                rx.cond(
                    SupportChatState.is_welcome,
                    _welcome_area(support=True),
                    _transcript(SupportChatState),
                ),
                rx.cond(SupportChatState.has_approvals, _approvals_dock(SupportChatState)),
                composer_card(dock=True, state=SupportChatState, compact=True),
                spacing='2',
                height='100%',
                width='100%',
                min_height='0',
            ),
            position='fixed',
            right=LAYOUT.page_padding,
            bottom=LAYOUT.page_padding,
            # Отступы симметричны: `right` уже занимает page_padding, поэтому
            # ширина вычитает его с обеих сторон, а не только справа.
            width=rx.breakpoints(initial='calc(100vw - 48px)', md='420px'),
            height=rx.breakpoints(initial='calc(100dvh - 24px)', md='640px'),
            max_height='calc(100dvh - 48px)',
            padding=SPACE.gap_md,
            background=TOKENS.surface_card,
            border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
            border_radius=RADII.card,
            box_shadow=ELEVATION.card,
            overflow='hidden',
            z_index=LAYERS.drawer,
            custom_attrs={
                'data-support-widget': 'true',
                'role': 'region',
                'aria-label': t('chat.support.title'),
            },
        ),
        rx.fragment(),
    )
    return component
