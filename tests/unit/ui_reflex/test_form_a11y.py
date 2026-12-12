"""Доступность форм: подсказка связана с полем, ложного `aria-invalid` нет.

Серверные ошибки приходят общим уведомлением и не привязаны к конкретному полю,
поэтому `aria-invalid` на контроле был бы ложью: скринридер сообщал бы «поле
неверно» без указания, какое именно. Контракт проверяется по отсутствию, а не
по наличию атрибута.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.ui_reflex.auth.components import _field
from src.ui_reflex.workspace.components.helpers import _form_field

_FORM_ID = 'mcp-url'


def _nodes(node: Any) -> list[dict[str, Any]]:
    """Плоский список узлов рендера."""
    if not isinstance(node, dict):
        return []
    found = [node]
    for child in node.get('children', []) or []:
        found.extend(_nodes(child))
    for branch in ('true_value', 'false_value'):
        found.extend(_nodes(node.get(branch)))
    return found


def _markup(component: rx.Component) -> str:
    """Все props дерева рендера одной строкой."""
    return ' '.join(str(prop) for node in _nodes(component.render()) for prop in node.get('props', []))


def test_hint_is_linked_to_the_control_by_id() -> None:
    """Подсказка получает `id`, контрол — `aria-describedby` на тот же id."""
    # Act
    markup = _markup(
        _form_field(
            'Адрес',
            rx.input(name='url', id=_FORM_ID),
            hint='Полный HTTPS-адрес сервера',
            for_id=_FORM_ID,
        )
    )

    # Assert
    assert '"aria-describedby":"mcp-url-hint"' in markup
    assert 'id:"mcp-url-hint"' in markup


def test_hint_without_field_id_stays_unlinked() -> None:
    """Без `for_id` связь не выдумывается: id и `aria-describedby` не появляются."""
    # Act
    markup = _markup(_form_field('Адрес', rx.input(name='url'), hint='Подсказка'))

    # Assert
    assert 'aria-describedby' not in markup
    assert '-hint' not in markup


def test_form_field_does_not_mark_control_as_invalid() -> None:
    """`aria-invalid` не выставляется: ошибка не привязана к полю."""
    # Act
    markup = _markup(
        _form_field(
            'Адрес',
            rx.input(name='url', id=_FORM_ID),
            hint='Полный HTTPS-адрес сервера',
            for_id=_FORM_ID,
        )
    )

    # Assert
    assert 'aria-invalid' not in markup
    assert 'is_invalid' not in markup


def test_auth_field_keeps_placeholder_and_adds_permanent_label() -> None:
    """E2E ищет поле по placeholder'у; подпись остаётся видимой после ввода."""
    # Act
    markup = _markup(_field('username', 'Логин', autocomplete='username'))

    # Assert: placeholder на месте (E2E-селектор), у поля есть постоянная подпись.
    assert 'placeholder:"' in markup
    assert 'htmlFor:"auth-field-username"' in markup
    assert 'id:"auth-field-username"' in markup


def test_auth_field_does_not_mark_control_as_invalid() -> None:
    """Ошибка входа — общее сообщение формы, а не пометка поля."""
    # Act
    markup = _markup(_field('password', 'Пароль', kind='password'))

    # Assert
    assert 'aria-invalid' not in markup
