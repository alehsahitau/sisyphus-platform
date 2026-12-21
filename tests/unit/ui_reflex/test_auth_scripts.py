"""Auth JS-скрипты: общий fetch-шаблон сохраняет URL, тело, успех и узел ошибки."""

from __future__ import annotations

import pytest

from src.ui_reflex.auth.state import (
    _LOGIN_SCRIPT,
    _LOGOUT_SCRIPT,
    _REGISTER_SCRIPT,
    _RESET_REQUEST_SCRIPT,
    _SET_NEW_CREDENTIAL_SCRIPT,
    _auth_script,
)


@pytest.mark.parametrize(
    ('template', 'url', 'markers', 'with_body'),
    [
        (_LOGIN_SCRIPT, '/auth/login', ('window.location.assign', 'window.location.reload', 'login-error'), True),
        (_REGISTER_SCRIPT, '/auth/register', ('window.location.assign', 'window.location.reload', 'login-error'), True),
        (
            _RESET_REQUEST_SCRIPT,
            '/auth/forgot',
            ('data.dev_reset_url', 'auth-notice', 'login-error'),
            True,
        ),
        (
            _SET_NEW_CREDENTIAL_SCRIPT,
            '/auth/reset',
            ('window.location.assign', 'window.location.reload', 'login-error'),
            True,
        ),
        (_LOGOUT_SCRIPT, '/auth/logout', ('logout-error', 'window.location.reload'), False),
    ],
)
def test_auth_script_keeps_route_and_success_error_contract(
    template: str,
    url: str,
    markers: tuple[str, ...],
    with_body: bool,
) -> None:
    """После подстановки не остаётся токенов, а ветки и узлы карточки сохранены."""
    # Act
    script = _auth_script(
        template,
        {'username': 'alice'},
        '/today',
        locale='ru',
        fallback_key='auth.error_login_failed',
    )

    # Assert
    assert url in script
    assert "method: 'POST'" in script
    assert "credentials: 'same-origin'" in script
    assert "'X-Sisyphus-CSRF': '1'" in script
    assert ("'Content-Type': 'application/json'" in script) is with_body
    assert ('body:' in script) is with_body
    for marker in markers:
        assert marker in script
    for token in ('__BODY__', '__NEXT__', '__FALLBACK__', '__ERRORS__', '__NOTICE__'):
        assert token not in script
