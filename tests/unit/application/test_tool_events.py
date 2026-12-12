"""Контракт payload инструментов: allowlist полей и безопасные значения."""

from __future__ import annotations

import json

from src.application.tool_events import (
    delegation_delta_payload,
    delegation_reasoning_payload,
    delegation_status_payload,
    normalize_error_code,
    sanitize_server_label,
    split_mcp_tool,
    tool_affects,
    tool_detail_payload,
    tool_result_payload,
    tool_start_payload,
)

_START_KEYS = {'call_id', 'tool', 'scope', 'attempt', 'affects', 'server_label'}
_RESULT_KEYS = {*_START_KEYS, 'outcome', 'duration_ms', 'error_code', 'retry'}
_DELEGATION_DELTA_KEYS = {'call_id', 'subagent', 'text', 'seq_in_agent'}
_DELEGATION_REASONING_KEYS = {'call_id', 'subagent', 'text', 'collapsed'}
_DELEGATION_STATUS_KEYS = {'call_id', 'subagent', 'status'}


def test_start_payload_has_only_allowed_fields() -> None:
    """Начало вызова не несёт аргументов и вывода."""
    payload = tool_start_payload(call_id='c1', tool='search_memory')

    assert set(payload) == _START_KEYS
    assert payload['affects'] == 'memory'
    assert payload['attempt'] == 1


def test_result_payload_has_only_allowed_fields() -> None:
    """Завершение вызова ограничено каталогом полей."""
    payload = tool_result_payload(
        call_id='c1',
        tool='search_public_web',
        outcome='ok',
        duration_ms=120,
    )

    assert set(payload) == _RESULT_KEYS
    assert payload['outcome'] == 'ok'
    assert payload['error_code'] == ''
    assert payload['affects'] == 'web_search'


def test_unknown_error_code_is_not_passed_through() -> None:
    """Текст исключения не подменяет код каталога."""
    assert normalize_error_code('Traceback: secret token') == 'internal'
    assert normalize_error_code('source_unavailable') == 'source_unavailable'


def test_mcp_tool_splits_and_gets_external_affect() -> None:
    """MCP-инструмент опознаётся по префиксу и не выдаёт свой сервер как обычный."""
    assert split_mcp_tool('mcp__my_server__lookup') == ('my_server', 'lookup')
    assert split_mcp_tool('search_memory') is None
    assert tool_affects('mcp__my_server__lookup') == 'external_service'
    assert tool_affects('propose_support_issue') == 'support_issue'


def test_server_label_is_sanitized() -> None:
    """Подпись сервера не может быть URL, email или токеном."""
    assert sanitize_server_label('My Server') == 'My Server'
    assert sanitize_server_label('https://evil.example/mcp') == ''
    assert sanitize_server_label('user@example.com') == ''
    assert sanitize_server_label('api_key=abcd') == ''
    assert sanitize_server_label('   ') == ''
    assert len(sanitize_server_label('s' * 80)) == 32


def test_server_label_only_appears_for_mcp() -> None:
    """У обычного инструмента подписи сервера нет."""
    payload = tool_start_payload(call_id='c1', tool='search_memory')
    mcp = tool_start_payload(call_id='c2', tool='mcp__My Server__lookup')

    assert payload['server_label'] == ''
    assert mcp['server_label'] == 'My Server'


def test_payload_is_json_serializable_without_secrets() -> None:
    """Конверт сериализуется и не содержит служебных данных вызова."""
    payload = tool_result_payload(
        call_id='c1',
        tool='fetch_public_document',
        outcome='error',
        duration_ms=10,
        error_code='timeout',
    )

    serialized = json.dumps(payload, ensure_ascii=False)
    assert 'args' not in serialized
    assert 'output' not in serialized
    assert 'http' not in serialized


def test_tool_detail_payload_is_bounded_and_serializable() -> None:
    """Превью detail ограничено по длине и несёт флаги усечения."""
    payload = tool_detail_payload(
        call_id='c1',
        tool='search_public_web',
        args_preview='{"query": "python"}',
        result_preview='x' * 5000,
        preview_format='json',
    )

    assert set(payload) == {
        'call_id',
        'tool',
        'args_preview',
        'result_preview',
        'args_truncated',
        'result_truncated',
        'preview_format',
    }
    assert payload['args_truncated'] is False
    assert payload['result_truncated'] is True
    assert len(payload['result_preview']) < 5000
    json.dumps(payload, ensure_ascii=False)


def test_delegation_delta_payload_keys() -> None:
    """Фрагмент ответа субагента содержит только разрешённые поля."""
    payload = delegation_delta_payload(call_id='call-1', subagent='CV Reviewer', text='Проверяю', seq_in_agent=3)

    assert set(payload) == _DELEGATION_DELTA_KEYS
    assert payload['subagent'] == 'cvreviewer'
    assert payload['seq_in_agent'] == 3
    assert 'description' not in json.dumps(payload, ensure_ascii=False)


def test_delegation_delta_text_is_truncated() -> None:
    """Один чанк не раздувает событие: текст обрезан до 2000 символов."""
    payload = delegation_delta_payload(call_id='call-1', subagent='reviewer', text='я' * 5000, seq_in_agent=0)

    assert len(payload['text']) == 2000


def test_delegation_reasoning_payload_keys() -> None:
    """Reasoning свёрнут по умолчанию и не несёт лишних полей."""
    payload = delegation_reasoning_payload(call_id='call-1', subagent='reviewer', text='думаю' * 1000)

    assert set(payload) == _DELEGATION_REASONING_KEYS
    assert payload['collapsed'] is True
    assert len(payload['text']) == 2000


def test_delegation_status_payload_keys() -> None:
    """Статус ограничен каталогом; неизвестное значение не проходит как есть."""
    running = delegation_status_payload(call_id='call-1', subagent='reviewer', status='running')
    broken = delegation_status_payload(call_id='call-1', subagent='reviewer', status='что-то своё')

    assert set(running) == _DELEGATION_STATUS_KEYS
    assert running['status'] == 'running'
    assert broken['status'] == 'error'
