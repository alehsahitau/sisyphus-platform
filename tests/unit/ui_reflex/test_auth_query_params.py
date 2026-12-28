# ty: ignore[unknown-argument]
"""Regression: auth-параметры читаются из query `RouterData` как в Reflex 0.12.1."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from reflex.istate.data import RouterData

from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.workspace.navigation import router_param


def _state() -> PrincipalState:
    return PrincipalState(_reflex_internal_init=True, init_substates=False)


def _router(as_path: str, *, query: dict[str, str] | None = None) -> RouterData:
    """`RouterData` из backend-словаря: `asPath` несёт URL, `query` — параметры."""
    return RouterData.from_router_data(
        {
            'pathname': '/',
            'asPath': as_path,
            'query': dict(query or {}),
        }
    )


@pytest.mark.parametrize(
    'query',
    [
        {'mode': 'reset', 'token': 'tok-reset', 'next': '/today'},
        {},
    ],
)
def test_route_params_read_reset_token_and_next_from_query_form(query: dict[str, str]) -> None:
    """`?mode=reset&token=...&next=...` восстанавливает reset-форму из query."""
    # Arrange
    state = _state()
    state.router = _router('/?mode=reset&token=tok-reset&next=%2Ftoday', query=query)

    # Act
    state._apply_route_params()

    # Assert
    assert state.auth_mode == 'reset'
    assert state.has_reset_ticket is True
    assert state._reset_token == 'tok-reset'  # noqa: S105 - тестовый токен
    assert state.next_url == '/today'


def test_route_params_decode_percent_encoded_query_values() -> None:
    """Percent-encoding query из `asPath` декодируется до передачи в форму и next."""
    # Arrange
    state = _state()
    state.router = _router('/?mode=reset&token=tok%2B1%3D&next=%2Fchat%2Fc1')

    # Act
    state._apply_route_params()

    # Assert
    assert state.auth_mode == 'reset'
    assert state.has_reset_ticket is True
    assert state._reset_token == 'tok+1='  # noqa: S105 - тестовый токен
    assert state.next_url == '/chat/c1'


def test_route_params_query_form_rejects_external_next() -> None:
    """Внешний `next` в query-форме отбрасывается, токен при этом сохраняется."""
    # Arrange
    state = _state()
    state.router = _router('/?mode=reset&token=tok-reset&next=https%3A%2F%2Fevil.example%2Fpath')

    # Act
    state._apply_route_params()

    # Assert
    assert state.auth_mode == 'reset'
    assert state.has_reset_ticket is True
    assert state._reset_token == 'tok-reset'  # noqa: S105 - тестовый токен
    assert state.next_url == ''


def test_route_params_query_form_without_token_keeps_ticket_absent() -> None:
    """Reset-режим без токена в query не открывает reset-форму с чужим токеном."""
    # Arrange
    state = _state()
    state.router = _router('/?mode=reset&next=%2Fhistory')

    # Act
    state._apply_route_params()

    # Assert
    assert state.auth_mode == 'reset'
    assert state.has_reset_ticket is False
    assert state._reset_token == ''
    assert state.next_url == '/history'


def test_route_params_query_form_ignores_unknown_mode_and_keeps_safe_next() -> None:
    """Неизвестный режим не переключает карточку, а относительный `next` сохраняется."""
    # Arrange
    state = _state()
    state.router = _router('/?mode=admin&next=%2Fsettings')

    # Act
    state._apply_route_params()

    # Assert
    assert state.auth_mode == 'login'
    assert state.has_reset_ticket is False
    assert state.next_url == '/settings'


def test_route_params_do_not_read_deprecated_router_page_property(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Чтение параметров не поднимает deprecation-warning `RouterData.page`."""
    # Arrange
    state = _state()
    state.router = _router(
        '/?mode=reset&token=tok-reset&next=%2Ftoday',
        query={'mode': 'reset', 'token': 'tok-reset', 'next': '/today'},
    )
    caplog.set_level(logging.WARNING)
    caplog.clear()

    # Act
    state._apply_route_params()

    # Assert
    assert state.auth_mode == 'reset'
    assert state.next_url == '/today'
    assert [record for record in caplog.records if record.name == 'reflex.deprecation'] == []
    assert 'RouterData.page' not in caplog.text


def test_router_param_reads_query_parameters_without_page_params() -> None:
    """Fallback на `url.query_parameters` работает, когда `_page.params` пуст."""
    # Arrange
    router = _router('/?mode=reset&token=tok-reset&next=%2Ftoday', query={})

    # Act / Assert
    assert router_param(router, 'mode') == 'reset'
    assert router_param(router, 'token') == 'tok-reset'
    assert router_param(router, 'next') == '/today'
    assert router_param(router, 'missing') == ''


def test_router_param_prefers_page_params_and_falls_back_to_url_query() -> None:
    """Параметры `_page.params` имеют приоритет, но query остаётся запасным путём."""
    # Arrange
    fake = SimpleNamespace(
        _page=SimpleNamespace(params={'mode': 'from-page'}),
        url=SimpleNamespace(query_parameters={'mode': 'from-url', 'next': '/from-url'}),
    )

    # Act / Assert
    assert router_param(fake, 'mode') == 'from-page'
    assert router_param(fake, 'next') == '/from-url'
