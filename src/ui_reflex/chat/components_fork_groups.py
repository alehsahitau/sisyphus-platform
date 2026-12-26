"""Карточки ForkAdvisor / SpeculativeFork над композером чата.

Предложение ветвления показывает выдержку ответа и два явных действия, но не
запускает run само: «Ответвить» открывает черновик ветки. Спекулятивные группы
показывают фон, результат арбитража или ничью; ветка открывается только явным
действием владельца (adopt) и не выбирается автоматически.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.blocks.proposals import action_row, decision_button, proposal_card
from src.ui_reflex.chat.fork_groups import FORK_GROUPS_WATCH_INTERVAL_MS
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.components import timestamp
from src.ui_reflex.design.badges import status_badge
from src.ui_reflex.design.headings import section_title
from src.ui_reflex.design.layout import BORDERS, COMPONENTS, ICONS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import t

__all__ = [
    '_fork_group_card',
    '_fork_groups_dock',
    '_fork_groups_poll_trigger',
    '_fork_groups_waiting_row',
]


def _str_value(value: Any) -> Any:
    """Сузить скаляр строки группы до `str`/`Var[str]` после объединённого поля."""
    if isinstance(value, rx.Var):
        return value.to(str)
    return '' if value is None else str(value)


def _get(item: Any, name: str) -> Any:
    """Скалярное поле строки группы или ветки как `str`/`Var[str]`."""
    if isinstance(item, dict):
        return _str_value(item.get(name, ''))
    return _str_value(item[name])


def _branches(item: Any) -> Any:
    """Ветки группы: список для тестового dict либо типизированный Var."""
    if isinstance(item, dict):
        branches = item.get('branches', [])
        return branches if isinstance(branches, list) else []
    raw = item['branches']
    return raw.to(list[dict[str, str]])


def _select(condition: Any, true_factory: Any, false_factory: Any) -> Any:
    """Выбрать ветку лениво для статического dict или отдать `rx.cond` для Var."""
    if isinstance(condition, bool):
        return true_factory() if condition else false_factory()
    return rx.cond(condition, true_factory(), false_factory())


def _excerpt_block(text: Any) -> rx.Component:
    """Выдержка ответа в мягкой плашке с переносом длинных строк."""
    body: rx.Component = rx.box(
        rx.text(
            text,
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
            min_width='0',
        ),
        padding=SPACE.gap_sm,
        background=TOKENS.surface_muted_bg,
        border_radius=RADII.control,
        width='100%',
        min_width='0',
    )
    if isinstance(text, str):
        return body if text.strip() else rx.fragment()
    component: rx.Component = rx.cond(text != '', body, rx.fragment())
    return component


def _hint_text(item: Any) -> rx.Component:
    """Пояснение состояния карточки: почему ничего не запускается/выбирается само."""
    component: rx.Component = rx.text(
        _get(item, 'hint'),
        font_size=TYPE.body_sm,
        color=TOKENS.text_secondary,
        white_space='normal',
        overflow_wrap='anywhere',
        width='100%',
        min_width='0',
    )
    return component


def _branch_meta(branch: Any) -> rx.Component:
    """Строка ветки: стратегия, статус запуска и метка выбранной ветки."""
    run_status_label = _get(branch, 'run_status_label')
    adopted = _get(branch, 'adopted')
    component: rx.Component = rx.hstack(
        rx.text(
            _get(branch, 'strategy_label'),
            font_size=TYPE.meta,
            weight='medium',
            color=TOKENS.text_primary,
            min_width='0',
            white_space='normal',
            overflow_wrap='anywhere',
        ),
        rx.cond(
            run_status_label != '',
            status_badge(run_status_label, 'neutral', size='1'),
            rx.fragment(),
        ),
        rx.cond(
            adopted == '1',
            status_badge(t('chat.fork_group.branch_adopted'), 'success', size='1'),
            rx.fragment(),
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
        min_width='0',
    )
    return component


def _running_branch_row(branch: Any) -> rx.Component:
    """Строка ветки в фоне: статус и выдержка без действий."""
    component: rx.Component = rx.vstack(
        _branch_meta(branch),
        _excerpt_block(_get(branch, 'excerpt')),
        spacing='1',
        align_items='start',
        width='100%',
        min_width='0',
        padding=SPACE.gap_sm,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.control,
    )
    return component


def _open_branch_row(branch: Any, item: Any, *, state: Any, action_busy: Any) -> rx.Component:
    """Ветка с явным действием «Открыть ветку» (adopt + переход)."""
    component: rx.Component = rx.vstack(
        _branch_meta(branch),
        _excerpt_block(_get(branch, 'excerpt')),
        action_row(
            decision_button(
                t('chat.fork_group.open_branch'),
                on_click=state.open_fork_branch(_get(item, 'group_id'), _get(branch, 'branch_id')),
                disabled=action_busy,
                tone='accent',
                chrome='dock',
                icon='split',
                attrs={
                    'data-fork-action': 'open-branch',
                    'data-fork-branch': _get(branch, 'branch_id'),
                },
            ),
            fill_width=True,
        ),
        spacing='2',
        align_items='start',
        width='100%',
        min_width='0',
        padding=SPACE.gap_sm,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.control,
    )
    return component


def _branch_list(item: Any, renderer: Any) -> rx.Component:
    """Список веток: статический для тестового dict и foreach для Var."""
    branches = _branches(item)
    if isinstance(branches, list):
        children = [renderer(branch, item) for branch in branches]
        return rx.vstack(*children, spacing='2', width='100%', min_width='0')
    return rx.vstack(
        rx.foreach(branches, lambda branch: renderer(branch, item)),
        spacing='2',
        width='100%',
        min_width='0',
    )


def _proposal_body(item: Any, *, state: Any, action_busy: Any) -> rx.Component:
    """Тело предложения ветвления: выдержка источника и явные действия."""
    source_excerpt = _get(item, 'source_excerpt')
    source_block: rx.Component = _select(
        source_excerpt != '',
        lambda: rx.vstack(
            rx.text(t('chat.fork_group.source_label'), font_size=TYPE.meta, color=TOKENS.text_muted),
            _excerpt_block(source_excerpt),
            spacing='1',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        rx.fragment,
    )
    actions: rx.Component = action_row(
        decision_button(
            t('chat.fork_group.accept'),
            on_click=state.accept_fork_proposal(_get(item, 'group_id')),
            disabled=action_busy,
            tone='accent',
            chrome='dock',
            icon='split',
            attrs={'data-fork-action': 'accept'},
        ),
        decision_button(
            t('chat.fork_group.dismiss'),
            on_click=state.dismiss_fork_proposal(_get(item, 'group_id')),
            disabled=action_busy,
            tone='reject',
            chrome='dock',
            attrs={'data-fork-action': 'dismiss'},
        ),
        fill_width=True,
    )
    component: rx.Component = rx.vstack(
        _hint_text(item),
        source_block,
        actions,
        spacing='2',
        align_items='start',
        width='100%',
        min_width='0',
    )
    return component


def _running_body(item: Any) -> rx.Component:
    """Тело фоновой группы: статусы веток без кнопок и без обещания готовности."""
    branches_block: rx.Component = _branch_list(item, lambda branch, _item: _running_branch_row(branch))
    branches_label = _get(item, 'branches_label')
    has_branches = _get(item, 'has_branches')
    component: rx.Component = rx.vstack(
        _hint_text(item),
        rx.cond(
            branches_label != '',
            rx.text(branches_label, font_size=TYPE.meta, color=TOKENS.text_muted),
            rx.fragment(),
        ),
        rx.cond(has_branches == '1', branches_block, rx.fragment()),
        spacing='2',
        align_items='start',
        width='100%',
        min_width='0',
    )
    return component


def _decided_body(item: Any, *, state: Any, action_busy: Any) -> rx.Component:
    """Тело решения: выдержка победителя и явное открытие ветки."""
    winner_branch_id = _get(item, 'winner_branch_id')
    winner_excerpt = _get(item, 'winner_excerpt')
    winner_text: rx.Component = _select(
        winner_excerpt != '',
        lambda: _excerpt_block(winner_excerpt),
        lambda: rx.text(
            t('chat.fork_group.winner_excerpt_missing'),
            font_size=TYPE.meta,
            color=TOKENS.text_secondary,
            white_space='normal',
            overflow_wrap='anywhere',
            width='100%',
            min_width='0',
        ),
    )
    winner_block: rx.Component = rx.vstack(
        rx.text(t('chat.fork_group.winner_label'), font_size=TYPE.meta, color=TOKENS.text_muted),
        winner_text,
        rx.cond(
            _get(item, 'winner_adopted') == '1',
            status_badge(t('chat.fork_group.branch_adopted'), 'success', size='1'),
            rx.fragment(),
        ),
        spacing='1',
        align_items='start',
        width='100%',
        min_width='0',
        padding=SPACE.gap_sm,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.control,
    )
    actions: rx.Component = action_row(
        decision_button(
            t('chat.fork_group.open_branch'),
            on_click=state.open_fork_branch(_get(item, 'group_id'), winner_branch_id),
            disabled=action_busy | (winner_branch_id == ''),
            tone='accent',
            chrome='dock',
            icon='split',
            attrs={'data-fork-action': 'open-winner'},
        ),
        fill_width=True,
    )
    component: rx.Component = rx.vstack(
        _hint_text(item),
        winner_block,
        actions,
        spacing='2',
        align_items='start',
        width='100%',
        min_width='0',
    )
    return component


def _tied_body(item: Any, *, state: Any, action_busy: Any) -> rx.Component:
    """Тело ничьей: обе ветки с выдержками и отдельными кнопками открытия."""
    branches_block: rx.Component = _branch_list(
        item,
        lambda branch, outer: _open_branch_row(
            branch,
            outer,
            state=state,
            action_busy=action_busy,
        ),
    )
    component: rx.Component = rx.vstack(
        _hint_text(item),
        rx.cond(_get(item, 'has_branches') == '1', branches_block, rx.fragment()),
        spacing='2',
        align_items='start',
        width='100%',
        min_width='0',
    )
    return component


def _failed_body(item: Any) -> rx.Component:
    """Компактное тело отказа: причина без сырого кода и без действий."""
    component: rx.Component = rx.vstack(
        _hint_text(item),
        spacing='1',
        align_items='start',
        width='100%',
        min_width='0',
    )
    return component


def _speculative_body(
    item: Any,
    *,
    state: Any,
    action_busy: Any,
) -> rx.Component:
    """Тело спекулятивной группы по её состоянию."""
    status = _get(item, 'status')
    in_progress = (status == 'running') | (status == 'adjudicating')
    component: rx.Component = _select(
        in_progress,
        lambda: _running_body(item),
        lambda: _select(
            status == 'decided',
            lambda: _decided_body(item, state=state, action_busy=action_busy),
            lambda: _select(
                status == 'tied',
                lambda: _tied_body(item, state=state, action_busy=action_busy),
                lambda: _failed_body(item),
            ),
        ),
    )
    return component


def _fork_group_card(item: Any, *, state: Any = ChatState) -> rx.Component:
    """Карточка группы ветвления: предложение или спекулятивный результат."""
    group_id = _get(item, 'group_id')
    kind = _get(item, 'kind')
    status = _get(item, 'status')
    created_at_iso = _get(item, 'created_at_iso')
    is_proposal = kind == 'proposal'
    in_progress = (status == 'running') | (status == 'adjudicating')
    action_busy = (state.fork_groups_busy_id != '') | (state.fork_groups_busy_branch_id != '')
    header: rx.Component = rx.hstack(
        rx.icon('split', size=ICONS.sm, color=TOKENS.accent_text, flex_shrink='0'),
        rx.text(
            _get(item, 'title'),
            font_size=TYPE.body_sm,
            weight='medium',
            color=TOKENS.text_primary,
            min_width='0',
            white_space='normal',
            overflow_wrap='anywhere',
        ),
        status_badge(
            _get(item, 'status_label'),
            _get(item, 'status_tone'),
            size='1',
            custom_attrs={'data-fork-status': status},
        ),
        rx.spacer(),
        rx.cond(
            created_at_iso != '',
            timestamp(
                created_at_iso,
                locale_var=state.locale,
                emphasis='muted',
                as_='span',
            ),
            rx.fragment(),
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
        min_width='0',
    )
    body: rx.Component = _select(
        is_proposal,
        lambda: _proposal_body(item, state=state, action_busy=action_busy),
        lambda: _speculative_body(item, state=state, action_busy=action_busy),
    )
    component: rx.Component = proposal_card(
        header,
        body,
        attrs={
            'data-fork-group': group_id,
            'data-fork-kind': kind,
            'data-fork-status': status,
        },
        spacing='2',
        flex_shrink='0',
        aria_busy=action_busy | in_progress,
        role='group',
        aria_label=t('chat.fork_group.card_aria'),
    )
    return component


def _fork_groups_waiting_row() -> rx.Component:
    """Компактная строка ограниченного ожидания post-terminal группы."""
    component: rx.Component = rx.hstack(
        rx.spinner(size='1'),
        rx.text(
            t('chat.fork_group.checking'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            white_space='normal',
            overflow_wrap='anywhere',
            min_width='0',
        ),
        spacing='2',
        align='center',
        width='100%',
        min_width='0',
        role='status',
        aria_busy=True,
        custom_attrs={'data-fork-waiting': 'true'},
    )
    return component


def _fork_busy_line(state: Any) -> rx.Component:
    """Общая подпись busy-действия: кнопки всех карточек в этот момент disabled."""
    action_busy = (state.fork_groups_busy_id != '') | (state.fork_groups_busy_branch_id != '')
    component: rx.Component = _select(
        action_busy,
        lambda: rx.text(
            t('chat.fork_group.deciding'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
            role='status',
            custom_attrs={'data-fork-busy': 'true'},
        ),
        rx.fragment,
    )
    return component


def _fork_groups_poll_trigger(state: Any = ChatState) -> rx.Component:
    """Скрытый опрос активных/ожидаемых групп: таймер только на видимой вкладке."""
    from src.ui_reflex.workspace.components.helpers import _visible_poll_trigger  # noqa: PLC0415 - разрыв цикла

    handler = state.poll_fork_groups if isinstance(state, type) else type(state).poll_fork_groups
    polling = state.fork_groups_polling
    if isinstance(polling, bool):
        if not polling:
            return rx.fragment()
        trigger: rx.Component = _visible_poll_trigger(
            handler,
            poll_id='fork-groups',
            interval_ms=FORK_GROUPS_WATCH_INTERVAL_MS,
        )
        return trigger
    component: rx.Component = rx.cond(
        polling,
        _visible_poll_trigger(
            handler,
            poll_id='fork-groups',
            interval_ms=FORK_GROUPS_WATCH_INTERVAL_MS,
        ),
        rx.fragment(),
    )
    return component


def _fork_groups_dock(state: Any = ChatState, *, embedded: bool = False) -> rx.Component:
    """Док карточек и ограниченного ожидания групп над композером."""
    waiting: rx.Component = _select(
        state.shows_fork_groups_waiting,
        _fork_groups_waiting_row,
        rx.fragment,
    )
    props: dict[str, Any] = {
        'spacing': '3',
        'width': '100%',
        'min_width': '0',
        'max_width': '100%',
        'custom_attrs': {'data-fork-groups': 'true'},
    }
    if not embedded:
        props.update(
            max_height=COMPONENTS.approvals_max_height,
            overflow_y='auto',
            overflow_x='hidden',
            padding_y=SPACE.gap_sm,
        )
    groups = state.fork_groups
    cards: rx.Component = (
        rx.fragment()
        if isinstance(groups, list) and not groups
        else rx.foreach(groups, lambda item: _fork_group_card(item, state=state))
    )
    component: rx.Component = rx.vstack(
        section_title(t('chat.fork_group.section')),
        _fork_busy_line(state),
        waiting,
        cards,
        _fork_groups_poll_trigger(state),
        **props,
    )
    return component
