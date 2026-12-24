"""Единый контракт корреляции и маскирования metadata/логов/спанов."""

from __future__ import annotations

import json

from src.agent_core.agent_tracing.context import _sanitize_trace_metadata
from src.agent_core.agent_tracing.masking import (
    _mask_json_metadata_preserving_ids,
    _masked_attributes,
)
from src.infrastructure.logging import (
    CORRELATION_KEYS,
    get_logger,
    mask_json_metadata_preserving_correlation,
    mask_mapping_preserving_correlation,
)
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines


def _metadata() -> dict[str, object]:
    """Собрать словарь со всеми корреляционными полями, секретом и PII."""
    return {
        'session_id': 'sess-1',
        'thread_id': 'thread-1',
        'user_id': 'user-1',
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'worker_id': 'worker-1',
        'agent': 'assistant',
        'email': 'ivan@example.com',
        'api_key': 'sk-1234567890abcdef1234567890abcdef',
        'nested': {'token': 'hidden-token', 'note': 'тел +7 999 123-45-67'},
    }


def test_shared_mapping_masking_preserves_correlation_and_masks_secrets() -> None:
    """Общий helper сохраняет все корреляционные ключи и маскирует секреты/PII."""
    masked = mask_mapping_preserving_correlation(_metadata())

    for key in CORRELATION_KEYS:
        assert masked[key] == _metadata()[key]
    assert masked['email'] == '<EMAIL>'
    assert masked['api_key'] == '<SECRET>'
    assert masked['nested'] == {'token': '<SECRET>', 'note': 'тел <PHONE>'}


def test_shared_json_metadata_masking_keeps_run_id_and_masks_secrets() -> None:
    """JSON `metadata` спана сохраняет имя `run_id`, не превращая его в `<SECRET>`."""
    raw = json.dumps(_metadata(), ensure_ascii=False)

    parsed = json.loads(mask_json_metadata_preserving_correlation(raw))

    assert parsed['run_id'] == 'run-1'
    assert parsed['session_id'] == 'sess-1'
    assert parsed['api_key'] == '<SECRET>'
    assert parsed['email'] == '<EMAIL>'
    assert 'sk-1234567890abcdef' not in json.dumps(parsed)


def test_trace_context_and_span_masker_use_the_same_metadata_contract() -> None:
    """`_sanitize_trace_metadata` и JSON-маскировщик спана дают одинаковый результат."""
    sanitized = _sanitize_trace_metadata(_metadata())
    assert sanitized is not None
    raw_meta = json.dumps(_metadata(), ensure_ascii=False)
    from_span = json.loads(_mask_json_metadata_preserving_ids(raw_meta))

    assert from_span == sanitized
    masked_attrs = _masked_attributes({'metadata': raw_meta, 'user.id': 'user-1'})
    assert json.loads(str(masked_attrs['metadata']))['run_id'] == 'run-1'
    assert str(masked_attrs['user.id']).startswith('sha256:')


def test_logging_filter_preserves_run_id_and_masks_secret_extra() -> None:
    """`MaskingFilter` сохраняет `run_id` и маскирует секреты/PII в extra."""
    buf, _ = _capture_json_logs()
    log = get_logger('test.correlation.masking')
    log.info(
        'событие запуска',
        extra={
            'run_id': 'run-1',
            'session_id': 'sess-1',
            'user_email': 'ivan@example.com',
            'api_key': 'sk-1234567890abcdef1234567890abcdef',
        },
    )

    record = next(item for item in _parse_json_lines(buf) if item['message'] == 'событие запуска')
    assert record['run_id'] == 'run-1'
    assert record['session_id'] == 'sess-1'
    assert record['user_email'] == '<EMAIL>'
    assert record['api_key'] == '<SECRET>'
