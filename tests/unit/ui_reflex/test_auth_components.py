"""Auth-карточка собирается без состояния и не тянет workspace-оболочку."""

from __future__ import annotations

import inspect
import json
from typing import TYPE_CHECKING, Any

import pytest
import reflex as rx

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

from src.ui_reflex.auth import components as auth_components
from src.ui_reflex.auth.components import (
    _forgot_form,
    _login_form,
    _register_form,
    _reset_form,
    auth_page,
)
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.workspace.components import _login_page


def _unwrap(value: str) -> str:
    """Снять JSON-кавычки/escape с литерала компонента."""
    text = value
    for _ in range(2):
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            break
        if not isinstance(decoded, str):
            break
        text = decoded
    return text


def _texts(node: Any) -> Iterator[str]:
    """Все строки дерева компонента, включая `contents` и props."""
    if isinstance(node, dict):
        for value in node.values():
            yield from _texts(value)
    elif isinstance(node, list):
        for item in node:
            yield from _texts(item)
    elif isinstance(node, str):
        yield _unwrap(node)


def _text(component: rx.Component) -> str:
    return '\n'.join(_texts(component.render()))


def _rendered() -> str:
    """Дерево карточки одним текстом: все ветки `rx.match` присутствуют сразу."""
    return json.dumps(auth_page().render(), ensure_ascii=False)


def test_auth_page_is_a_component() -> None:
    """Компонент строится вне event-контекста и покрывает все четыре режима."""
    component = auth_page()

    assert isinstance(component, rx.Component)


def test_auth_page_dispatches_all_modes_in_one_card() -> None:
    """Одна карточка выбирает форму по `auth_mode`, а не отдельные маршруты."""
    source = inspect.getsource(auth_components.auth_page)

    assert "('register', _register_form())" in source
    assert "('forgot', _forgot_form())" in source
    assert "('reset', _reset_form())" in source
    assert '_login_form()' in source


@pytest.mark.parametrize(
    ('builder', 'submit_key'),
    [
        (_login_form, 'auth.submit_login'),
        (_register_form, 'auth.submit_register'),
        (_forgot_form, 'auth.submit_forgot'),
        (_reset_form, 'auth.submit_reset'),
    ],
)
def test_each_mode_form_has_its_own_submit(builder: Callable[[], rx.Component], submit_key: str) -> None:
    """У каждого режима своя форма: подпись кнопки берётся из каталога."""
    text = _text(builder())

    assert submit_key in text
    assert 'login-error' in text


def test_auth_card_keeps_js_slots_and_state_flags() -> None:
    """JS пишет ошибку в `#login-error`; ссылки и reset-форма идут через state."""
    dumped = _rendered()

    assert 'login-error' in dumped
    assert 'auth-notice' in dumped
    assert 'registration_available' in dumped
    assert 'has_reset_ticket' in dumped
    assert 'login_error' in dumped


def test_reset_token_is_never_a_public_state_var() -> None:
    """Токен из письма — credential: наружу отдаётся только признак формы."""
    assert 'has_reset_ticket' in PrincipalState.vars
    assert 'reset_token' not in PrincipalState.vars
    assert '_reset_token' not in PrincipalState.vars


def test_workspace_login_page_is_the_shared_auth_card() -> None:
    """`_login_page` — тонкая делегация: второй набор форм не появляется."""
    assert _login_page().render() == auth_page().render()
