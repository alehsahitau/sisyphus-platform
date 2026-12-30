"""Контракты проекции и состояния чата: единые карты статусов и полнота полей."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import textwrap
from typing import Any

import src.ui_reflex.chat.conversation as conversation_module
from src.application.events import TERMINAL_RUN_STATUSES, RunStatus
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.application.runs.queue import QUEUEABLE_RUN_STATUSES
from src.ui_reflex.chat.components import _STATUS_KEYS
from src.ui_reflex.chat.conversation import _QUEUEABLE_STATUS_VALUES, ConversationCore
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.chat.wire import SCALAR_FIELDS
from src.ui_reflex.projection import RUN_STATUS_KEYS, STOP_STATUSES, ChatView
from src.ui_reflex.projection.status import _RUN_STATUS_KEYS

_ROW: dict[str, Any] = {
    'row_id': 'c1',
    'run_id': 'r1',
    'tool': 'search_memory',
    'kind': 'generic',
    'label': 'Ищу в памяти',
    'status': 'running',
    'status_label': 'выполняется',
    'detail': '',
    'duration': '',
    'duration_ms': '0',
    'attempts': '1',
    'attempts_label': '',
    'scope': 'root',
    'is_subagent': '0',
    'subagent': '',
    'card_status': '',
    'card_status_label': '',
    'content': '',
    'reasoning': '',
    'reasoning_collapsed': '0',
    'is_problem': '0',
    'affects': 'memory',
    'server_label': '',
    'args_preview': '',
    'result_preview': '',
    'args_truncated': '0',
    'result_truncated': '0',
    'preview_format': 'text',
    'preview_kind': 'none',
    'preview_title': '',
    'preview_subtitle': '',
    'preview_quote': '',
    'preview_source': '',
    'preview_items': [],
    'preview_truncated': '0',
    'preview_line': '',
    'preview_version': '',
    'has_details': '0',
    'show_affects': '0',
    'subagent_kind': '',
}


def _chat() -> ChatState:
    """Свежее состояние чата без инициализации substate'ов."""
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


def _filled_view() -> ChatView:
    """Проекция с непустым отличимым значением в каждом поле."""
    fields = {field.name for field in dataclasses.fields(ChatView)} - {'logger'}
    archived = {
        'kind': 'steps',
        'run_id': 'r0',
        'summary': 'Готово',
        'summary_short': 'Готово',
        'severity': 'ok',
        'hidden_label': '',
        'active': '0',
        'reasoning': 'думал',
        'single': '1',
        'summary_kind': 'generic',
        'has_details': '0',
        'sample_label': '',
        'problems_note': '',
        'rows': [{**_ROW, 'row_id': 'c0', 'run_id': 'r0', 'status': 'ok'}],
    }
    values: dict[str, Any] = {
        'context_snapshot': {'input_tokens': 128, 'context_window': 1024, 'cache_read_tokens': 0},
        'messages': [{'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'r1', 'rating': '1'}],
        'approvals': [{'proposal_id': 'p1', 'kind': 'support_issue'}],
        'todos': [{'content': 'шаг', 'status': 'pending'}],
        'receipts': [
            {
                'receipt_id': 'r1:p1',
                'run_id': 'r1',
                'agent_id': 'a',
                'approved': '0',
                'rejected': '1',
                'proposal_ids': 'p1',
            },
        ],
        'decision_notes': {'p1': {'comment': 'не подтверждено'}},
        'status': RunStatus.RUNNING.value,
        'notice': 'заметка',
        'notice_kind': 'success',
        'cursor': 7,
        'run_id': 'r1',
        'assistant_index': 0,
        'locale': 'ru',
        'activity': [dict(_ROW)],
        'activity_summary': 'сводка',
        'activity_summary_short': 'кратко',
        'activity_severity': 'running',
        'activity_announce': 'объявлено',
        'activity_hidden_count': 2,
        'answer_caveat': 'оговорка',
        '_activity_rows': [dict(_ROW)],
        '_activity_calls': {
            'c1': {'tool': 'search_memory', 'attempt': 1, 'affects': 'memory', 'server_label': '', 'started': 1.0},
        },
        '_archived_groups': [archived],
    }
    assert set(values) == fields
    # Arrange: run_id совпадает с активным, поэтому ответ потоковый и лента
    # проверяет вынос текста/рассуждений в скаляры.
    return ChatView(**values)


def test_run_status_keys_have_single_source_and_cover_catalog() -> None:
    """Карта подписей одна для проекции и компонентов и покрывает `RunStatus`."""
    assert _STATUS_KEYS is RUN_STATUS_KEYS
    assert _RUN_STATUS_KEYS is RUN_STATUS_KEYS
    assert set(RUN_STATUS_KEYS) == {'idle'} | {status.value for status in RunStatus}


def test_ui_status_sets_reuse_application_sets() -> None:
    """Наборы busy/stop/queueable выводятся из прикладных множеств статусов."""
    assert frozenset(status.value for status in ACTIVE_RUN_STATUSES) == BUSY_STATUSES
    assert (
        frozenset(status.value for status in TERMINAL_RUN_STATUSES) | {RunStatus.AWAITING_DECISION.value}
        == STOP_STATUSES
    )
    assert frozenset(status.value for status in QUEUEABLE_RUN_STATUSES) == _QUEUEABLE_STATUS_VALUES


def test_view_builder_covers_every_chat_view_field() -> None:
    """`_view` передаёт все поля `ChatView`: новое поле нельзя забыть молча."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(ConversationCore._view)))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'ChatView'
    ]

    assert len(calls) == 1
    passed = {keyword.arg for keyword in calls[0].keywords}
    expected = {field.name for field in dataclasses.fields(ChatView)}
    assert passed == expected


def test_sync_roundtrips_every_chat_view_field() -> None:
    """`_sync` публикует каждое поле проекции, а `_view` собирает его обратно."""
    state = _chat()
    state.locale = 'ru'
    view = _filled_view()

    state._sync(view)
    resynced = state._view()

    for field in dataclasses.fields(ChatView):
        if field.name == 'logger':
            continue
        assert getattr(resynced, field.name) == getattr(view, field.name), field.name


def test_scalar_fields_exist_on_chat_view() -> None:
    """Список скаляров wire-публикации не расходится с проекцией."""
    names = {field.name for field in dataclasses.fields(ChatView)}
    assert set(SCALAR_FIELDS) <= names


def test_conversation_module_exposes_ui_sets() -> None:
    """ConversationCore реэкспортирует тот же набор busy-статусов."""
    assert conversation_module.BUSY_STATUSES is BUSY_STATUSES


def test_rewrite_state_is_json_primitives_and_only_main_chat_supports_it() -> None:
    """Rewrite хранит только JSON-примитивы; поддержка его не предлагает."""
    assert ChatState.supports_rewrite() is True
    assert SupportChatState.supports_rewrite() is False
    state = _chat()
    for name in (
        'rewrite_open',
        'rewrite_target_run_id',
        'rewrite_source_text',
        'rewrite_draft',
        'rewrite_error',
        'rewrite_submitting',
        '_rewrite_pending_key',
    ):
        value = getattr(state, name)
        assert isinstance(value, (str, bool)), (name, type(value))
