"""Реестры машинных кодов ошибок: закрытые контракты для UI и клиентов."""

from __future__ import annotations

import pytest

from src.application.errors import (
    API_BOUNDARY_ERROR_CODES,
    SPEECH_REJECTED_CODES,
    SPEECH_REJECTED_HTTP_STATUS,
    SpeechRejectedError,
)
from src.application.events import RUN_TERMINAL_ERROR_CODES
from src.application.tool_events import ERROR_CODES


def test_run_terminal_error_codes_cover_producers() -> None:
    """Коды `run.terminal.error` включают исполнитель, worker, lifecycle и reconcile."""
    assert RUN_TERMINAL_ERROR_CODES
    assert {
        'internal',
        'provider_unavailable',
        'not_found',
        'forbidden',
        'invalid_command',
        'recursion_limit_exceeded',
        'account_deleted',
        'cancelled',
        'approval_expired',
        'input_missing',
        'lease_expired',
        'graph_drained',
        'runtime_contract',
        'proposal_unavailable',
        'proposal_partial',
        'steer_limit',
        'profile_deleted',
    } <= RUN_TERMINAL_ERROR_CODES


def test_api_boundary_error_codes_cover_transport_and_write_rejections() -> None:
    """HTTP-граница отдаёт транспортные коды и отказы write-слоя до сценария."""
    assert API_BOUNDARY_ERROR_CODES
    assert {
        'csrf_rejected',
        'auth_unavailable',
        'invalid_credentials',
        'invalid_request',
        'missing_idempotency_key',
        'invalid_idempotency_key',
        'invalid_json',
        'api_unavailable',
        'cookie_required',
        'payload_too_large',
        'invalid_command',
        'already_resolved',
        'busy',
        'internal',
    } <= API_BOUNDARY_ERROR_CODES


def test_speech_rejected_codes_are_closed_set() -> None:
    """Отказы записи — ровно пять машинных причин."""
    assert {
        'unsupported_audio',
        'too_large',
        'too_long',
        'empty_audio',
        'empty_transcript',
    } == SPEECH_REJECTED_CODES
    assert set(SPEECH_REJECTED_HTTP_STATUS) == SPEECH_REJECTED_CODES


def test_speech_rejected_codes_map_to_http_status_on_instance() -> None:
    """Каждый код отказа записи несёт свой HTTP-статус на экземпляре ошибки."""
    expected = {
        'unsupported_audio': 415,
        'too_large': 413,
        'too_long': 413,
        'empty_audio': 422,
        'empty_transcript': 422,
    }
    assert expected == SPEECH_REJECTED_HTTP_STATUS
    assert SpeechRejectedError.http_status == 422

    for code, status in expected.items():
        error = SpeechRejectedError(code, 'Запись отклонена.')

        assert error.code == code
        assert error.http_status == status

    with pytest.raises(ValueError, match='Неизвестный код'):
        SpeechRejectedError('unknown_code', 'Запись отклонена.')


def test_tool_error_codes_include_new_protective_blocks() -> None:
    """Каталог `tool.error` содержит новые коды предохранителей."""
    assert {'loop_detected', 'screening_blocked', 'internal'} <= ERROR_CODES
