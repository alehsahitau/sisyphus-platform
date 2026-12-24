"""Связывание языка с сессией, переключатель Settings и EN-рендер оболочки."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from src.application.errors import InvalidCommandError
from src.application.identity.user_locale import DEFAULT_LOCALE
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.ui_reflex.auth.components import auth_page
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.chat.components import chat_view
from src.ui_reflex.i18n import CATALOGS, I18nState, translate_error
from src.ui_reflex.workspace.components.settings import _settings_content
from src.ui_reflex.workspace.components.shell import workspace_page
from src.ui_reflex.workspace.components.today import _today_content
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest
    import reflex as rx

_CYRILLIC = re.compile('[А-Яа-яЁё]')

#: Ссылка на словарь подписей в скомпилированном `Var`.
_KEY_REF = re.compile(r'messages_rx_state_\?\.\["([^"]+)"\]')

#: Подтверждающее слово проверяет обработчик состояния UI (без учёта регистра),
#: поэтому EN-подпись честно просит русское слово как значение формы.
_SERVER_CONSTANT_KEYS = frozenset({'settings.confirm_placeholder'})

_USER = 'usr_i18n_owner'


def _texts(node: Any) -> Iterator[str]:
    """Все строки дерева компонента, включая `contents`, props и `Var`-выражения."""
    if isinstance(node, dict):
        for value in node.values():
            yield from _texts(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _texts(value)
    elif isinstance(node, str):
        yield node
    elif hasattr(node, '_js_expr'):
        yield str(node._js_expr)


def _render_text(component: rx.Component) -> str:
    return '\n'.join(_texts(component.render()))


def _catalog_keys(component: rx.Component) -> set[str]:
    return set(_KEY_REF.findall(_render_text(component)))


def _session(locale: str = DEFAULT_LOCALE) -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id=_USER,
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        locale=locale,
    )


def _state(cls: type[Any]) -> Any:
    return cls(_reflex_internal_init=True, init_substates=False)


class _LocaleUseCase:
    """Фейк записи локали: фиксирует владельца и значение."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._failure = failure

    async def execute(self, *, user_id: str, locale: str) -> None:
        if self._failure is not None:
            raise self._failure
        self.calls.append((user_id, locale))


def _wire(monkeypatch: pytest.MonkeyPatch, *, user_id: str = _USER, use_case: Any = None) -> tuple[Any, Any]:
    """Подменить контейнер и `get_state` на principal с заданной сессией."""
    principal = SimpleNamespace(locale=DEFAULT_LOCALE, ensure_valid=_ensure_valid(user_id))
    i18n = _state(I18nState)
    container = SimpleNamespace(set_locale_use_case=use_case or _LocaleUseCase())

    async def _get_state(self: Any, cls: type[Any]) -> Any:
        return principal if cls is PrincipalState else i18n

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)
    return principal, i18n


def _ensure_valid(user_id: str) -> Any:
    async def _resolve() -> str:
        return user_id

    return _resolve


def test_shell_and_auth_use_catalog_keys_with_english_values() -> None:
    """Оболочка и auth-карточка не держат русских подписей: EN-каталог без кириллицы."""
    keys = _catalog_keys(workspace_page()) | _catalog_keys(auth_page())

    assert {'nav.today', 'nav.to_content', 'nav.logout', 'nav.profile_aria', 'auth.submit_login'} <= keys
    for key in keys - _SERVER_CONSTANT_KEYS:
        assert key in CATALOGS['en'], key
        assert not _CYRILLIC.search(CATALOGS['en'][key]), f'{key}: {CATALOGS["en"][key]!r}'


def test_chat_and_today_use_catalog_keys_without_cyrillic_english() -> None:
    """Чат и «Сегодня» не держат подписей литералами: EN-значения без кириллицы."""
    keys = _catalog_keys(chat_view()) | _catalog_keys(_today_content())

    assert {
        'chat.role.assistant',
        'chat.approval.title',
        'chat.activity.aria',
        'chat.share.copy',
        'today.continue_heading',
    } <= keys
    for key in keys - _SERVER_CONSTANT_KEYS:
        assert key in CATALOGS['en'], key
        assert not _CYRILLIC.search(CATALOGS['en'][key]), f'{key}: {CATALOGS["en"][key]!r}'


def test_workspace_sections_use_catalog_keys_without_cyrillic_english() -> None:
    """Разделы рабочей области не держат подписей литералами: EN-значения без кириллицы."""
    keys = _catalog_keys(workspace_page())

    assert {
        'workspace.docs.title',
        'workspace.memory.title',
        'workspace.mcp.title',
        'workspace.review.title',
        'workspace.history.title',
        'settings.title',
    } <= keys
    for key in keys - _SERVER_CONSTANT_KEYS:
        assert key in CATALOGS['en'], key
        assert not _CYRILLIC.search(CATALOGS['en'][key]), f'{key}: {CATALOGS["en"][key]!r}'


def test_document_lang_follows_locale_marker() -> None:
    """`<html lang>` выставляется из `data-locale`, а не только при компиляции."""
    from src.ui_reflex.chat.share_components import shared_page  # noqa: PLC0415 - отдельная страница

    root = Path(__file__).resolve().parents[3]
    script = (root / 'assets' / 'lang.js').read_text(encoding='utf-8')

    assert 'data-locale' in _render_text(workspace_page())
    assert 'data-locale' in _render_text(shared_page())
    assert 'SharedChatState.locale' in _render_text(shared_page()) or 'shared_chat_state' in _render_text(shared_page())
    assert "document.documentElement.setAttribute('lang'" in script
    assert "getAttribute('lang') !== value" in script
    assert "'[data-locale]'" in script


def test_principal_locale_defaults_to_ru_and_follows_session() -> None:
    """Аноним и битая сессия — RU; проверенный DTO приносит язык аккаунта."""
    state = _state(PrincipalState)

    assert state.locale == DEFAULT_LOCALE
    state._apply(_session('en'))
    assert state.locale == 'en'
    state._clear()
    assert state.locale == DEFAULT_LOCALE
    state._apply(_session('de'))
    assert state.locale == DEFAULT_LOCALE, 'неизвестная локаль сводится к RU, а не попадает в состояние'


async def test_sync_locale_mirrors_i18n_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Зеркало подписей следует за языком principal, а не живёт отдельной жизнью."""
    state = _state(PrincipalState)
    state._apply(_session('en'))
    i18n = _state(I18nState)

    async def _get_state(_: Any, __: type[Any]) -> Any:
        return i18n

    monkeypatch.setattr(PrincipalState, 'get_state', _get_state)

    await state._sync_locale()

    assert i18n.locale == 'en'
    assert i18n.messages == CATALOGS['en']


async def test_set_locale_persists_for_session_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переключатель пишет локаль владельцу из сессии и обновляет оба зеркала."""
    state = _state(WorkspaceState)
    use_case = _LocaleUseCase()
    principal, i18n = _wire(monkeypatch, user_id='usr_session_owner', use_case=use_case)

    await state.set_locale('en')

    assert use_case.calls == [('usr_session_owner', 'en')]
    assert state.locale == 'en'
    assert principal.locale == 'en'
    assert i18n.locale == 'en'
    assert state.notice == CATALOGS['en']['settings.language_saved']


async def test_set_locale_requires_session_and_does_not_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без подтверждённой сессии запись не выполняется и язык не меняется."""
    state = _state(WorkspaceState)
    use_case = _LocaleUseCase()
    principal, i18n = _wire(monkeypatch, user_id='', use_case=use_case)

    await state.set_locale('en')

    assert use_case.calls == []
    assert state.locale == DEFAULT_LOCALE
    assert principal.locale == DEFAULT_LOCALE
    assert i18n.locale == DEFAULT_LOCALE
    assert state.notice == CATALOGS['ru']['auth.required']


async def test_set_locale_translates_application_error_without_switching(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ сценария показывается по коду и не оставляет полупереключённый UI."""
    state = _state(WorkspaceState)
    use_case = _LocaleUseCase(failure=InvalidCommandError('Язык интерфейса должен быть одним из'))
    principal, i18n = _wire(monkeypatch, use_case=use_case)

    await state.set_locale('en')

    assert state.notice == translate_error('invalid_command', 'en', message='Язык интерфейса должен быть одним из')
    assert state.locale == DEFAULT_LOCALE
    assert principal.locale == DEFAULT_LOCALE
    assert i18n.locale == DEFAULT_LOCALE


async def test_set_locale_rejects_unknown_value_before_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неизвестный код языка не доходит до сценария."""
    state = _state(WorkspaceState)
    use_case = _LocaleUseCase()
    _wire(monkeypatch, use_case=use_case)

    await state.set_locale('de')

    assert use_case.calls == []
    assert state.notice == CATALOGS['ru']['settings.language_failed']


def test_locale_switch_lives_only_in_settings() -> None:
    """Второй переключатель языка вне Settings запрещён: маркер живёт в одном файле."""
    root = Path(__file__).resolve().parents[3]
    owners = [
        path
        for path in (root / 'src' / 'ui_reflex').rglob('*.py')
        if 'data-locale-switch' in path.read_text(encoding='utf-8')
    ]

    assert [path.name for path in owners] == ['settings_appearance.py']


def test_settings_renders_both_locale_options() -> None:
    """Карточка языка даёт ровно два варианта и связана с событием сценария."""
    text = _render_text(_settings_content())

    assert 'data-locale-switch' in text
    assert 'data-locale-option' in text
    assert 'set_locale' in text
    assert CATALOGS['ru']['settings.language_title'] not in text, 'подпись приходит из каталога, а не литералом'
