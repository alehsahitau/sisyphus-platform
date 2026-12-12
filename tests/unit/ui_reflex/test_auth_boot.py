# mypy: disable-error-code="call-arg,operator"
"""Первый кадр UI: сессия проверена до показа оболочки или карточки входа.

Пререндер HTML не знает cookie-сессию, поэтому `authenticated=False` в нём
означает «ещё не проверено», а не «аноним». Тесты держат три контракта,
которые убирают мигание формой входа: флаг `auth_checked`, нейтральный
boot-кадр вместо чужого экрана и его изоляцию от подсказки палитры.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from reflex.istate.data import PageData, RouterData

from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.ui_reflex.auth.state import PrincipalState, reset_session_checks
from src.ui_reflex.workspace.components.shell import _boot_page, workspace_page

if TYPE_CHECKING:
    from collections.abc import Iterator

    import reflex as rx

_USER = 'usr_auth_boot'


@pytest.fixture(autouse=True)
def _clean_session_cache() -> Iterator[None]:
    """Кэш подтверждений модульный: тест не должен зависеть от предыдущего."""
    reset_session_checks()
    yield
    reset_session_checks()


def _state() -> PrincipalState:
    return PrincipalState(_reflex_internal_init=True, init_substates=False)


def _route_state() -> PrincipalState:
    """Состояние с пустыми query-параметрами страницы, как при обычной загрузке."""
    state = _state()
    state.router = RouterData(_page=PageData(params={}))
    return state


def _session() -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id=_USER,
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
    )


def _async_result(value: Any) -> Any:
    async def _resolve(_: str) -> Any:
        return value

    return _resolve


def _async_raise(exc: BaseException) -> Any:
    async def _resolve(_: str) -> Any:
        raise exc

    return _resolve


def _container(*, resolve: Any, ready_raises: BaseException | None = None) -> Any:
    async def ensure_ready(**_: Any) -> None:
        if ready_raises is not None:
            raise ready_raises

    return SimpleNamespace(
        ensure_runtime_ready=ensure_ready,
        register_user_use_case=SimpleNamespace(enabled=False),
        auth_service=SimpleNamespace(resolve=resolve),
    )


def _install(monkeypatch: pytest.MonkeyPatch, container: Any) -> None:
    monkeypatch.setattr('src.ui_reflex.auth.state.get_app_container', lambda: container)


def _texts(node: Any) -> Iterator[str]:
    """Все строки дерева компонента: props, атрибуты и `Var`-выражения."""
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


def _markup(node: Any) -> str:
    return '\n'.join(_texts(node))


def _render(component: rx.Component) -> str:
    return _markup(component.render())


def test_auth_checked_is_false_until_the_session_is_looked_at() -> None:
    """До проверки флаг не выставлен: пререндер не выдаёт себя за ответ."""
    assert _state().auth_checked is False


async def test_on_load_marks_session_checked_for_valid_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверенная сессия публикует principal и снимает boot-кадр."""
    # Arrange
    state = _route_state()
    state._token = 'tok-on-load'  # noqa: S105 - тестовый токен
    _install(monkeypatch, _container(resolve=_async_result(_session())))

    # Act
    await state.on_load()

    # Assert
    assert state.authenticated is True
    assert state.auth_checked is True


async def test_on_load_marks_session_checked_for_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без токена решение «аноним» тоже принято: карточка входа не ждёт дальше."""
    # Arrange
    state = _route_state()
    _install(monkeypatch, _container(resolve=_async_result(None)))

    # Act
    await state.on_load()

    # Assert
    assert state.authenticated is False
    assert state.auth_checked is True


async def test_on_load_marks_session_checked_when_runtime_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ранний выход с ошибкой рантайма не оставляет пользователя на скелетоне."""
    # Arrange
    state = _route_state()
    _install(monkeypatch, _container(resolve=_async_result(None), ready_raises=RuntimeError('pg down')))

    # Act
    await state.on_load()

    # Assert
    assert state.login_error
    assert state.auth_checked is True


async def test_ensure_valid_marks_session_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторная проверка сессии подтверждает флаг и на успехе."""
    # Arrange
    state = _route_state()
    state._token = 'tok-ensure'  # noqa: S105 - тестовый токен
    _install(monkeypatch, _container(resolve=_async_result(_session())))

    # Act
    user_id = await state.ensure_valid()

    # Assert
    assert user_id == _USER
    assert state.auth_checked is True


async def test_ensure_valid_marks_session_checked_when_revoked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отозванная сессия закрывает доступ, но проверка считается выполненной."""
    # Arrange
    state = _route_state()
    state._token = 'tok-revoked'  # noqa: S105 - тестовый токен
    _install(monkeypatch, _container(resolve=_async_result(None)))

    # Act
    user_id = await state.ensure_valid()

    # Assert
    assert user_id == ''
    assert state.authenticated is False
    assert state.auth_checked is True


async def test_ensure_valid_marks_session_checked_when_resolution_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой БД при проверке — тоже решение: boot-кадр не остаётся навсегда."""
    # Arrange
    state = _route_state()
    state._token = 'tok-broken'  # noqa: S105 - тестовый токен
    _install(monkeypatch, _container(resolve=_async_raise(RuntimeError('db down'))))

    # Act
    user_id = await state.ensure_valid()

    # Assert
    assert user_id == ''
    assert state.auth_checked is True


def test_workspace_page_waits_for_session_check() -> None:
    """Внешняя ветка страницы — `auth_checked`, а не `authenticated`."""
    # Act
    tree = workspace_page().render()

    # Assert
    outer = tree['children'][0]
    assert outer['cond_state'].endswith('principal_state.auth_checked_rx_state_')
    assert 'data-boot' in _markup(outer['false_value'])
    assert 'auth-field-username' in _markup(outer['true_value'])


def test_workspace_page_keeps_authenticated_branch_inside_the_check() -> None:
    """После проверки решает `authenticated`: оболочка либо карточка входа."""
    # Act
    tree = workspace_page().render()

    # Assert
    inner = tree['children'][0]['true_value']['children'][0]
    assert inner['cond_state'].endswith('principal_state.authenticated_rx_state_')
    assert 'data-nav' in _markup(inner['true_value'])
    assert 'auth-field-username' in _markup(inner['false_value'])


def test_boot_page_carries_no_shell_or_palette_contract() -> None:
    """Boot-кадр не публикует навигацию, локаль и палитру: это чужие данные."""
    # Act
    markup = _render(_boot_page())

    # Assert
    assert '"data-boot":"true"' in markup
    assert 'role:"status"' in markup
    assert '"aria-busy":"true"' in markup
    assert 'common.loading' in markup
    assert 'var(--sis-surface-page)' in markup
    assert 'data-nav' not in markup
    assert 'data-palette' not in markup
    assert 'data-locale' not in markup
    assert 'RadixThemesSkeleton' in markup
