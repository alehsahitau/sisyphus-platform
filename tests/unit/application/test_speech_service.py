"""Слоты распознавания речи: верхняя граница параллельности без очереди."""

from __future__ import annotations

import pytest

from src.application.speech.service import (
    DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS,
    MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS,
    TranscriptionAdmissionGate,
)


def _gate(max_concurrent: int = DEFAULT_MAX_CONCURRENT_TRANSCRIPTIONS) -> TranscriptionAdmissionGate:
    return TranscriptionAdmissionGate(max_concurrent=max_concurrent)


def test_default_single_slot_refuses_extra_acquire_and_recovers_after_release() -> None:
    """По умолчанию активен один слот; освобождение возвращает возможность входа."""
    gate = _gate()

    assert gate.max_concurrent == 1
    assert gate.active == 0
    assert gate.try_acquire() is True
    assert gate.active == 1
    assert gate.try_acquire() is False
    assert gate.active == 1

    gate.release()
    assert gate.active == 0
    assert gate.try_acquire() is True
    gate.release()


def test_configured_limit_allows_exactly_that_many_active() -> None:
    """Настраиваемый предел допускает ровно N слотов, следующий получает отказ."""
    gate = _gate(max_concurrent=MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS)

    assert [gate.try_acquire() for _ in range(gate.max_concurrent)] == [True] * gate.max_concurrent
    assert gate.try_acquire() is False
    assert gate.active == gate.max_concurrent

    for _ in range(gate.max_concurrent):
        gate.release()
    assert gate.active == 0


@pytest.mark.parametrize('max_concurrent', [0, -1, MAX_ALLOWED_CONCURRENT_TRANSCRIPTIONS + 1])
def test_out_of_bounds_concurrency_is_rejected(max_concurrent: int) -> None:
    """Ноль и выход за разумный предел — ошибка конфигурации слотов."""
    with pytest.raises(ValueError, match='max_concurrent'):
        _gate(max_concurrent)


def test_release_without_acquire_is_invariant_error() -> None:
    """Освобождение незанятого слота не маскируется молчаливым no-op."""
    gate = _gate()

    with pytest.raises(RuntimeError, match='незанятого'):
        gate.release()


def test_busy_retry_after_is_positive_hint() -> None:
    """HTTP-граница получает положительный `Retry-After` для занятого слота."""
    assert _gate().busy_retry_after_seconds >= 1
