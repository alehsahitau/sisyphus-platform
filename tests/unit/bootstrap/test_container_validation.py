"""Неполный `AppContainer` падает при создании с именем незаполненного поля."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from tests.support.container import build_test_container

_MISSING_FIELD = 'не заполнены обязательные поля'


@pytest.mark.parametrize('field', ['registry', 'memory_store', 'persistence_handle', 'run_repository'])
def test_incomplete_container_names_missing_field(field: str) -> None:
    """Сборка не передаёт частичный контейнер в рантайм: ошибка называет поле."""
    container = build_test_container()
    changes: dict[str, Any] = {field: None}

    with pytest.raises(ValueError, match=field):
        dataclasses.replace(container, **changes)


def test_container_validation_lists_all_missing_fields() -> None:
    """Сообщение перечисляет каждое незаполненное обязательное поле."""
    container = build_test_container()
    changes: dict[str, Any] = {'registry': None, 'run_repository': None}

    with pytest.raises(ValueError, match=_MISSING_FIELD) as exc_info:
        dataclasses.replace(container, **changes)

    message = str(exc_info.value)
    assert 'registry' in message
    assert 'run_repository' in message
