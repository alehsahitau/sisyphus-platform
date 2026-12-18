"""Схема оформления в UI: атрибут оболочки, переключатель и запись в профиль."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import InvalidCommandError
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.value_objects import OnboardingStatus
from src.ui_reflex.app import app as reflex_app
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.design.layout import UI
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components.settings import _settings_content
from src.ui_reflex.workspace.components.shell import workspace_page
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    from collections.abc import Iterator

    import reflex as rx

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = (_ROOT / 'assets' / 'palette.js').read_text(encoding='utf-8')
_USER = 'usr_palette_owner'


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


def _render(component: rx.Component) -> str:
    return '\n'.join(_texts(component.render()))


def _state(cls: type[Any]) -> Any:
    return cls(_reflex_internal_init=True, init_substates=False)


def _session(palette: str | None) -> AuthenticatedSessionDTO:
    return AuthenticatedSessionDTO(
        user_id=_USER,
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.ONBOARDED,
        palette=palette,
    )


class _PaletteUseCase:
    """Фейк записи схемы: фиксирует владельца и значение."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._failure = failure

    async def execute(self, *, user_id: str, palette: str) -> None:
        if self._failure is not None:
            raise self._failure
        self.calls.append((user_id, palette))


def _wire(monkeypatch: pytest.MonkeyPatch, *, user_id: str = _USER, use_case: Any = None) -> Any:
    """Подменить контейнер и `get_state` на principal с заданной сессией."""
    principal = SimpleNamespace(palette=UI.default_palette)

    async def _ensure_valid() -> str:
        return user_id

    principal.ensure_valid = _ensure_valid
    container = SimpleNamespace(set_palette_use_case=use_case or _PaletteUseCase())

    async def _get_state(self: Any, cls: type[Any]) -> Any:
        return principal

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', lambda: container)
    return principal


def test_shell_exposes_palette_attribute() -> None:
    """Активная схема приходит в DOM атрибутом, а `palette.js` переносит её на `<html>`."""
    assert 'data-palette' in _render(workspace_page())


def test_settings_render_every_shipped_palette() -> None:
    """Переключатель строится из конфигурации: каждая схема получает сегмент."""
    # Arrange / Act
    markup = _render(_settings_content())

    # Assert
    assert 'data-palette-switch' in markup
    for name in UI.palettes:
        assert 'data-palette-option' in markup
        assert name in markup


def test_script_contract_matches_the_state_attribute() -> None:
    """Скрипт читает тот же атрибут, применяет его к `<html>` и помнит выбор."""
    assert '[data-palette]' in _SCRIPT
    assert "setAttribute('data-sis-palette'" in _SCRIPT
    assert 'sis-palette' in _SCRIPT
    assert 'data-accent-color' in _SCRIPT
    assert 'document.body' in _SCRIPT
    assert 'getItem(STORAGE_KEY) === value' in _SCRIPT


def test_palette_head_tags_are_raw_scripts_in_the_first_frame() -> None:
    """Карта и `palette.js` стоят в `<head>` сырыми тегами, карта — раньше.

    `rx.script` оборачивает тег в Helmet: он появляется только после
    монтирования React, поэтому первый кадр остаётся со схемой поставки.
    """
    # Arrange: head-теги в том порядке, в каком их получит документ.
    heads = [component.render() for component in reflex_app.head_components]

    # Act
    map_index = next(index for index, head in enumerate(heads) if '__sisPalettes' in str(head))
    script_index = next(index for index, head in enumerate(heads) if '/palette.js' in str(head))

    # Assert
    assert heads[map_index]['name'] == '"script"'
    assert heads[script_index]['name'] == '"script"'
    assert map_index < script_index


def test_palette_attribute_observer_ignores_dom_structure() -> None:
    """Оболочка приходит новым узлом: нужен `childList`, а не только атрибут.

    Атрибут, выставленный до вставки узла, не даёт attribute-мутацию, поэтому
    наблюдатель без `childList` пропускал первый кадр после гидратации.
    """
    # Act
    block = re.search(r'observer\.observe\(document\.documentElement, \{(?P<options>[^}]*)\}', _SCRIPT)

    # Assert
    assert block is not None
    assert 'childList: true' in block.group('options')
    assert "attributeFilter: ['data-palette']" in block.group('options')


def test_palette_script_survives_execution_from_head() -> None:
    """Скрипт запускается до разбора `body`: портал-наблюдатель ждёт корень."""
    assert 'if (document.body)' in _SCRIPT
    assert "addEventListener('DOMContentLoaded', watchPortals)" in _SCRIPT


async def test_set_palette_persists_for_session_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выбор пишется владельцу из сессии и обновляет principal без reload."""
    # Arrange
    state = _state(WorkspaceState)
    use_case = _PaletteUseCase()
    principal = _wire(monkeypatch, user_id='usr_session_owner', use_case=use_case)

    # Act
    await state.set_palette('graphite')

    # Assert
    assert use_case.calls == [('usr_session_owner', 'graphite')]
    assert principal.palette == 'graphite'
    assert state.notice == CATALOGS[state.locale]['settings.palette_saved']


async def test_set_palette_requires_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без подтверждённой сессии схема не меняется и остаётся схемой поставки."""
    state = _state(WorkspaceState)
    use_case = _PaletteUseCase()
    principal = _wire(monkeypatch, user_id='', use_case=use_case)

    await state.set_palette('graphite')

    assert use_case.calls == []
    assert principal.palette == UI.default_palette
    assert state.notice == CATALOGS[state.locale]['auth.required']


async def test_set_palette_rejection_does_not_change_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ сценария не оставляет полупереключённый интерфейс."""
    state = _state(WorkspaceState)
    use_case = _PaletteUseCase(failure=InvalidCommandError('Схема оформления должна быть одной из'))
    principal = _wire(monkeypatch, use_case=use_case)

    await state.set_palette('neon')

    assert principal.palette == UI.default_palette
    assert state.notice


@pytest.mark.parametrize('stored', [None, '', 'graphite', 'removed'])
def test_principal_normalizes_stored_palette(stored: str | None) -> None:
    """Неизвестная или удалённая схема не оставляет интерфейс без цветов."""
    principal = _state(PrincipalState)

    principal._apply(_session(stored))

    expected = 'graphite' if stored == 'graphite' else UI.default_palette
    assert principal.palette == expected
