"""Видимая директива сжатия: никаких скрытых флагов следующего хода."""

from typing import Any

from src.application.runs.compaction import parse_compact_prompt
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.i18n import resolve


def hold_compact_draft(state: Any, prompt: str) -> bool:
    """Оставить команду в поле ввода до отдельного безопасного хода с вопросом."""
    parsed = parse_compact_prompt(prompt)
    if not parsed.is_compact:
        return False
    if not state.supports_composer_context() or state.status in BUSY_STATUSES or state.has_fork_draft:
        reason = 'chat.compact_draft.busy'
    elif parsed.focus_truncated:
        reason = 'chat.compact_draft.too_long'
    elif parsed.standalone:
        reason = 'chat.compact_draft.pending'
    else:
        return False
    state.set_draft(prompt + ('\n' if parsed.standalone else ''))
    state._notify(resolve(reason, state.locale), 'info')
    return True
