"""Оговорка к ответу: тексты приходят из каталога и уважают локаль.

Функция публичная: её использует и серверная проекция для `locale=en`, и
автономный клиент, поэтому hard-coded русские строки здесь недопустимы.
"""

from __future__ import annotations

import pytest

from src.application.events import EventKind
from src.application.tool_events import TOOL_AFFECTS, answer_caveat
from src.ui_reflex.i18n import resolve
from src.ui_reflex.projection.chat import ChatView

_AFFECT_CODES = tuple(sorted({*TOOL_AFFECTS.values(), 'external_service'}))


@pytest.mark.parametrize('locale', ['ru', 'en'])
def test_answer_caveat_has_text_for_every_affect(locale: str) -> None:
    """Каждая проверка имеет подпись в обеих локалях, без базового fallback."""
    for code in _AFFECT_CODES:
        text = answer_caveat([('error', code)], locale=locale)
        assert text == resolve('chat.caveat.error_affect', locale, affect=resolve(f'chat.affect.{code}', locale))


def test_answer_caveat_ru_matches_catalog_text() -> None:
    """Русский текст совпадает с каталогом (и с прежней формулировкой)."""
    assert answer_caveat([('error', 'memory')], locale='ru') == 'Не удалось проверить: память.'
    assert answer_caveat([('unknown', 'memory')], locale='ru') == 'Не удалось подтвердить: память.'
    assert answer_caveat([('unknown', '')], locale='ru') == 'Не удалось подтвердить результат действия.'
    assert answer_caveat([('error', '')], locale='ru') == 'Часть проверок не выполнена из-за сбоя инструмента.'


def test_answer_caveat_en_is_not_russian() -> None:
    """Для `locale=en` оговорка не остаётся русской."""
    text = answer_caveat([('error', 'memory')], locale='en')

    assert text == 'Could not verify: memory.'
    assert 'Не удалось' not in text


def test_answer_caveat_unknown_affect_falls_back_to_catalog() -> None:
    """Неизвестная проверка называется обобщённо, но на языке интерфейса."""
    assert answer_caveat([('error', 'mystery')], locale='ru') == 'Не удалось проверить: часть данных.'
    assert answer_caveat([('error', 'mystery')], locale='en') == 'Could not verify: part of the data.'


def test_answer_caveat_empty_when_all_checks_done() -> None:
    """Выполненные проверки оговорки не дают."""
    assert answer_caveat([('ok', 'memory')], locale='en') == ''


def test_chat_view_answer_caveat_follows_locale() -> None:
    """Редуктор передаёт свою локаль в оговорку."""
    view = ChatView(locale='en')
    view.start_turn('hello', run_id='r-1')
    view.apply(
        seq=0,
        kind=EventKind.TOOL_START,
        payload={
            'call_id': 'c1',
            'tool': 'search_memory',
            'scope': 'root',
            'attempt': 1,
            'affects': 'memory',
            'server_label': '',
        },
    )
    view.apply(
        seq=1,
        kind=EventKind.TOOL_ERROR,
        payload={
            'call_id': 'c1',
            'tool': 'search_memory',
            'scope': 'root',
            'attempt': 1,
            'outcome': 'error',
            'duration_ms': 10,
            'error_code': 'timeout',
            'retry': 'none',
            'affects': 'memory',
            'server_label': '',
        },
    )

    assert view.answer_caveat == 'Could not verify: memory.'
