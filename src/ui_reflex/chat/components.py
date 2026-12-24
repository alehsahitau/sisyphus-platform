"""Компоненты Reflex-чата: фасад секций ленты, HITL, истории, панели и поддержки.

Публичные и прежние импортируемые имена сохранены; секции живут в
`components_<раздел>.py`, не импортируют фасад и принимают состояние параметрами.
"""

from __future__ import annotations

from src.ui_reflex.chat.components_activity import (
    _ACTIVITY_OPEN_DEFAULT,
    _activity_announcer,
    _activity_based_on,
    _activity_details,
    _activity_icon,
    _activity_item,
    _activity_row,
    _live_run_row,
    _steps_group,
    _steps_group_style,
    _subagent_badge,
    _terminal_status_row,
    subagent_card,
)
from src.ui_reflex.chat.components_approvals import (
    _approval_card,
    _approval_receipt,
    _approvals_dock,
)
from src.ui_reflex.chat.components_history import (
    _conversation_item,
    _history_drawer,
    _history_list,
    _history_sidebar,
)
from src.ui_reflex.chat.components_messages import (
    _card_markdown,
    _copy_button,
    _feedback_button,
    _feedback_row,
    _message_bubble,
    _reasoning_block,
    _with_reasoning,
)
from src.ui_reflex.chat.components_panel import (
    _STATUS_DOT_COLORS,
    _STATUS_KEYS,
    _TONE_DOT_COLORS,
    _chat_panel,
    _connection_badge,
    _inspector_panel,
    _panel_header,
    _panel_notice,
    _scroll_to_bottom_button,
    _share_link_row,
    _share_notice,
    _status_badge,
    _timeline_item,
    _transcript,
    _welcome_area,
    _welcome_stage,
    chat_view,
)
from src.ui_reflex.chat.components_support import (
    support_launcher,
    support_widget,
)
from src.ui_reflex.chat.composer import _submit_slot

__all__ = [
    '_ACTIVITY_OPEN_DEFAULT',
    '_STATUS_DOT_COLORS',
    '_STATUS_KEYS',
    '_TONE_DOT_COLORS',
    '_activity_announcer',
    '_activity_based_on',
    '_activity_details',
    '_activity_icon',
    '_activity_item',
    '_activity_row',
    '_approval_card',
    '_approval_receipt',
    '_approvals_dock',
    '_card_markdown',
    '_chat_panel',
    '_connection_badge',
    '_conversation_item',
    '_copy_button',
    '_feedback_button',
    '_feedback_row',
    '_history_drawer',
    '_history_list',
    '_history_sidebar',
    '_inspector_panel',
    '_live_run_row',
    '_message_bubble',
    '_panel_header',
    '_panel_notice',
    '_reasoning_block',
    '_scroll_to_bottom_button',
    '_share_link_row',
    '_share_notice',
    '_status_badge',
    '_steps_group',
    '_steps_group_style',
    '_subagent_badge',
    '_submit_slot',
    '_terminal_status_row',
    '_timeline_item',
    '_transcript',
    '_welcome_area',
    '_welcome_stage',
    '_with_reasoning',
    'chat_view',
    'subagent_card',
    'support_launcher',
    'support_widget',
]
