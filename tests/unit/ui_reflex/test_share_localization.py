# ty: ignore[unknown-argument]
"""Локализация отказа просмотра по ссылке без утечки серверного текста."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from reflex.istate.data import PageData

from src.application.conversations.sharing import EXPIRED_SHARE_MESSAGE, UNIFORM_SHARE_DENIAL
from src.application.errors import ApplicationError, InvalidCommandError, NotFoundError
from src.ui_reflex.chat.share_state import SharedChatState


async def _none() -> None:
    return None


class _Query:
    """Запрос, который поднимает заданную ошибку."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def execute(self, **_: Any) -> Any:
        raise self._error


async def _load(
    monkeypatch: pytest.MonkeyPatch,
    *,
    error: Exception,
    locale: str,
    sharing_enabled: bool = True,
) -> SharedChatState:
    monkeypatch.setattr('src.ui_reflex.chat.share_state._sharing_enabled', lambda: sharing_enabled)
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(error),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = SharedChatState(_reflex_internal_init=True, init_substates=False)
    state.locale = locale
    state.rx_router_page = PageData(params={'token': 'raw-token'})
    await state.on_load_share()
    return state


@pytest.mark.parametrize(
    ('locale', 'expected'),
    [('ru', 'Ссылка недоступна.'), ('en', 'The link is unavailable.')],
)
async def test_share_denial_is_localized_without_server_message(
    locale: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Серверный русский текст отказа не попадает в notice ни в RU, ни в EN."""
    server_message = 'Разговор существует: служебный серверный текст'

    state = await _load(monkeypatch, error=NotFoundError(server_message), locale=locale)

    assert state.has_error is True
    assert state.notice == expected
    assert server_message not in state.notice


@pytest.mark.parametrize('locale', ['ru', 'en'])
async def test_unknown_revoked_and_other_errors_share_same_localized_notice(
    locale: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Неизвестная, отозванная и ошибка другого кода дают единый локализованный отказ."""
    unknown = await _load(monkeypatch, error=NotFoundError(UNIFORM_SHARE_DENIAL), locale=locale)
    revoked = await _load(monkeypatch, error=NotFoundError('Ссылка отозвана владельцем.'), locale=locale)
    other_code = await _load(
        monkeypatch,
        error=InvalidCommandError('Некорректный токен ссылки.'),
        locale=locale,
    )

    assert unknown.has_error is True
    assert unknown.notice == revoked.notice == other_code.notice


@pytest.mark.parametrize(
    ('locale', 'expected'),
    [('ru', 'Ссылка недействительна.'), ('en', 'The link is invalid.')],
)
async def test_expired_share_link_notice_is_localized(
    locale: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Истёкшая ссылка сообщает «недействительна» на языке интерфейса."""
    state = await _load(monkeypatch, error=NotFoundError(EXPIRED_SHARE_MESSAGE), locale=locale)

    assert state.has_error is True
    assert state.notice == expected


@pytest.mark.parametrize(
    ('locale', 'expected'),
    [
        ('ru', 'Просмотр по ссылке выключен в настройках.'),
        ('en', 'Link sharing is disabled in settings.'),
    ],
)
async def test_disabled_sharing_notice_is_localized(
    locale: str,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Выключенный шаринг сообщает об отказе на языке интерфейса."""
    error = ApplicationError('не используется при выключенном шаринге')

    state = await _load(monkeypatch, error=error, locale=locale, sharing_enabled=False)

    assert state.has_error is True
    assert state.notice == expected
