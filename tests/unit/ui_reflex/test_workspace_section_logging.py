# ty: ignore[unknown-argument]
"""Логи workspace-секций: владелец и действие в `extra`, без секретов.

Проверяются существующие уровни и сообщения: правка добавляет корреляционные
поля `user_id`/`action`, но не меняет событие и не расширяет состав данных.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from tests.unit.ui_reflex.memory_support import FakeMemoryFacade, make_container

from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.sections import mcp, memory
from src.ui_reflex.workspace.sections._common import locale_of

if TYPE_CHECKING:
    import pytest

_USER = 'usr_logs'


async def _noop() -> None:
    return None


def _last_record(caplog: pytest.LogCaptureFixture, logger_name: str) -> logging.LogRecord:
    records = [record for record in caplog.records if record.name == logger_name]
    assert records, [record.name for record in caplog.records]
    return records[-1]


class _FailingMcpChange:
    """Фейк мутаций MCP: любое действие падает."""

    async def add_server(self, command: Any) -> Any:
        del command
        raise RuntimeError('mcp down')

    async def set_tool_enabled(self, command: Any) -> Any:
        del command
        raise RuntimeError('mcp down')


async def test_mcp_add_server_logs_user_action_and_hides_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отказ добавления MCP несёт владельца и действие, но не секрет формы."""
    # Arrange
    view = cast(
        'Any',
        SimpleNamespace(mcp_notice='', mcp_notice_kind='info', _mcp_tokens={}, locale='ru'),
    )
    container = cast('Any', SimpleNamespace(user_mcp_change_service=_FailingMcpChange()))
    secret = 'mcp-secret-token'  # noqa: S105 - тестовое значение, проверяется отсутствие в логе
    caplog.set_level(logging.ERROR, logger=mcp._log.name)

    # Act
    await mcp.add_server(
        view,
        container,
        user_id=_USER,
        form_data={'name': 'example', 'url': 'https://mcp.example.test', 'token': secret},
        reload=_noop,
    )

    # Assert
    record = _last_record(caplog, mcp._log.name)
    assert record.levelno == logging.ERROR
    assert record.getMessage() == 'workspace: MCP-операция не выполнена'
    assert record.__dict__['user_id'] == _USER
    assert record.__dict__['action'] == 'add_server'
    assert record.__dict__['error_type'] == 'RuntimeError'
    assert secret not in caplog.text
    assert secret not in repr(record.__dict__)


async def test_mcp_apply_logs_user_and_action(caplog: pytest.LogCaptureFixture) -> None:
    """Общая мутация MCP передаёт своё действие в лог отказа."""
    # Arrange
    view = cast(
        'Any',
        SimpleNamespace(mcp_notice='', mcp_notice_kind='info', _mcp_tokens={}, locale='ru'),
    )
    container = cast('Any', SimpleNamespace(user_mcp_change_service=_FailingMcpChange()))
    caplog.set_level(logging.ERROR, logger=mcp._log.name)

    # Act
    await mcp.toggle_tool(
        view,
        container,
        user_id=_USER,
        server_id='srv-1',
        tool_name='search',
        enabled='1',
        reload=_noop,
    )

    # Assert
    record = _last_record(caplog, mcp._log.name)
    assert record.levelno == logging.ERROR
    assert record.__dict__['user_id'] == _USER
    assert record.__dict__['action'] == 'toggle_tool'


def _memory_state() -> MemoryState:
    state = MemoryState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    return state


async def test_memory_load_failure_logs_user_and_action(caplog: pytest.LogCaptureFixture) -> None:
    """Отказ чтения памяти содержит владельца и действие в WARNING."""
    # Arrange
    view = _memory_state()
    facade = FakeMemoryFacade()
    facade.failures['overview'] = RuntimeError('memory down')
    container = cast('Any', make_container(facade=facade))
    caplog.set_level(logging.WARNING, logger=memory._log.name)

    # Act
    await memory.load_memory_section(view, container, user_id=_USER)

    # Assert
    record = _last_record(caplog, memory._log.name)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == 'workspace: память не прочитана'
    assert record.__dict__['user_id'] == _USER
    assert record.__dict__['action'] == 'load_overview'
    assert record.__dict__['error_type'] == 'RuntimeError'


async def test_memory_save_failure_logs_user_and_action(caplog: pytest.LogCaptureFixture) -> None:
    """Отказ сохранения файла памяти фиксирует владельца и действие в ERROR."""
    # Arrange
    view = _memory_state()
    view.memory_enabled = True
    view.memory_editor_is_new = True
    view.memory_editor_path = 'notes/goals.md'
    view.memory_editor_content = 'Цели'
    facade = FakeMemoryFacade()
    facade.failures['save_file'] = RuntimeError('s3 down')
    container = cast('Any', make_container(facade=facade))
    caplog.set_level(logging.ERROR, logger=memory._log.name)

    # Act
    await memory.save_file(view, container, user_id=_USER)

    # Assert
    record = _last_record(caplog, memory._log.name)
    assert record.levelno == logging.ERROR
    assert record.getMessage() == 'workspace: операция с памятью не выполнена'
    assert record.__dict__['user_id'] == _USER
    assert record.__dict__['action'] == 'save_file'
    assert record.__dict__['error_type'] == 'RuntimeError'


async def test_memory_forget_all_logs_user_and_action(caplog: pytest.LogCaptureFixture) -> None:
    """Успешная очистка памяти фиксирует владельца и действие в INFO."""
    # Arrange
    view = _memory_state()
    view.memory_enabled = True
    container = cast('Any', make_container())
    caplog.set_level(logging.INFO, logger=memory._log.name)

    # Act
    await memory.forget_all(view, container, user_id=_USER)

    # Assert
    record = _last_record(caplog, memory._log.name)
    assert record.levelno == logging.INFO
    assert record.getMessage() == 'workspace: память пользователя очищена'
    assert record.__dict__['user_id'] == _USER
    assert record.__dict__['action'] == 'forget_all'


def test_sections_reuse_shared_locale_helper() -> None:
    """Дубль `_locale` не возвращается: разделы берут общий `locale_of`."""
    assert mcp.locale_of is locale_of
    assert memory.locale_of is locale_of
    assert not hasattr(mcp, '_locale')
    assert not hasattr(memory, '_locale')
