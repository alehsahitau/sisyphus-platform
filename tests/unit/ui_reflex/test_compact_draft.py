"""Команда сжатия в композере не должна превращать вложение в самостоятельный запрос."""

import pytest

from src.ui_reflex.chat.compact_draft import hold_compact_draft
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n import resolve


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status', 'prompt', 'reason'),
    [
        ('idle', '/compact', 'pending'),
        ('idle', '/compact план', 'pending'),
        ('idle', '/compact ' + 'x' * 301, 'too_long'),
        ('running', '/compact план\nВопрос', 'busy'),
    ],
)
async def test_compact_keeps_visible_draft_before_ingesting_attachments(status: str, prompt: str, reason: str) -> None:
    state = _chat()
    state.status = status
    state.chat_attachments = [{'id': 'att_1', 'name': 'note.md', 'text': 'not a question'}]
    events = [event async for event in state.send({'prompt': prompt})]
    assert not events
    assert state.draft == (prompt if '\n' in prompt else prompt + '\n')
    assert state.notice == resolve(f'chat.compact_draft.{reason}', state.locale)
    assert state.chat_attachments[0]['name'] == 'note.md'


def test_compact_does_not_arm_a_hidden_followup_or_keep_previous_context() -> None:
    state = _chat()
    assert hold_compact_draft(state, '/compact intro')
    assert not hold_compact_draft(state, 'ordinary question')
    assert not hold_compact_draft(state, '/compact intro\nordinary question')
    view = state._view()
    view.context_snapshot = {'input_tokens': 512, 'context_window': 1024}
    state._sync(view)
    assert state.has_context_fill_percent
    assert state.context_fill_percent == 50
    state._reset_view()
    assert not state.has_context_inspector
    assert not state.context_usage_rows
