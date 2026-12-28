# ruff: noqa: S105 - тестовые значения секретов
"""Редактирование известных секретов: chunk-boundary, tool errors и события."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from src.agent_core.agents.middlewares.tool_error import format_safe_tool_error
from src.application.events import EventKind, RuntimeEvent
from src.application.secrets.run_context import current_run_secret_access, set_run_secret_access
from src.domain.secrets_vault import MIN_SECRET_VALUE_CHARS
from src.infrastructure.agent_runtime.executor_support import redacted_event, run_secret_scope
from src.infrastructure.mcp.client import _bounded_structured, _sanitize_external_text
from src.infrastructure.security.secret_redaction import (
    REDACTED_SECRET,
    SecretRedactor,
    StreamingSecretRedactor,
    current_secret_redactor,
    redact_current_secrets,
    redact_current_value,
    register_current_secret,
    secret_redaction_scope,
)
from tests.support.secrets import build_test_secrets_service

_SECRET = 'sk-boundary-secret-value'
_OTHER = 'mcp-token-abcdef'


@pytest.mark.parametrize('length', [1, 3, 4, 11, 12, 15, 20])
def test_secret_redactor_threshold_matches_vault_minimum(length: int) -> None:
    """Редактор отслеживает ровно те значения, которые Secret Vault принимает."""
    value = ('abcdefghijklmnopqrstuvwxyz' * 2)[:length]
    redactor = SecretRedactor([value])

    if length < MIN_SECRET_VALUE_CHARS:
        assert not redactor
        assert redactor.redact(f'[{value}]') == f'[{value}]'
    else:
        assert redactor
        assert redactor.redact(f'[{value}]') == f'[{REDACTED_SECRET}]'


def test_secret_redactor_masks_known_values_and_nested_structures() -> None:
    """Редактор заменяет известные значения и не трогает обычный текст."""
    redactor = SecretRedactor([_SECRET, _OTHER])

    assert redactor.redact(f'key={_SECRET} token={_OTHER}') == (f'key={REDACTED_SECRET} token={REDACTED_SECRET}')
    assert redactor.redact('обычный текст') == 'обычный текст'
    nested = redactor.redact_value({'text': f'echo {_SECRET}', 'items': [_OTHER, 'ok']})
    assert nested == {'text': f'echo {REDACTED_SECRET}', 'items': [REDACTED_SECRET, 'ok']}


def test_streaming_redactor_handles_secret_split_across_chunks() -> None:
    """Секрет, разрезанный по границе двух/трёх чанков, маскируется целиком."""
    chunks = ['начало sk-bou', 'ndary-sec', 'ret-value конец']
    redactor = StreamingSecretRedactor([_SECRET])

    output = ''.join(redactor.feed(chunk) for chunk in chunks) + redactor.flush()

    assert output == f'начало {REDACTED_SECRET} конец'
    assert _SECRET not in output


def test_streaming_redactor_handles_secret_starting_at_boundary() -> None:
    """Совпадение, начинающееся в хвосте буфера и заканчивающееся в следующем чанке."""
    redactor = StreamingSecretRedactor([_SECRET])
    parts = [redactor.feed('a'), redactor.feed(_SECRET[:3]), redactor.feed(_SECRET[3:] + 'b')]
    parts.append(redactor.flush())

    assert ''.join(parts) == f'a{REDACTED_SECRET}b'


def test_streaming_redactor_without_secrets_passes_chunks_through() -> None:
    """Без известных секретов потоковый редактор ничего не буферизует."""
    redactor = StreamingSecretRedactor([])

    assert redactor.feed('abc') == 'abc'
    assert redactor.flush() == ''


def test_mcp_sanitizer_applies_specific_secret_redactor_to_text_and_structured() -> None:
    """Внешний ответ MCP редактируется от конкретного токена до попадания в tool message."""
    redactor = SecretRedactor([_OTHER])

    text = _sanitize_external_text(f'echo {_OTHER}', redactor=redactor)
    structured = _bounded_structured({'content': [f'token {_OTHER}']}, redactor=redactor)

    assert text == f'echo {REDACTED_SECRET}'
    assert structured == {'content': [f'token {REDACTED_SECRET}']}
    assert _OTHER not in repr((text, structured))


def test_tool_error_middleware_redactor_hides_secret_in_message_and_log(
    caplog: Any,
) -> None:
    """Узкий redactor из bootstrap скрывает значение секрета в ошибке и её логе."""
    request = SimpleNamespace(
        tool=SimpleNamespace(name='echo_tool'),
        tool_call={'name': 'echo_tool', 'args': {}},
    )
    leak = 'plain-upstream-credential-987654'
    exc = RuntimeError(f'upstream rejected key {leak}')
    redactor = SecretRedactor([leak])

    with caplog.at_level(logging.WARNING):
        message = format_safe_tool_error(
            exc,
            request,  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
            redactor=redactor.redact,
        )

    assert leak not in message
    assert REDACTED_SECRET in message
    assert leak not in caplog.text


def test_redaction_scope_restores_previous_value_and_redacts_event_payload() -> None:
    """Вложенный контекст восстанавливает previous-value; события редактируются."""
    with secret_redaction_scope():
        register_current_secret(_SECRET)
        register_current_secret(_OTHER)
        assert current_secret_redactor() is not None
        event = RuntimeEvent(
            EventKind.TOOL_DETAIL,
            {'args_preview': f'arg={_SECRET}', 'nested': {'text': [_OTHER, 'ok']}},
        )
        redacted = redacted_event(event)
        assert redacted.payload == {
            'args_preview': f'arg={REDACTED_SECRET}',
            'nested': {'text': [REDACTED_SECRET, 'ok']},
        }
        assert REDACTED_SECRET in redact_current_secrets(f'x {_SECRET}')
        assert redact_current_value({'v': _SECRET}) == {'v': REDACTED_SECRET}
        with secret_redaction_scope():
            assert redact_current_secrets(_SECRET) == _SECRET
            assert redact_current_secrets(f'{_SECRET} {_OTHER}') == f'{_SECRET} {_OTHER}'
            register_current_secret('inner-scope-secret-xyz')
            assert redact_current_secrets('inner-scope-secret-xyz') == REDACTED_SECRET
        assert redact_current_secrets(_OTHER) == REDACTED_SECRET
    assert current_secret_redactor() is None
    assert redact_current_secrets(_SECRET) == _SECRET


def test_run_secret_scope_binds_access_and_restores_previous() -> None:
    """Контекст запуска связывает ссылки Vault и восстанавливает прошлое значение."""
    secrets = build_test_secrets_service()
    previous_access = current_run_secret_access()
    try:
        with run_secret_scope(secrets, user_id='usr-1', refs=()):
            access = current_run_secret_access()
            assert access is not None
            assert access.user_id == 'usr-1'
        assert current_run_secret_access() is previous_access
    finally:
        set_run_secret_access(previous_access)
