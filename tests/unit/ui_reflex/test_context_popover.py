# mypy: disable-error-code="call-arg"
"""Поповер «Контекст» в композере: выбор объекта без ухода с чата и съёмный чип.

Регрессии: чип «Контекст» — кнопка-поповер, а не ссылка-переход; меню
показывает подтверждённые объекты платформы с нейтральной ссылкой `context_ref`;
выбор добавляет чип над полем, крестик снимает его.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.ui_reflex.chat.composer import composer_card
from src.ui_reflex.chat.composer_actions import CONTEXT_OPTION_LIMIT
from src.ui_reflex.chat.state import ChatState

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _iter_components(node: Any) -> Iterator[rx.Component]:
    """Обойти дерево Reflex-компонентов, включая списки детей."""
    if isinstance(node, rx.Component):
        yield node
        for child in getattr(node, 'children', []) or []:
            yield from _iter_components(child)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_components(item)


def _find(root: rx.Component, attribute: str) -> rx.Component:
    """Найти компонент по имени в `custom_attrs`; отсутствие — ошибка теста."""
    for node in _iter_components(root):
        if attribute in (getattr(node, 'custom_attrs', {}) or {}):
            return node
    raise AssertionError(f'нет компонента с {attribute}')


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props с `data-*`."""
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


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


def test_context_trigger_is_a_popover_button_not_a_profile_link() -> None:
    """Клик по «Контексту» открывает меню, а не уводит со страницы чата."""
    # Arrange
    card = composer_card(dock=True)

    # Act
    trigger = _find(card, 'data-composer-context')

    # Assert
    assert getattr(trigger, 'href', None) is None
    assert 'href' not in str(trigger.render())
    assert _find(card, 'data-context-menu') is not None
    assert 'refresh_context_options' in str(card.render())


def test_context_menu_binds_confirmed_platform_objects_via_context_ref() -> None:
    """Меню показывает подтверждённые объекты платформы с нейтральной ссылкой `context_ref`."""
    # Arrange
    card = composer_card(dock=True)

    # Act
    markup = _markup(card)
    kinds = {
        str((getattr(node, 'custom_attrs', {}) or {}).get('data-context-option'))
        for node in _iter_components(card)
        if 'data-context-option' in (getattr(node, 'custom_attrs', {}) or {})
    }

    # Assert
    for key in ('chat.composer.context_menu', 'common.empty_state'):
        assert key in markup, key
    for marker in ('has_context_options', 'context_options', 'context_ref'):
        assert marker in markup, marker
    assert kinds == {'goal'}


def test_attach_context_adds_removable_chip() -> None:
    """Выбор объекта создаёт чип над полем и привязывается к снятию."""
    # Arrange
    state = _chat()
    card = composer_card(dock=True)

    # Act
    state.attach_context('goal', 'goal://ctx-1', 'План запуска')

    # Assert
    assert state.has_context_attachment
    assert state.attached_context_kind == 'goal'
    assert state.attached_context_id == 'goal://ctx-1'
    assert state.attached_context_label == 'План запуска'
    markup = _markup(card)
    assert 'attached_context_label' in markup
    assert 'clear_context' in markup
    remove = _find(card, 'data-context-remove')
    assert 'clear_context' in str(remove.render())
    assert 'attach_context' in str(card.render())


def test_clear_context_removes_chip() -> None:
    """Крестик на чипе снимает прикреплённый объект."""
    # Arrange
    state = _chat()
    state.attach_context('goal', 'goal://ctx-1', 'План запуска')

    # Act
    state.clear_context()

    # Assert
    assert not state.has_context_attachment
    assert state.attached_context_kind == ''
    assert state.attached_context_id == ''
    assert state.attached_context_label == ''


def test_attach_context_ignores_unknown_kind_and_empty_values() -> None:
    """Недопустимый вид или пустые значения не создают чип."""
    # Arrange
    state = _chat()

    # Act
    state.attach_context('unknown', 'x', 'X')
    state.attach_context('goal', '', 'План запуска')
    state.attach_context('goal', 'goal://ctx-1', '   ')

    # Assert
    assert not state.has_context_attachment
    assert state.attached_context_label == ''


def test_context_options_keep_json_primitive_shape() -> None:
    """Строки подтверждённых объектов — JSON-примитивы, пригодные для чипа."""
    # Arrange
    state = _chat()
    state.context_options = [{'context_ref': 'goal://ctx-1', 'title': 'Исследование рынка'}]

    # Act
    payload = json.dumps(state.context_options, ensure_ascii=False)
    attachable = state.has_context_options

    # Assert
    assert attachable
    assert 'goal://ctx-1' in payload
    assert 'Исследование рынка' in payload


async def test_refresh_context_options_loads_confirmed_goals_with_context_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Открытие меню перечитывает цели и оставляет только объекты с `context_ref`."""
    # Arrange
    state = _chat()
    calls: list[dict[str, Any]] = []

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return 'usr_1'

    class _Goals:
        async def execute(self, **kwargs: Any) -> list[Any]:
            calls.append(kwargs)
            return [
                SimpleNamespace(context_ref='goal://ctx-1', title='План запуска'),
                SimpleNamespace(context_ref='', title='Без ссылки'),
                SimpleNamespace(context_ref='   ', title='Пустая ссылка'),
                SimpleNamespace(context_ref=' goal://ctx-2 ', title='Второй объект'),
            ]

    container = SimpleNamespace(list_goals_query=_Goals())

    async def _get_state(self: Any, cls: Any) -> Any:
        del self
        assert cls.__name__ == 'PrincipalState'
        return _Principal()

    monkeypatch.setattr(ChatState, 'get_state', _get_state)
    monkeypatch.setattr('src.bootstrap.get_app_container', lambda: container)

    # Act
    await state.refresh_context_options(True)

    # Assert
    assert calls == [{'user_id': 'usr_1', 'limit': CONTEXT_OPTION_LIMIT}]
    assert state.context_options == [
        {'context_ref': 'goal://ctx-1', 'title': 'План запуска'},
        {'context_ref': 'goal://ctx-2', 'title': 'Второй объект'},
    ]
    assert state.has_context_options is True


async def test_refresh_context_options_ignores_closed_menu_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Закрытое меню не читает цели, а сбой запроса оставляет список пустым."""
    # Arrange
    state = _chat()
    state.context_options = [{'context_ref': 'goal://ctx-1', 'title': 'План запуска'}]
    calls: list[dict[str, Any]] = []

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return 'usr_1'

    class _FailingGoals:
        async def execute(self, **kwargs: Any) -> list[Any]:
            calls.append(kwargs)
            raise RuntimeError('goals down')

    async def _get_state(self: Any, cls: Any) -> Any:
        del self, cls
        return _Principal()

    monkeypatch.setattr(ChatState, 'get_state', _get_state)
    monkeypatch.setattr('src.bootstrap.get_app_container', lambda: SimpleNamespace(list_goals_query=_FailingGoals()))

    # Act: закрытое меню список не трогает.
    await state.refresh_context_options(False)
    assert calls == []
    assert state.context_options

    # Act: сбой чтения очищает список, но не роняет чат.
    await state.refresh_context_options(True)
    assert len(calls) == 1
    assert state.context_options == []
    assert state.has_context_options is False
