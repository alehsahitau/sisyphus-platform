"""Контрактные тесты `/compact [focus]` и снимка окна контекста (`ContextSnapshot`)."""

from __future__ import annotations

import pytest

from src.application.runs.compaction import (
    MAX_COMPACTION_FOCUS_CHARS,
    CompactionOutcome,
    CompactionResult,
    ContextSnapshot,
    format_compact_prompt,
    normalize_compaction_focus,
    parse_compact_prompt,
)


def test_parse_compact_prompt_ignores_regular_text_and_similar_commands() -> None:
    """Обычный текст и команды вроде `/compact_all` не считаются `/compact`."""
    for raw in ('Привет', '/compact_all\nтест', '  text /compact focus', ''):
        parsed = parse_compact_prompt(raw)
        assert parsed.is_compact is False
        assert parsed.standalone is False
        assert parsed.focus is None
        assert parsed.body == raw


def test_parse_compact_prompt_standalone_variants() -> None:
    """Одиночный `/compact [focus]` без тела хода помечается как `standalone=True`."""
    bare = parse_compact_prompt('/compact')
    assert bare.is_compact is True
    assert bare.standalone is True
    assert bare.focus is None
    assert bare.body == ''

    focused = parse_compact_prompt('  /COMPACT   оставь   метрики\tи  дедлайны  ')
    assert focused.is_compact is True
    assert focused.standalone is True
    assert focused.focus == 'оставь метрики и дедлайны'
    assert focused.body == ''

    blank_tail = parse_compact_prompt('/compact фокус\n   \n\t ')
    assert blank_tail.is_compact is True
    assert blank_tail.standalone is True
    assert blank_tail.focus == 'фокус'
    assert blank_tail.body == ''


def test_parse_and_format_compact_prompt_roundtrip_multiline() -> None:
    """Проволочный формат `'/compact [focus]\\n<body...>'` сохраняет многострочное тело."""
    wire = format_compact_prompt('Строка 1\n\nСтрока 2', focus='сохрани требования к Python')
    assert wire == '/compact сохрани требования к Python\nСтрока 1\n\nСтрока 2'

    parsed = parse_compact_prompt(wire)
    assert parsed.is_compact is True
    assert parsed.standalone is False
    assert parsed.focus == 'сохрани требования к Python'
    assert parsed.body == 'Строка 1\n\nСтрока 2'

    without_focus = format_compact_prompt('Просто вопрос')
    assert without_focus == '/compact\nПросто вопрос'
    parsed_no_focus = parse_compact_prompt(without_focus)
    assert parsed_no_focus.is_compact is True
    assert parsed_no_focus.standalone is False
    assert parsed_no_focus.focus is None
    assert parsed_no_focus.body == 'Просто вопрос'


def test_normalize_compaction_focus_strips_controls_and_caps_length() -> None:
    """Управляющие символы удаляются, а длина фокуса ограничена 300 символами."""
    dirty = '  фокус\x00\x07с\tуправляющими\nсимволами  '
    assert normalize_compaction_focus(dirty) == ('фокус с управляющими символами', False)
    assert normalize_compaction_focus('   \n\t  ') == (None, False)

    oversized = 'x' * (MAX_COMPACTION_FOCUS_CHARS + 50)
    normalized, truncated = normalize_compaction_focus(oversized)
    assert truncated is True
    assert normalized == 'x' * MAX_COMPACTION_FOCUS_CHARS


def test_format_compact_prompt_rejects_empty_body() -> None:
    """Нельзя собрать директиву для хода без пользовательского тела."""
    with pytest.raises(ValueError, match='/compact'):
        format_compact_prompt('   \n  ', focus='фокус')


def test_context_snapshot_unknown_is_never_coerced_to_zero_while_explicit_zero_cache_survives() -> None:
    """`None` остаётся `None` (неизвестно), а явный `cache_read_tokens=0` сохраняется."""
    snap = ContextSnapshot(
        input_tokens=12_500,
        context_window=None,
        cache_read_tokens=0,
        provider='openai',
        model='gpt-5',
        compaction=CompactionResult(
            status=CompactionOutcome.COMPACTED,
            messages_compacted=8,
            focus_applied=True,
        ),
    )
    assert snap.fill_percent() is None
    payload = snap.to_payload()
    assert payload == {
        'input_tokens': 12_500,
        'context_window': None,
        'cache_read_tokens': 0,
        'provider': 'openai',
        'model': 'gpt-5',
        'compaction': {
            'status': 'compacted',
            'messages_compacted': 8,
            'focus_applied': True,
        },
    }
    # Текст фокуса не входит в payload события.
    assert 'focus' not in payload['compaction']

    restored = ContextSnapshot.from_payload(payload)
    assert restored == snap
    assert restored is not None
    assert restored.context_window is None
    assert restored.cache_read_tokens == 0


def test_context_snapshot_fill_percent_and_empty_payload_degradation() -> None:
    """Процент заполнения считается корректно, а битые/пустые payload безопасно игнорируются."""
    snap = ContextSnapshot(input_tokens=50_000, context_window=200_000)
    assert snap.fill_percent() == 25

    overflow = ContextSnapshot(input_tokens=250_000, context_window=200_000)
    assert overflow.fill_percent() == 100

    assert ContextSnapshot.from_payload(None) is None
    assert ContextSnapshot.from_payload({}) is None
    assert ContextSnapshot.from_payload({'input_tokens': -5, 'context_window': 0, 'cache_read_tokens': True}) is None

    # Неизвестный статус compaction игнорируется, но остальные поля снимка сохраняются.
    partial = ContextSnapshot.from_payload(
        {'input_tokens': 1024, 'compaction': {'status': 'unknown_status', 'messages_compacted': 3}}
    )
    assert partial is not None
    assert partial.input_tokens == 1024
    assert partial.compaction is None
