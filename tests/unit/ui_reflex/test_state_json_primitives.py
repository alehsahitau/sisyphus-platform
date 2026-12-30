"""Контракт `rx.State`: публичные поля — только JSON-примитивы.

Reflex синхронизирует публичные переменные состояния с браузером, а его
сериализация не выражает произвольные объекты Python: не-примитив либо падает
на сериализации, либо молча превращается в строку. Поэтому публичное поле
обязано быть скалярным или контейнером скаляров; объекты рантайма, даты и
множества живут в backend-only полях (`_name`) и в проекции.
"""

from __future__ import annotations

import importlib
import json
import typing
from types import UnionType
from typing import Any, get_args, get_origin

import pytest
import reflex as rx

#: Модули состояний импортируются ради регистрации подклассов `rx.State`.
_STATE_MODULES = (
    'src.ui_reflex.auth.state',
    'src.ui_reflex.chat.share_state',
    'src.ui_reflex.chat.state',
    'src.ui_reflex.i18n.state',
    'src.ui_reflex.workspace.state',
)
for _module in _STATE_MODULES:
    importlib.import_module(_module)

#: Состояния UI-адаптера. Новое состояние проходит тот же контракт, поэтому
#: список — часть договора, а не автопоиск по `src/`.
_EXPECTED_STATES = frozenset(
    {
        'ActivityUiState',
        'AutomationsState',
        'ChatState',
        'CliTokensState',
        'DocsState',
        'GoalsState',
        'I18nState',
        'LlmSettingsState',
        'McpState',
        'MemoryState',
        'NotificationsState',
        'PrincipalState',
        'ResearchTasksState',
        'RunsState',
        'SharedChatState',
        'SupportChatState',
        'WorkspaceState',
    }
)
_PRIMITIVES = (str, int, float, bool, type(None))


def _state_classes() -> list[type[rx.State]]:
    """Все подклассы `rx.State`, объявленные в `src/ui_reflex`.

    Mixin общего диалога — не состояние: у него нет экземпляра в дереве, а
    поля и обработчики копируются наследникам, поэтому он не перечисляется.
    """
    found: list[type[rx.State]] = []
    pending = list(rx.State.__subclasses__())
    while pending:
        candidate = pending.pop()
        pending.extend(candidate.__subclasses__())
        if getattr(candidate, '_mixin', False):
            continue
        if candidate.__module__.startswith('src.ui_reflex'):
            found.append(candidate)
    return sorted(found, key=lambda cls: cls.__name__)


def _is_json_type(annotation: Any) -> bool:
    """Тип описывает значение, которое переживёт `json.dumps` без потерь."""
    if annotation in _PRIMITIVES:
        return True
    if isinstance(annotation, UnionType) or get_origin(annotation) is typing.Union:
        return all(_is_json_type(item) for item in get_args(annotation))
    origin = get_origin(annotation)
    if origin is list:
        return all(_is_json_type(item) for item in get_args(annotation))
    if origin is dict:
        key, value = get_args(annotation)
        return key is str and _is_json_type(value)
    return False


def _default(cls: type[rx.State], name: str) -> Any:
    """Значение по умолчанию публичного поля состояния."""
    field = cls.__fields__[name]
    if field.default_factory is not None:
        return field.default_factory()
    return field.default


@pytest.mark.parametrize(
    ('annotation', 'expected'),
    [
        (str, True),
        (int, True),
        (float, True),
        (bool, True),
        (type(None), True),
        (str | None, True),
        (list[str], True),
        (dict[str, str], True),
        (list[dict[str, str]], True),
        (set[str], False),
        (tuple[int, ...], False),
        (bytes, False),
        (Any, False),
        (dict[str, object], False),
    ],
)
def test_json_type_checker_recognizes_containers(annotation: Any, expected: bool) -> None:
    """Проверка типа сама не вакуумна: контейнеры и запрещённые типы различены."""
    assert _is_json_type(annotation) is expected


def test_state_surface_is_enumerated() -> None:
    """Все состояния UI-адаптера найдены: новое состояние не остаётся вне контракта."""
    assert {cls.__name__ for cls in _state_classes()} == _EXPECTED_STATES


@pytest.mark.parametrize('state_class', _state_classes(), ids=lambda cls: cls.__name__)
def test_public_state_fields_are_json_primitives(state_class: type[rx.State]) -> None:
    """Публичное поле состояния — скаляр или контейнер скаляров, с JSON-дефолтом."""
    hints = typing.get_type_hints(state_class)
    offenders: dict[str, str] = {}
    for name in state_class.__annotations__:
        if name.startswith('_'):
            continue
        annotation = hints[name]
        if not _is_json_type(annotation):
            offenders[name] = str(annotation)
            continue
        try:
            json.dumps(_default(state_class, name))
        except (TypeError, ValueError) as exc:
            offenders[name] = f'{annotation}: {exc}'

    assert offenders == {}, f'{state_class.__name__}: поля не сериализуются в JSON: {offenders}'
