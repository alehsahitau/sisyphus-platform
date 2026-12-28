# ty: ignore[unknown-argument]
"""W6: чипы citations и Evidence Drawer в UI без утечки деталей источника."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
import typing
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.citations import CitationDetailView
from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat import citation_state as citation_module
from src.ui_reflex.chat.citation_state import CitationDrawerMixin
from src.ui_reflex.chat.components import _chat_panel
from src.ui_reflex.chat.components_citations import citation_drawer
from src.ui_reflex.chat.components_messages import _message_bubble
from src.ui_reflex.chat.components_support import support_widget
from src.ui_reflex.chat.share_components import shared_page
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.chat.wire import normalize_timeline_citations, sync_wire_timeline
from src.ui_reflex.design.layout import LAYERS
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.projection import ChatView

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_ROOT = Path(__file__).resolve().parents[3]
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')
_CITATION = {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3', 'status': 'confirmed'}


def _markup(component: Any) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _nodes(node: Any) -> list[dict[str, Any]]:
    """Все узлы дерева рендера для структурных проверок."""
    found: list[dict[str, Any]] = []

    def walk(current: Any) -> None:
        if isinstance(current, dict):
            if 'name' in current:
                found.append(current)
            for value in current.values():
                walk(value)
        elif isinstance(current, (list, tuple)):
            for value in current:
                walk(value)

    walk(node)
    return found


def _detail(status: str, **overrides: Any) -> CitationDetailView:
    values: dict[str, Any] = {
        'kind': 'memory',
        'ref': 'memory:MEMORY.md@rev3',
        'status': status,
        'label': 'MEMORY.md',
        'excerpt': 'Фрагмент памяти.',
        'truncated': False,
    }
    values.update(overrides)
    return CitationDetailView(**values)


class _DetailQuery:
    """Fake `GetCitationDetailQuery` с записью вызовов и сценарием ответов."""

    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, str]] = []

    async def execute(self, *, user_id: str, kind: str, ref: str) -> Any:
        self.calls.append({'user_id': user_id, 'kind': kind, 'ref': ref})
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(user_id=user_id, kind=kind, ref=ref)
            if hasattr(item, '__await__'):
                item = await item
        return item


def _wire(monkeypatch: pytest.MonkeyPatch, query: Any, *, user_id: str | None = 'usr_1') -> SimpleNamespace:
    """Подменить контейнер и principal для состояния чата."""
    container = SimpleNamespace(get_citation_detail_query=query)
    monkeypatch.setattr(citation_module, 'get_app_container', lambda: container)

    async def _principal(_self: Any) -> str | None:
        return user_id

    monkeypatch.setattr(ChatState, '_principal', _principal)
    return container


def _state() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


async def _drain(stream: AsyncIterator[Any]) -> list[Any]:
    return [frame async for frame in stream]


def test_citation_chips_render_only_for_assistant_with_citations_and_handler() -> None:
    """Чипы источников строятся только у ответа ассистента и только с обработчиком."""
    item = {'role': 'assistant', 'text': 'Ответ', 'citations': [_CITATION]}

    with_handler = _markup(message_bubble(item, citation_open=ChatState.open_citation))
    without_citations = _markup(
        message_bubble({'role': 'assistant', 'text': 'Ответ'}, citation_open=ChatState.open_citation)
    )
    user_with_citations = _markup(
        message_bubble(
            {'role': 'user', 'text': 'Вопрос', 'citations': [_CITATION]}, citation_open=ChatState.open_citation
        )
    )
    share_like = _markup(message_bubble(item))
    invalid = _markup(
        message_bubble(
            {'role': 'assistant', 'text': 'Ответ', 'citations': ['garbage']}, citation_open=ChatState.open_citation
        )
    )

    assert '"data-citation-chip":"true"' in with_handler
    assert '"data-citation-kind":"memory"' in with_handler
    assert '"data-citation-ref":"memory:MEMORY.md@rev3"' in with_handler
    assert '"data-citation-status":"confirmed"' in with_handler
    assert 'chat.citation.kind.memory' in with_handler
    assert 'chat.citation.short.confirmed' in with_handler
    assert 'chat.citation.chip_aria' in with_handler
    assert 'data-citation-chips' in with_handler
    assert 'data-citation-chip' not in without_citations
    assert 'data-citation-chip' not in user_with_citations
    assert 'data-citation-chip' not in share_like
    assert 'data-citation-chip' not in invalid


def test_share_page_does_not_mount_citation_drawer_or_chips() -> None:
    """Share-режим не монтирует Evidence Drawer и не строит чипы citations."""
    rendered = _markup(shared_page())
    source = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'share_components.py').read_text(encoding='utf-8')

    assert 'data-citation-drawer' not in rendered
    assert 'data-citation-chip' not in rendered
    assert 'citation_drawer' not in source
    assert 'CitationDrawerMixin' not in source


def test_each_surface_mounts_one_drawer_with_its_own_state() -> None:
    """Основной чат и поддержка имеют по одной шторке на своё состояние."""
    main = _markup(_chat_panel())
    support = _markup(support_widget())

    assert main.count('"data-citation-drawer":"true"') == 1
    assert '"data-citation-surface":"main"' in main
    assert support.count('"data-citation-drawer":"true"') == 1
    assert '"data-citation-surface":"support"' in support
    assert 'support_chat_state' in support

    item = {'role': 'assistant', 'text': 'Ответ', 'citations': [_CITATION]}
    support_chip = _markup(_message_bubble(item, state=SupportChatState))
    assert 'data-citation-chip' in support_chip
    assert 'support_chat_state.open_citation' in support_chip


def test_drawer_markup_is_accessible_controlled_and_plain_text() -> None:
    """Шторка управляемая, справа, с aria, состояниями и excerpt только текстом."""
    rendered = _markup(citation_drawer(ChatState, surface='main'))
    source = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'components_citations.py').read_text(encoding='utf-8')
    tree = citation_drawer(ChatState, surface='main').render()
    excerpt_nodes = [
        node for node in _nodes(tree) if any('"data-citation-excerpt"' in str(prop) for prop in node.get('props', ()))
    ]

    assert any(node['name'] == 'VaulDrawer.Root' for node in _nodes(tree))
    assert 'direction:"right"' in rendered
    assert 'set_citation_drawer_open' in rendered
    assert 'chat.citation.drawer_title' in rendered
    assert 'chat.citation.close' in rendered
    assert 'chat.citation.loading' in rendered
    assert 'chat.citation.retry' in rendered
    assert 'chat.citation.truncated' in rendered
    assert 'chat.citation.disclaimer' in rendered
    assert '"data-citation-drawer":"true"' in rendered
    assert '"data-citation-close":"true"' in rendered
    assert '"data-citation-disclaimer":"true"' in rendered
    assert '"data-citation-loading":"true"' in rendered
    assert '"data-citation-error":"true"' in rendered
    assert '"data-citation-retry":"true"' in rendered
    assert '"data-citation-excerpt":"true"' in rendered
    assert '"data-citation-truncated":"true"' in rendered
    assert '"data-citation-status"' in rendered
    assert f'"zIndex":{LAYERS.drawer}' in rendered or str(LAYERS.drawer) in rendered
    assert len(excerpt_nodes) == 1
    assert excerpt_nodes[0]['name'] == 'RadixThemesText'
    for forbidden in ('rx.html', 'rx.markdown', 'dangerously_use_inner_html', 'dangerouslySetInnerHTML', 'inner_html'):
        assert forbidden not in source


async def test_citation_state_loading_then_confirmed_detail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие сначала публикует loading, затем применяет owner-scoped detail."""
    # Arrange
    query = _DetailQuery(_detail('confirmed', label='MEMORY.md', excerpt='Текст', truncated=True))
    _wire(monkeypatch, query)
    state = _state()

    # Act: первый кадр — загрузка до ответа запроса.
    stream = state.open_citation('memory', 'memory:MEMORY.md@rev3')
    first = await anext(stream)

    # Assert
    assert first is None
    assert state.citation_drawer_open is True
    assert state.citation_loading is True
    assert state.citation_kind == 'memory'
    assert state.citation_ref == 'memory:MEMORY.md@rev3'
    assert state.citation_status == ''
    assert state.citation_excerpt == ''
    assert query.calls == []

    # Act: остальные кадры — запрос и результат.
    await _drain(stream)

    # Assert
    assert query.calls == [{'user_id': 'usr_1', 'kind': 'memory', 'ref': 'memory:MEMORY.md@rev3'}]
    assert state.citation_loading is False
    assert state.citation_status == 'confirmed'
    assert state.citation_label == 'MEMORY.md'
    assert state.citation_excerpt == 'Текст'
    assert state.citation_truncated is True
    assert state.citation_error == ''


@pytest.mark.parametrize(
    ('status', 'detail_overrides', 'expected_status', 'expected_label', 'expected_excerpt', 'expected_truncated'),
    [
        (
            'confirmed',
            {'excerpt': 'Новый текст', 'truncated': True},
            'confirmed',
            'MEMORY.md',
            'Новый текст',
            True,
        ),
        ('changed', {'excerpt': 'НОВЫЙ ТЕКСТ', 'truncated': True}, 'changed', 'MEMORY.md', '', False),
        (
            'unavailable',
            {'label': 'Чужой заголовок', 'excerpt': 'ЧУЖОЙ ТЕКСТ', 'truncated': True},
            'unavailable',
            '',
            '',
            False,
        ),
        ('unknown', {'label': 'Неизвестно', 'excerpt': 'ТЕКСТ', 'truncated': True}, 'unavailable', '', '', False),
    ],
)
async def test_citation_state_maps_statuses_and_hides_stale_excerpt(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    detail_overrides: dict[str, Any],
    expected_status: str,
    expected_label: str,
    expected_excerpt: str,
    expected_truncated: bool,
) -> None:
    """changed/unavailable/неизвестный статус не показывают новый текст как цитату."""
    query = _DetailQuery(_detail(status, **detail_overrides))
    _wire(monkeypatch, query)
    state = _state()

    await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))

    assert state.citation_status == expected_status
    assert state.citation_label == expected_label
    assert state.citation_excerpt == expected_excerpt
    assert state.citation_truncated is expected_truncated
    assert state.citation_loading is False
    assert state.citation_error == ''


async def test_citation_error_then_retry_succeeds_and_logs_without_ref_or_excerpt(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка загрузки честна и повторяема; лог несёт только kind и error_type."""
    # Arrange
    query = _DetailQuery(RuntimeError('db down'), _detail('confirmed', excerpt='Секретный фрагмент'))
    _wire(monkeypatch, query)
    state = _state()

    # Act: первая попытка падает.
    with caplog.at_level(logging.WARNING):
        await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))

    # Assert: ошибка видна, excerpt пуст, лог без ref/excerpt.
    assert state.citation_drawer_open is True
    assert state.citation_loading is False
    assert state.citation_status == ''
    assert state.citation_excerpt == ''
    assert state.citation_label == ''
    assert state.citation_error != ''
    assert query.calls
    assert query.calls[0]['ref'] == 'memory:MEMORY.md@rev3'
    records = [record for record in caplog.records if 'детали источника не прочитаны' in record.getMessage()]
    assert len(records) == 1
    record = records[0]
    assert getattr(record, 'kind', None) == 'memory'
    assert getattr(record, 'error_type', None) == 'RuntimeError'
    assert 'memory:MEMORY.md@rev3' not in caplog.text
    assert 'Секретный фрагмент' not in caplog.text
    assert 'memory:MEMORY.md@rev3' not in json.dumps(record.__dict__, ensure_ascii=False, default=str)

    # Act: повтор показывает loading и затем подтверждённый detail.
    retry_stream = state.retry_citation()
    first = await anext(retry_stream)

    # Assert
    assert first is None
    assert state.citation_loading is True
    assert state.citation_error == ''
    assert state.citation_status == ''
    await _drain(retry_stream)
    assert len(query.calls) == 2
    assert state.citation_status == 'confirmed'
    assert state.citation_excerpt == 'Секретный фрагмент'
    assert state.citation_error == ''


async def test_citation_close_and_reset_clear_transient_detail_and_return_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Закрытие/сброс очищают excerpt и возвращают фокус на исходный чип."""
    query = _DetailQuery(_detail('confirmed', excerpt='Фрагмент', truncated=True))
    _wire(monkeypatch, query)
    state = _state()
    await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))
    assert state.citation_excerpt == 'Фрагмент'

    closed = state.close_citation_drawer()

    assert state.citation_drawer_open is False
    assert state.citation_loading is False
    assert state.citation_kind == ''
    assert state.citation_ref == ''
    assert state.citation_status == ''
    assert state.citation_label == ''
    assert state.citation_excerpt == ''
    assert state.citation_truncated is False
    assert state.citation_error == ''
    assert 'data-citation-chip' in str(getattr(closed, 'args', closed))
    assert 'memory:MEMORY.md@rev3' in str(getattr(closed, 'args', closed))

    # Повторное открытие Radix без выбранного источника не открывает пустую шторку.
    state.set_citation_drawer_open(True)
    assert state.citation_drawer_open is False

    await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))
    assert state.citation_excerpt == 'Фрагмент'
    state.reset_citation_drawer()
    assert state.citation_drawer_open is False
    assert state.citation_excerpt == ''
    assert state.citation_ref == ''


async def test_conversation_and_auth_reset_clear_open_citation_drawer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Смена разговора и пользователя закрывают шторку и забывают excerpt."""
    query = _DetailQuery(_detail('confirmed', excerpt='Фрагмент'))
    _wire(monkeypatch, query)
    state = _state()
    await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))
    assert state.citation_excerpt == 'Фрагмент'
    state._reset_view()
    assert state.citation_drawer_open is False
    assert state.citation_excerpt == ''
    assert state.citation_ref == ''

    await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))
    state._reset_after_auth()
    assert state.citation_drawer_open is False
    assert state.citation_excerpt == ''
    assert state.citation_kind == ''


async def test_citation_stale_sequence_ignores_late_result_after_close_and_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Поздний ответ прошлого запроса не затирает закрытую или новую шторку."""
    # Arrange: первый запрос висит до явного сигнала.
    started = asyncio.Event()
    release = asyncio.Event()
    first_ref = 'memory:notes/first.md@rev3'
    second_ref = 'memory:notes/second.md@rev3'

    async def _slow(*, user_id: str, kind: str, ref: str) -> CitationDetailView:
        del user_id, kind, ref
        started.set()
        await release.wait()
        return _detail('confirmed', ref=first_ref, excerpt='Первый ответ')

    async def _fast(*, user_id: str, kind: str, ref: str) -> CitationDetailView:
        del user_id, kind, ref
        return _detail('confirmed', ref=second_ref, excerpt='Второй ответ', label='second.md')

    class _RoutedQuery:
        async def execute(self, *, user_id: str, kind: str, ref: str) -> CitationDetailView:
            if ref == first_ref:
                return await _slow(user_id=user_id, kind=kind, ref=ref)
            return await _fast(user_id=user_id, kind=kind, ref=ref)

    _wire(monkeypatch, _RoutedQuery())
    state = _state()

    # Act: отправить первый запрос, открыть второй источник и завершить первый.
    first_stream = state.open_citation('memory', first_ref)
    await anext(first_stream)
    first_task = asyncio.create_task(_drain(first_stream))
    await asyncio.wait_for(started.wait(), timeout=2)
    await _drain(state.open_citation('memory', second_ref))
    assert state.citation_excerpt == 'Второй ответ'
    release.set()
    await asyncio.wait_for(first_task, timeout=2)

    # Assert: состояние осталось от второго источника.
    assert state.citation_ref == second_ref
    assert state.citation_label == 'second.md'
    assert state.citation_excerpt == 'Второй ответ'
    assert state.citation_status == 'confirmed'

    # Act: закрыть во время загрузки — поздний результат игнорируется.
    started.clear()
    release.clear()
    late_stream = state.open_citation('memory', first_ref)
    await anext(late_stream)
    late_task = asyncio.create_task(_drain(late_stream))
    await asyncio.wait_for(started.wait(), timeout=2)
    state.close_citation_drawer()
    release.set()
    await asyncio.wait_for(late_task, timeout=2)

    # Assert
    assert state.citation_drawer_open is False
    assert state.citation_status == ''
    assert state.citation_excerpt == ''


async def test_citation_guard_principal_and_invalid_ref_do_not_touch_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без подтверждённой сессии и на мусорный ref контейнер не читается."""
    called = {'principal': 0, 'container': 0}

    async def _anonymous(_self: Any) -> None:
        called['principal'] += 1

    def _boom() -> Any:
        called['container'] += 1
        raise AssertionError('контейнер не должен читаться')

    monkeypatch.setattr(ChatState, '_principal', _anonymous)
    monkeypatch.setattr(citation_module, 'get_app_container', _boom)
    state = _state()

    await _drain(state.open_citation('memory', 'memory:MEMORY.md@rev3'))
    await _drain(state.open_citation('bad_kind', 'memory:MEMORY.md@rev3'))
    await _drain(state.open_citation('memory', 'not-a-ref'))
    await _drain(state.retry_citation())

    assert called == {'principal': 1, 'container': 0}
    assert state.citation_drawer_open is False
    assert state.citation_excerpt == ''


def test_citation_state_fields_are_json_primitives_and_no_local_storage() -> None:
    """Поля drawer — JSON-примитивы; excerpt не пишется в localStorage."""
    hints = typing.get_type_hints(CitationDrawerMixin)
    public = {name: hints[name] for name in CitationDrawerMixin.__annotations__ if not name.startswith('_')}
    assert set(public) >= {
        'citation_drawer_open',
        'citation_loading',
        'citation_kind',
        'citation_ref',
        'citation_status',
        'citation_label',
        'citation_excerpt',
        'citation_truncated',
        'citation_error',
    }
    for name, hint in public.items():
        assert hint in {str, bool, int, float, type(None)}, f'{name}: {hint}'
    state = _state()
    for name in public:
        assert hasattr(state, name), name
        json.dumps(getattr(state, name))
    for cls in (ChatState, SupportChatState):
        assert hasattr(cls, 'open_citation')
        assert hasattr(cls, 'set_citation_drawer_open')
        assert hasattr(cls, 'reset_citation_drawer')

    for relative in (
        'src/ui_reflex/chat/citation_state.py',
        'src/ui_reflex/chat/components_citations.py',
        'src/ui_reflex/blocks/citations.py',
    ):
        source = (_ROOT / relative).read_text(encoding='utf-8')
        tree = ast.parse(source)
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
            and isinstance(node.body[0].value.value, str)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                lowered = node.value.lower()
                assert 'localstorage' not in lowered
                assert 'local_storage' not in lowered
                assert 'sessionstorage' not in lowered
                assert 'session_storage' not in lowered
            if isinstance(node, ast.Name):
                assert 'localstorage' not in node.id.lower()
                assert 'sessionstorage' not in node.id.lower()
            if isinstance(node, ast.Attribute):
                assert 'localstorage' not in node.attr.lower()
                assert 'sessionstorage' not in node.attr.lower()


def test_wire_normalizes_citations_for_assistant_messages_only() -> None:
    """Публикация ленты добавляет пустой citations ответам, не меняя контракт view."""
    timeline = [
        {'kind': 'message', 'role': 'user', 'text': 'вопрос', 'index': '0'},
        {'kind': 'message', 'role': 'assistant', 'text': 'ответ', 'index': '1'},
        {'kind': 'message', 'role': 'assistant', 'text': 'с источниками', 'index': '2', 'citations': [_CITATION]},
        {'kind': 'steps', 'run_id': 'r1', 'index': ''},
    ]

    normalized = normalize_timeline_citations(timeline)

    assert 'citations' not in normalized[0]
    assert normalized[1]['citations'] == []
    assert normalized[2]['citations'] == [_CITATION]
    assert normalized[3] == timeline[3]
    assert timeline[1].get('citations') is None

    view = ChatView(locale='ru')
    view.messages = [
        {'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'r1', 'rating': '0'},
        {
            'role': 'assistant',
            'text': 'с источниками',
            'caveat': '',
            'run_id': 'r2',
            'rating': '0',
            'citations': [_CITATION],
        },
    ]
    state = _state()
    assert sync_wire_timeline(view, state) is True
    assistant_items = [item for item in state.timeline if item.get('role') == 'assistant']
    assert all('citations' in item for item in assistant_items)
    assert assistant_items[0]['citations'] == []
    assert assistant_items[1]['citations'] == [_CITATION]


def test_citation_catalog_keys_exist_in_both_locales() -> None:
    """Подписи вида, статусов и шторки присутствуют в RU и EN."""
    keys = [
        'chat.citation.aria',
        'chat.citation.chip_aria',
        'chat.citation.close',
        'chat.citation.disclaimer',
        'chat.citation.drawer_title',
        'chat.citation.error',
        'chat.citation.loading',
        'chat.citation.retry',
        'chat.citation.sources',
        'chat.citation.truncated',
        'chat.citation.kind.memory',
        'chat.citation.kind.generic',
        'chat.citation.status.confirmed',
        'chat.citation.status.changed',
        'chat.citation.status.unavailable',
        'chat.citation.status.unknown',
        'chat.citation.short.confirmed',
        'chat.citation.hint.confirmed',
        'chat.citation.hint.changed',
        'chat.citation.hint.unavailable',
    ]
    for locale in ('ru', 'en'):
        for key in keys:
            assert key in CATALOGS[locale], f'{locale}: {key}'
            assert CATALOGS[locale][key].strip()
