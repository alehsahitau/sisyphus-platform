# ty: ignore[unknown-argument]
"""UI удаления разговора: список, подтверждение и поведение открытой ленты.

Проверяется именно адаптер: успех перечитывает список и уводит из удалённого
чата, отказ по активному запуску не гасит ленту, инфраструктурный сбой даёт
честное сообщение и не очищает состояние.
"""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.conversations.dto import ConversationDeleteStatus, ConversationDeletionResult
from src.application.errors import BusyError
from src.ui_reflex.chat.components import _conversation_item
from src.ui_reflex.chat.state import CHAT_ROUTE, ChatState
from src.ui_reflex.i18n import resolve
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

_USER = 'usr_owner'
_NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


class _Query:
    """Запрос, возвращающий заранее заданное значение."""

    def __init__(self, value: Any = None) -> None:
        self._value = value
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._value


class _DeleteUseCase:
    """Сценарий удаления: результат или заранее заданная ошибка."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.calls: list[dict[str, str]] = []

    async def execute(self, *, user_id: str, conversation_id: str) -> ConversationDeletionResult:
        self.calls.append({'user_id': user_id, 'conversation_id': conversation_id})
        if self._error is not None:
            raise self._error
        return ConversationDeletionResult(
            status=ConversationDeleteStatus.DELETED,
            deleted=True,
            already_deleted=False,
        )


def _chat() -> ChatState:
    """Свежее состояние чата без инициализации substate'ов."""
    return ChatState(_reflex_internal_init=True, init_substates=False)


def _workspace() -> WorkspaceState:
    """Свежее состояние рабочей области."""
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


async def _principal(_: Any) -> str:
    return _USER


async def _drain(result: Any) -> list[Any]:
    """Выполнить handler (обычный/async/генератор) и вернуть полученные события."""
    if inspect.isasyncgen(result):
        return [event async for event in result]
    if inspect.isawaitable(result):
        return [await result]
    return [result]


def _container(*, delete: _DeleteUseCase, conversations: Any = None, runs: Any = None) -> Any:
    """Контейнер с минимальной прикладной поверхностью для этих событий."""
    return SimpleNamespace(
        delete_conversation_use_case=delete,
        list_conversations_query=conversations or _Query([]),
        list_runs_query=runs or _Query([]),
        get_run_resume_plan_query=_Query(None),
    )


def _install(monkeypatch: pytest.MonkeyPatch, module: str, container: Any) -> None:
    """Подменить контейнер в модуле состояния."""
    monkeypatch.setattr(f'{module}.get_app_container', lambda: container)


async def test_chat_delete_open_conversation_resets_view_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Удаление открытого чата: лента сброшена, адрес уводит на новый разговор."""
    state = _chat()
    state._messages = [{'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}]
    state.active_conversation = 'conv-1'
    state._conversation_id = 'conv-1'
    delete = _DeleteUseCase()
    _install(monkeypatch, 'src.ui_reflex.chat.state', _container(delete=delete))
    monkeypatch.setattr(ChatState, '_principal', _principal)

    events = await _drain(state.delete_conversation('conv-1'))

    assert delete.calls == [{'user_id': _USER, 'conversation_id': 'conv-1'}]
    assert state.active_conversation == ''
    assert state._messages == []
    assert any(event.__class__ is type(_redirect()) for event in events)
    assert state.notice == resolve('chat.notice.conversation_deleted', 'ru')


def _redirect() -> Any:
    """Прототип события редиректа: тип нужен для сравнения, значение не важно."""
    import reflex as rx  # noqa: PLC0415 - локальный импорт, чтобы не тянуть rx в аннотации

    return rx.redirect(CHAT_ROUTE)


async def test_chat_delete_other_conversation_keeps_view(monkeypatch: pytest.MonkeyPatch) -> None:
    """Удаление чужого для открытой ленты чата не сбрасывает текущий разговор."""
    state = _chat()
    state._messages = [{'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}]
    state.active_conversation = 'conv-open'
    state._conversation_id = 'conv-open'
    delete = _DeleteUseCase()
    _install(monkeypatch, 'src.ui_reflex.chat.state', _container(delete=delete))
    monkeypatch.setattr(ChatState, '_principal', _principal)

    await _drain(state.delete_conversation('conv-other'))

    assert state.active_conversation == 'conv-open'
    assert state._messages
    assert state.notice == resolve('chat.notice.conversation_deleted', 'ru')


async def test_chat_delete_busy_keeps_view_and_shows_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Активный запуск: отказ без редиректа и без потери ленты."""
    state = _chat()
    state._messages = [{'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}]
    state.active_conversation = 'conv-1'
    state._conversation_id = 'conv-1'
    delete = _DeleteUseCase(error=BusyError('занято', details={'run_id': 'run-1'}))
    _install(monkeypatch, 'src.ui_reflex.chat.state', _container(delete=delete))
    monkeypatch.setattr(ChatState, '_principal', _principal)

    events = await _drain(state.delete_conversation('conv-1'))

    assert not [event for event in events if event.__class__ is type(_redirect())]
    assert state.active_conversation == 'conv-1'
    assert state._messages
    assert state.notice == resolve('chat.notice.conversation_busy', 'ru')


async def test_chat_delete_infrastructure_error_keeps_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой адаптера: честное сообщение, состояние не очищено."""
    state = _chat()
    state._messages = [{'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}]
    state.active_conversation = 'conv-1'
    state._conversation_id = 'conv-1'
    delete = _DeleteUseCase(error=RuntimeError('pool exhausted'))
    _install(monkeypatch, 'src.ui_reflex.chat.state', _container(delete=delete))
    monkeypatch.setattr(ChatState, '_principal', _principal)

    await _drain(state.delete_conversation('conv-1'))

    assert state.active_conversation == 'conv-1'
    assert state._messages
    assert state.notice == resolve('chat.notice.conversation_delete_failed', 'ru')


async def test_workspace_delete_reloads_conversations_and_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«История»: после удаления перечитываются и разговоры, и запуски."""
    state = _workspace()
    runs_state = RunsState(_reflex_internal_init=True, init_substates=False)
    delete = _DeleteUseCase()
    conversations = _Query([])
    runs = _Query([])
    _install(
        monkeypatch,
        'src.ui_reflex.workspace.state',
        _container(delete=delete, conversations=conversations, runs=runs),
    )
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs_state
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    await _drain(state.delete_conversation('conv-1'))

    assert delete.calls == [{'user_id': _USER, 'conversation_id': 'conv-1'}]
    assert conversations.calls
    assert runs.calls
    assert state.notice == resolve('workspace.history.notice_conversation_deleted', 'ru')


async def test_workspace_delete_busy_keeps_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """«История» при активном запуске: сообщение об отказе и списки не тронуты."""
    state = _workspace()
    delete = _DeleteUseCase(error=BusyError('занято'))
    conversations = _Query([])
    runs = _Query([])
    _install(
        monkeypatch,
        'src.ui_reflex.workspace.state',
        _container(delete=delete, conversations=conversations, runs=runs),
    )
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)

    await _drain(state.delete_conversation('conv-1'))

    assert not conversations.calls
    assert not runs.calls
    assert state.notice == resolve('workspace.history.notice_conversation_busy', 'ru')


def test_forget_conversation_clears_only_matching_view() -> None:
    """Сброс ленты по id не задевает другой открытый разговор."""
    state = _chat()
    state.active_conversation = 'conv-1'
    state._conversation_id = 'conv-1'
    state._messages = [{'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}]

    state.forget_conversation('conv-2')
    assert state.active_conversation == 'conv-1'
    assert state._messages

    state.forget_conversation('conv-1')
    assert state.active_conversation == ''
    assert state._messages == []


def test_conversation_item_exposes_delete_contract() -> None:
    """Строка списка чатов: ссылка с `data-conversation` и кнопка удаления."""
    rendered = json.dumps(
        _conversation_item(
            {
                'conversation_id': 'conv-1',
                'title': 'Чат',
                'updated_at': _NOW.strftime('%d.%m %H:%M'),
                'updated_at_iso': _NOW.isoformat(),
            }
        ).render(),
        ensure_ascii=False,
    )

    assert 'data-conversation' in rendered
    assert 'data-action' in rendered
    assert 'delete-conversation' in rendered
    assert 'data-conversation-delete' in rendered
    assert 'data-conversation-delete-confirm' in rendered
    assert (
        'key:"conv-1"'
        in _conversation_item(
            {
                'conversation_id': 'conv-1',
                'title': 'Чат',
                'updated_at': _NOW.strftime('%d.%m %H:%M'),
                'updated_at_iso': _NOW.isoformat(),
            }
        ).render()['props']
    )


def test_conversation_item_key_is_stable_for_foreach() -> None:
    """Элемент `rx.foreach` с диалогом подтверждения получает ключ по id."""
    item = {
        'conversation_id': 'conv-stable',
        'title': 'Чат',
        'updated_at': '',
        'updated_at_iso': '',
    }

    rendered = _conversation_item(item).render()
    assert 'key:"conv-stable"' in rendered['props']
    var_rendered = _conversation_item(rx.Var.create(item)).render()
    assert any(str(prop).startswith('key:') and 'conversation_id' in str(prop) for prop in var_rendered['props'])


def _iter(node: Any) -> Iterator[rx.Component]:
    """Обойти дерево Reflex-компонентов."""
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter(child)
    elif isinstance(node, (list, tuple)):
        for child in node:
            yield from _iter(child)


def _node(root: rx.Component, attribute: str) -> rx.Component:
    for candidate in _iter(root):
        if attribute in (getattr(candidate, 'custom_attrs', {}) or {}):
            return candidate
    raise AssertionError(f'нет компонента с {attribute}')


def _css(node: rx.Component) -> str:
    rendered = node.render()
    return ' '.join(str(prop) for prop in rendered.get('props', []) if str(prop).startswith('css:'))


def test_conversation_item_is_one_line_with_time_and_quiet_delete() -> None:
    """Строка разговора остаётся одной линией: заголовок с ellipsis, время справа.

    Время живёт внутри ссылки (одна линия, а не второй этаж карточки), а
    удаление — тихая кнопка, которая получает контраст на hover и focus.
    """
    # Arrange: разговор с заголовком, который не влезает в колонку.
    conversation = {
        'conversation_id': 'conv-1',
        'title': 'Очень длинный заголовок разговора, который не должен разъезжаться',
        'updated_at': '15.11 11:30',
        'updated_at_iso': '2026-11-15T11:30:00+00:00',
    }

    # Act: собрать строку и снять css заголовка, времени и удаления.
    item = _conversation_item(conversation)
    link = _node(item, 'data-conversation')
    texts = [node for node in _iter(link) if type(node).__name__ == 'Text']
    title_css = _css(texts[0])
    time_css = _css(texts[1])
    delete_css = _css(_node(item, 'data-action'))

    # Assert: заголовок обрезан, время одной строкой, удаление реагирует на hover/focus.
    assert 'textOverflow' in title_css
    assert 'ellipsis' in title_css
    assert 'nowrap' in title_css
    assert 'nowrap' in time_css, 'время должно стоять одной строкой справа'
    assert 'var(--sis-danger-text)' in delete_css
    assert '&:hover' in delete_css
    assert '&:focus-visible' in delete_css
    assert 'opacity' not in delete_css, 'inline-opacity перебивал бы :focus-visible'
