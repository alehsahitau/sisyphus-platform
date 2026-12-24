"""Контракт единого ACI-envelope инструментов: форма, статусы и логирование отказов."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage

from src.agent_core.agents.middlewares.loop_guard import LoopGuardMiddleware, reset_loop_guard
from src.agent_core.mcp.client import MCPCallResult
from src.agent_core.mcp.tools import mcp_error_envelope, mcp_result_envelope
from src.application.shared.envelope import ENVELOPE_KEYS, ERROR_ENVELOPE_KEYS
from src.application.shared.operations import operation_error
from src.bootstrap.tools.file_memory_tools import build_file_memory_tools
from src.bootstrap.tools.tool_envelope import fail_envelope, ok_envelope
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines


def _assert_success_shape(envelope: dict[str, Any]) -> None:
    assert set(envelope) == set(ENVELOPE_KEYS)
    assert envelope['status'] in {'ok', 'degraded'}
    assert 'error_code' in envelope
    assert 'hint' in envelope


def _assert_error_shape(envelope: dict[str, Any]) -> None:
    assert set(envelope) == set(ERROR_ENVELOPE_KEYS)
    assert envelope['status'] in {'error', 'unavailable', 'denied'}
    assert isinstance(envelope['error_code'], str)
    assert envelope['error_code']
    assert 'hint' in envelope
    assert isinstance(envelope['message'], str)
    assert envelope['message']


def _loop_guard_envelope() -> dict[str, Any]:
    guard = LoopGuardMiddleware(threshold=2)
    request = ToolCallRequest(
        tool_call={
            'name': 'search_memory',
            'args': {'query': 'summary'},
            'id': 'call-contract',
            'type': 'tool_call',
        },
        tool=None,
        state={},
        runtime=cast(
            'Any',
            SimpleNamespace(
                config={'configurable': {'thread_id': 'thread-1', 'run_id': 'run-1', 'agent_scope': 'root'}}
            ),
        ),
    )

    def _handler(_request: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content='ok', tool_call_id='call-contract', name='tool')

    guard.wrap_tool_call(request, _handler)
    blocked = guard.wrap_tool_call(request, _handler)

    assert isinstance(blocked, ToolMessage)
    return cast('dict[str, Any]', json.loads(str(blocked.content)))


def test_dict_builders_share_one_envelope_shape() -> None:
    """Успех и отказ dict-инструментов имеют общий набор ключей и статусов."""
    # Arrange
    reset_loop_guard()

    # Act
    ok_payload = ok_envelope({'value': 1}, provenance={'source': 'test'}, hint='подсказка')
    degraded_payload = ok_envelope(
        {'items': []},
        provenance={'source': 'test'},
        status='degraded',
        error_code='read_disabled',
        hint='ограничение',
    )
    fail_payload = fail_envelope('internal', 'сбой', hint='подсказка')
    operation_payload = operation_error('operation_in_progress', 'занято', retryable=True)
    mcp_error = cast('dict[str, Any]', json.loads(mcp_error_envelope('denied', 'нет доступа', retryable=False)))
    mcp_ok = cast('dict[str, Any]', json.loads(mcp_result_envelope('echo', 'echo', MCPCallResult(text='ok'))))
    loop_payload = _loop_guard_envelope()

    # Assert
    for envelope in (ok_payload, degraded_payload, mcp_ok):
        _assert_success_shape(envelope)
    for envelope in (fail_payload, operation_payload, mcp_error, loop_payload):
        _assert_error_shape(envelope)
    assert ok_payload['status'] == 'ok'
    assert ok_payload['error_code'] is None
    assert degraded_payload['status'] == 'degraded'
    assert degraded_payload['error_code'] == 'read_disabled'
    assert operation_payload['status'] == 'error'
    assert operation_payload['retryable'] is True
    assert loop_payload['error_code'] == 'loop_detected'
    assert loop_payload['status'] == 'error'


async def test_memory_tool_rejection_matches_envelope_and_alert_logging() -> None:
    """Отказ инструмента памяти идёт через общий builder и пишет WARNING с tool_name."""
    # Arrange
    clear_log_context()
    buf, _ = _capture_json_logs()
    tool = cast(
        'Any',
        {item.name: item for item in build_file_memory_tools(workspace=None, inbox=None)}['search_memory'],
    )

    # Act
    envelope = await tool.ainvoke({'query': ''}, config={'configurable': {}})

    # Assert
    _assert_error_shape(envelope)
    assert envelope['status'] == 'denied'
    assert envelope['error_code'] == 'unauthenticated'
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'инструмент вернул ошибку']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['error_code'] == 'unauthenticated'
    assert records[0]['tool_name'] == 'search_memory'


async def test_disabled_file_memory_tools_return_degraded_envelopes() -> None:
    """При выключенной файловой памяти инструменты не падают, а честно деградируют."""
    # Arrange
    tools = {item.name: item for item in build_file_memory_tools(workspace=None, inbox=None)}
    config: Any = {'configurable': {'user_id': 'usr-disabled', 'run_id': 'run-1'}}

    # Act
    search = await tools['search_memory'].ainvoke({'query': 'Python'}, config=config)
    note = await tools['propose_memory_note'].ainvoke({'text': 'Запомнить цель'}, config=config)

    # Assert
    assert search['status'] == 'degraded'
    assert search['error_code'] == 'disabled'
    assert search['data']['degradation_status'] == 'disabled'
    assert note['status'] == 'degraded'
    assert note['error_code'] == 'disabled'
    assert note['data']['status'] == 'disabled'
