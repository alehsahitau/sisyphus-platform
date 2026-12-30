"""Тесты проекции инспектора контекста, `ContextInspectorState` и reload `ChatState`."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

from src.application.events import EventKind, RunStatus
from src.application.runs.compaction import CompactionOutcome
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.watch_state import restore_terminal_view
from src.ui_reflex.i18n.catalog import resolve
from src.ui_reflex.projection.context import format_context_inspector, format_token_count
from src.ui_reflex.workspace.components.inspector import _context_usage_block

_CYRILLIC_RE = re.compile(r'[А-Яа-яЁё]')


def _make_chat_state(locale: str = 'ru') -> Any:
    """Создать реальный экземпляр `ChatState` с минимальной инициализацией полей."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    state.locale = locale
    state._conversation_id = 'conv-a'
    state.reset_context_inspector()
    return state


def test_format_context_inspector_marks_unknown_never_zero_and_preserves_explicit_zero_cache() -> None:
    """Неизвестное окно и токены помечаются явно (`Неизвестно`/`Unknown`), явный `cache_read=0` виден как `0`."""
    view_ru = format_context_inspector(
        {
            'input_tokens': 12_345,
            'cache_read_tokens': 0,
            'provider': 'openai',
            'model': 'gpt-5',
        },
        locale='ru',
    )
    assert view_ru.has_panel is True
    assert view_ru.has_fill_percent is False
    values_ru = {row['label']: row['value'] for row in view_ru.rows}
    unknown_ru = resolve('chat.inspector.context_unknown', 'ru')
    assert values_ru[resolve('chat.inspector.context_label_tokens', 'ru')] == '12 345 ток.'
    assert values_ru[resolve('chat.inspector.context_label_window', 'ru')] == unknown_ru
    assert values_ru[resolve('chat.inspector.context_label_cache_read', 'ru')] == '0 ток.'
    assert values_ru[resolve('chat.inspector.context_label_model', 'ru')] == 'openai / gpt-5'

    view_en = format_context_inspector(
        {
            'context_window': 200_000,
            'provider': 'anthropic',
            'model': 'claude-sonnet-4',
        },
        locale='en',
    )
    unknown_en = resolve('chat.inspector.context_unknown', 'en')
    values_en = {row['label']: row['value'] for row in view_en.rows}
    assert values_en[resolve('chat.inspector.context_label_tokens', 'en')] == unknown_en
    assert values_en[resolve('chat.inspector.context_label_window', 'en')] == '200,000 tok'
    assert values_en[resolve('chat.inspector.context_label_cache_read', 'en')] == unknown_en
    assert format_token_count(128_000, locale='ru') == '128 000'
    assert format_token_count(128_000, locale='en') == '128,000'


def test_format_context_inspector_all_compaction_statuses_ru_and_en() -> None:
    """Все 5 статусов ручного `/compact` корректно проецируются в RU и EN."""
    for locale in ('ru', 'en'):
        for outcome in CompactionOutcome:
            view = format_context_inspector(
                {
                    'input_tokens': 25_000,
                    'context_window': 100_000,
                    'cache_read_tokens': 5_000,
                    'model': 'gpt-5',
                    'compaction': {
                        'status': outcome.value,
                        'messages_compacted': 7,
                        'focus_applied': outcome is CompactionOutcome.COMPACTED,
                    },
                },
                locale=locale,
            )
            assert view.has_panel is True
            assert view.has_fill_percent is True
            assert view.fill_percent == 25
            assert view.has_compaction_status is True
            assert view.compaction_status == outcome.value
            assert view.compaction_text
            if outcome is CompactionOutcome.COMPACTED:
                assert '7' in view.compaction_text

    assert format_context_inspector(None).has_panel is False
    assert format_context_inspector({}).has_panel is False


def test_reload_restore_terminal_view_restores_and_isolates_owner_a_and_b_on_real_chat_state() -> None:
    """Реальный `ChatState` восстанавливает снимок после reload через `restore_terminal_view` и изолирует A/B."""
    state_a = _make_chat_state(locale='ru')
    terminal_a = SimpleNamespace(
        run=SimpleNamespace(
            run_id='run-owner-a',
            status=RunStatus.COMPLETED,
            error_code='',
            error_message='',
        ),
        event=SimpleNamespace(
            kind=EventKind.RUN_TERMINAL,
            payload={
                'status': RunStatus.COMPLETED.value,
                'usage': {'input_tokens': 90_000, 'output_tokens': 1_500, 'total_tokens': 91_500},
                'context': {
                    'input_tokens': 18_000,
                    'context_window': 200_000,
                    'cache_read_tokens': 6_000,
                    'provider': 'openai',
                    'model': 'gpt-5',
                    'compaction': {
                        'status': 'compacted',
                        'messages_compacted': 9,
                        'focus_applied': True,
                    },
                },
            },
        ),
    )

    restore_terminal_view(state_a, terminal_a)
    assert state_a.has_context_inspector is True
    assert state_a.has_context_fill_percent is True
    assert state_a.context_fill_percent == 9
    assert state_a.has_context_compaction_status is True
    assert state_a.context_compaction_status == 'compacted'
    assert '9' in state_a.context_compaction_text
    # В строках показана последняя оценка 18 000, а не суммарный расход 90 000.
    joined_a = ' '.join(row['value'] for row in state_a.context_usage_rows)
    assert '18 000' in joined_a
    assert '90 000' not in joined_a

    # Отдельный владелец / разговор B не видит снимок A и корректно очищается при reload без context.
    state_b = _make_chat_state(locale='en')
    assert state_b.has_context_inspector is False
    assert state_b.context_usage_rows == []

    terminal_no_context = SimpleNamespace(
        run=SimpleNamespace(
            run_id='run-owner-a-2',
            status=RunStatus.FAILED,
            error_code='timeout',
            error_message='',
        ),
        event=SimpleNamespace(kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.FAILED.value}),
    )
    restore_terminal_view(state_a, terminal_no_context)
    assert state_a.has_context_inspector is False
    assert state_a.context_usage_rows == []
    assert state_a.has_context_compaction_status is False


def test_context_usage_block_renders_without_hardcoded_cyrillic() -> None:
    """Компонент `_context_usage_block` компилируется с `ChatState` без хардкодной кириллицы."""
    rendered = str(_context_usage_block().render())
    assert 'data-context-usage' in rendered
    assert 'data-context-fill-bar' in rendered
    assert 'data-context-compaction' in rendered
    assert not _CYRILLIC_RE.search(rendered)
