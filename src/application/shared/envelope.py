"""Канонический ACI-envelope инструментов: единая форма успеха и отказа."""

from __future__ import annotations

from typing import Any, Final, Literal

__all__ = ['ENVELOPE_KEYS', 'ERROR_ENVELOPE_KEYS', 'EnvelopeStatus', 'Impact', 'build_envelope']

type EnvelopeStatus = Literal['ok', 'degraded', 'error', 'unavailable', 'denied']
type Impact = Literal['low', 'medium', 'high']

#: Обязательные ключи любого envelope; контрактный тест сверяет сборщики с этим набором.
ENVELOPE_KEYS: Final[tuple[str, ...]] = (
    'status',
    'data',
    'error_code',
    'retryable',
    'impact',
    'alternatives',
    'hint',
    'warnings',
    'truncated',
    'next_cursor',
    'provenance',
    'artifact_ref',
)
#: Отказ дополнительно несёт текст для модели; успешный envelope его не содержит.
ERROR_ENVELOPE_KEYS: Final[tuple[str, ...]] = (*ENVELOPE_KEYS, 'message')


def build_envelope(  # noqa: PLR0913 - полный набор полей ACI-envelope
    *,
    status: EnvelopeStatus,
    data: dict[str, Any] | None = None,
    error_code: str | None = None,
    retryable: bool = False,
    impact: Impact | None = None,
    alternatives: list[str] | None = None,
    hint: str | None = None,
    message: str | None = None,
    warnings: list[str] | None = None,
    truncated: bool = False,
    next_cursor: str | None = None,
    provenance: dict[str, Any] | None = None,
    artifact_ref: str | None = None,
) -> dict[str, Any]:
    """Собрать envelope с единым набором полей; `message` добавляется только при отказе."""
    envelope: dict[str, Any] = {
        'status': status,
        'data': data,
        'error_code': error_code,
        'retryable': retryable,
        'impact': impact,
        'alternatives': alternatives,
        'hint': hint,
        'warnings': warnings or [],
        'truncated': truncated,
        'next_cursor': next_cursor,
        'provenance': provenance or {},
        'artifact_ref': artifact_ref,
    }
    if message is not None:
        envelope['message'] = message
    return envelope
