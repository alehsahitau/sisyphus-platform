"""Период батча и дожатие буфера спанов Phoenix.

Проверяется то, что можно доказать без живого коллектора: проброс периода в
`BatchSpanProcessor` через `OTEL_BSP_SCHEDULE_DELAY`, неблокирующий
`flush_tracing()` и отсутствие падения при ошибке экспорта.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import pytest

from src.agent_core.agent_tracing import PhoenixTracingConfig, tracing as tracing_module
from src.agent_core.agent_tracing.tracing import (
    SCHEDULE_DELAY_ENV,
    TracingHandle,
    _apply_schedule_delay,
    _register_provider,
    _start_periodic_flush,
    _stop_periodic_flush,
    flush_tracing,
)
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines


@pytest.fixture(autouse=True)
def _isolated_schedule_delay_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Держать `OTEL_BSP_SCHEDULE_DELAY` в изоляции: код выставляет её сам.

    `monkeypatch.delenv` запоминает исходное значение, поэтому teardown вернёт
    окружение к состоянию до теста, даже если слой его перезаписал.
    """
    monkeypatch.delenv(SCHEDULE_DELAY_ENV, raising=False)


class _FakeProvider:
    """Провайдер с учётом вызовов `force_flush`."""

    def __init__(self, *, delay: float = 0.0, error: type[Exception] | None = None) -> None:
        """Запомнить задержку и ошибку flush."""
        self.calls = 0
        self.timeouts: list[int | None] = []
        self._delay = delay
        self._error = error

    def force_flush(self, timeout_millis: int | None = None) -> bool:
        """Записать вызов и при необходимости упасть."""
        self.calls += 1
        self.timeouts.append(timeout_millis)
        if self._delay:
            time.sleep(self._delay)
        if self._error is not None:
            raise self._error('collector unavailable')
        return True

    def shutdown(self) -> None:
        """Провайдер без собственных ресурсов."""


def _handle(provider: Any, *, config: PhoenixTracingConfig | None = None) -> TracingHandle:
    """Собрать включённый handle трейсинга для подмены модульного состояния."""
    return TracingHandle(
        enabled=True,
        project_name='sisyphus',
        endpoint='http://localhost:6006/v1/traces',
        provider=provider,
        config=config or PhoenixTracingConfig(collector_endpoint='http://localhost:6006'),
    )


def _use_handle(monkeypatch: pytest.MonkeyPatch, handle: TracingHandle | None) -> None:
    """Подменить активный handle слоя трейсинга."""
    monkeypatch.setattr(tracing_module, '_HANDLE', handle)


def test_default_batch_schedule_delay_keeps_sdk_value() -> None:
    """Дефолт остаётся 5000 мс: 15 секунд отправляли бы спаны реже, чем SDK."""
    config = PhoenixTracingConfig()

    assert config.batch_schedule_delay_ms == 5000
    assert config.periodic_flush_interval_ms == 0


def test_batch_schedule_delay_is_configurable_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Оператор может выбрать и более редкий период через переменную конфига."""
    monkeypatch.setenv('PHOENIX_BATCH_SCHEDULE_DELAY_MS', '15000')

    # Конструктор, а не `load()`: кэш уровня класса уже мог быть заполнен
    # конфигом без этой переменной.
    assert PhoenixTracingConfig().batch_schedule_delay_ms == 15000


def test_batch_schedule_delay_rejects_too_small_values() -> None:
    """Период меньше 100 мс превратил бы экспорт в постоянный опрос сети."""
    with pytest.raises(ValueError, match='batch_schedule_delay_ms'):
        PhoenixTracingConfig(batch_schedule_delay_ms=50)


def test_schedule_delay_reaches_batch_processor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переменная OTel действительно управляет периодом SDK-процессора.

    Приватное поле процессора — единственный способ увидеть период: публичного
    доступа к `schedule_delay_millis` у `BatchSpanProcessor` нет.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415 - тяжёлый импорт OTel
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415 - тяжёлый импорт OTel
        InMemorySpanExporter,
    )

    _apply_schedule_delay(PhoenixTracingConfig(batch_schedule_delay_ms=12000))

    processor = BatchSpanProcessor(InMemorySpanExporter())
    try:
        assert processor._batch_processor._schedule_delay_millis == 12000
    finally:
        processor.shutdown()


def test_register_provider_sets_schedule_delay_before_register(monkeypatch: pytest.MonkeyPatch) -> None:
    """Период попадает в env до `register()`: процессор создаётся внутри него."""
    seen: dict[str, Any] = {}

    def _fake_register(**kwargs: Any) -> Any:
        seen['env'] = os.environ.get(SCHEDULE_DELAY_ENV)
        seen['kwargs'] = kwargs
        return _FakeProvider()

    monkeypatch.setattr('phoenix.otel.register', _fake_register)

    _register_provider(PhoenixTracingConfig(batch=True, batch_schedule_delay_ms=9000, mask_spans=False))

    assert seen['env'] == '9000'
    assert seen['kwargs']['batch'] is True


def test_explicit_env_schedule_delay_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явная внешняя переменная не перетирается конфигом (как у CA-сертификата)."""
    monkeypatch.setenv(SCHEDULE_DELAY_ENV, '7000')

    _apply_schedule_delay(PhoenixTracingConfig(batch_schedule_delay_ms=12000))

    assert os.environ[SCHEDULE_DELAY_ENV] == '7000'


async def test_flush_tracing_calls_force_flush_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Терминальный flush доходит до провайдера с таймаутом из конфига."""
    provider = _FakeProvider()
    _use_handle(monkeypatch, _handle(provider, config=PhoenixTracingConfig(flush_timeout_ms=1234)))

    future = flush_tracing()

    assert future is not None
    assert future.result(timeout=5) is True
    assert provider.calls == 1
    assert provider.timeouts == [1234]


async def test_flush_tracing_is_noop_without_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без активного провайдера flush не падает и ничего не запускает."""
    _use_handle(monkeypatch, None)
    assert flush_tracing() is None

    disabled = TracingHandle(enabled=False, project_name='sisyphus', endpoint='http://localhost:6006')
    _use_handle(monkeypatch, disabled)
    assert flush_tracing() is None


async def test_flush_tracing_warns_and_keeps_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка flush остаётся `WARNING` с причиной и не поднимается наружу."""
    provider = _FakeProvider(error=RuntimeError)
    _use_handle(monkeypatch, _handle(provider))
    buf, _ = _capture_json_logs()

    future = flush_tracing()

    assert future is not None
    assert future.result(timeout=5) is False
    warnings = [record for record in _parse_json_lines(buf) if record['level'] == 'WARNING']
    failed = [record for record in warnings if record['message'] == 'принудительный flush трейсов не удался']
    assert len(failed) == 1
    assert failed[0]['reason'] == 'force_flush_error'
    assert failed[0]['error_type'] == 'RuntimeError'
    assert isinstance(failed[0]['duration_ms'], (int, float))


async def test_flush_tracing_does_not_block_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Медленный экспорт не задерживает вызывающую задачу (финал запуска)."""
    provider = _FakeProvider(delay=0.3)
    _use_handle(monkeypatch, _handle(provider))

    started = time.monotonic()
    future = flush_tracing()
    elapsed = time.monotonic() - started

    assert future is not None
    assert elapsed < 0.2
    assert future.result(timeout=5) is True
    assert provider.calls == 1


async def test_flush_tracing_skips_second_request_while_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пока один flush выполняется, второй не ставится в очередь."""
    provider = _FakeProvider(delay=0.3)
    _use_handle(monkeypatch, _handle(provider))

    first = flush_tracing()
    second = flush_tracing()

    assert first is not None
    assert second is None
    assert first.result(timeout=5) is True
    await asyncio.sleep(0)
    assert provider.calls == 1


def test_periodic_flush_runs_and_stops() -> None:
    """Таймер периодического flush работает, пока слой не остановлен."""
    provider = _FakeProvider()
    config = PhoenixTracingConfig(periodic_flush_interval_ms=20, flush_timeout_ms=1000, batch=True)
    handle = _handle(provider, config=config)

    _start_periodic_flush(handle)
    try:
        deadline = time.monotonic() + 2.0
        while provider.calls < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert provider.calls >= 2
    finally:
        _stop_periodic_flush(handle)

    calls_after_stop = provider.calls
    time.sleep(0.06)
    assert provider.calls == calls_after_stop
    assert handle.flush_thread is None
