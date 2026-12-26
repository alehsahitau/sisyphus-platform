"""Период батча и дожатие буфера спанов Phoenix.

Проверяется то, что можно доказать без живого коллектора: период батча
передаётся в `BatchSpanProcessor` через scoped `OTEL_BSP_SCHEDULE_DELAY` и
восстанавливается после `register()`, неблокирующий `flush_tracing()`,
отсутствие падения при ошибке экспорта, а также shutdown/force-rebuild
провайдера и восстановление уровней логгеров экспортёра.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

import pytest

from src.agent_core.agent_tracing import (
    CollectorHealth,
    CollectorUnavailableError,
    ExporterDescriptor,
    ExporterPlan,
    PhoenixTracingConfig,
    TracingPolicy,
    tracing as tracing_module,
)
from src.agent_core.agent_tracing.tracing import (
    SCHEDULE_DELAY_ENV,
    TracingHandle,
    _register_provider,
    _start_periodic_flush,
    _stop_periodic_flush,
    flush_tracing,
    setup_tracing,
    shutdown_tracing,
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
        self.shutdown_calls = 0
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
        """Запомнить вызов shutdown."""
        self.shutdown_calls += 1


class _LifecycleBackend:
    """Backend с учётом закрытия ресурса и необязательной недоступностью коллектора."""

    id = 'fake'
    display_name = 'Fake'

    def __init__(self, *, unavailable: bool = False) -> None:
        """Запомнить, эмулирует ли probe недоступный коллектор."""
        self.close_calls = 0
        self.resource_open = True
        self._unavailable = unavailable

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Вернуть нейтральное описание exporter'а."""
        del policy
        return ExporterDescriptor(
            endpoint='http://fake-collector/v1/traces',
            project_name='sisyphus',
            display_name=self.display_name,
            backend_id=self.id,
        )

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> Any:
        """Смоделировать autostart-сессию: ресурс открыт, но коллектор недоступен."""
        del policy, descriptor
        if not self._unavailable:
            return None
        return CollectorHealth(endpoint='http://fake-collector/v1/traces', available=False, detail='collector down')

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Подготовить in-memory exporter для enabled-сценариев."""
        del policy, descriptor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415 - тестовый exporter
            InMemorySpanExporter,
        )

        return ExporterPlan(exporter=InMemorySpanExporter())

    async def close(self) -> None:
        """Освободить эмулированный ресурс и записать вызов."""
        self.close_calls += 1
        self.resource_open = False


def _lifecycle_policy(*, enabled: bool = True, required: bool = False, probe: bool = False) -> TracingPolicy:
    """Собрать политику для проверки владения backend'ом без внешних сервисов."""
    return TracingPolicy(
        enabled=enabled,
        backend='fake',
        required=required,
        batch=True,
        probe=probe,
        mask_spans=True,
        capture_content=False,
        quiet_exporter_logs=False,
        instrument_langchain=False,
        auto_instrument=False,
    )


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


def test_pinned_phoenix_batch_processor_accepts_schedule_delay() -> None:
    """Pinned `phoenix.otel.BatchSpanProcessor` принимает `schedule_delay_millis` явно."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415 - тяжёлый импорт OTel
        InMemorySpanExporter,
    )
    from phoenix.otel import BatchSpanProcessor  # noqa: PLC0415 - проверка pinned API

    processor = BatchSpanProcessor(span_exporter=InMemorySpanExporter(), schedule_delay_millis=12000)
    try:
        assert processor._batch_processor._schedule_delay_millis == 12000
    finally:
        processor.shutdown()


def test_register_provider_sets_schedule_delay_during_constructor_and_restores_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Период батча попадает в процессор провайдера и не оставляет env-след."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        lambda descriptor, session=None: InMemorySpanExporter(),
    )

    provider = _register_provider(PhoenixTracingConfig(batch=True, batch_schedule_delay_ms=9000, mask_spans=False))
    try:
        processors = provider._active_span_processor._span_processors
        assert len(processors) == 1
        assert processors[0]._batch_processor._schedule_delay_millis == 9000
        assert SCHEDULE_DELAY_ENV not in os.environ
    finally:
        provider.shutdown()


def test_explicit_env_schedule_delay_wins_and_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явная внешняя переменная не перетирается конфигом и остаётся прежней."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    monkeypatch.setenv(SCHEDULE_DELAY_ENV, '7000')
    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        lambda descriptor, session=None: InMemorySpanExporter(),
    )

    provider = _register_provider(PhoenixTracingConfig(batch=True, batch_schedule_delay_ms=12000, mask_spans=False))
    try:
        processor = provider._active_span_processor._span_processors[0]
        assert processor._batch_processor._schedule_delay_millis == 7000
        assert os.environ[SCHEDULE_DELAY_ENV] == '7000'
    finally:
        provider.shutdown()


@pytest.fixture
def _reset_tracing_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Изолировать модульное состояние трейсинга и уровни логгеров между тестами."""
    monkeypatch.setattr(tracing_module, '_HANDLE', None)
    yield
    monkeypatch.setattr(tracing_module, '_HANDLE', None)


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_two_sequential_setups_restore_env_and_use_own_delays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторный setup с другим delay не наследует env предыдущего запуска."""
    seen_delays: list[int] = []

    def _fake_register(policy: Any, backend: Any, descriptor: Any) -> Any:
        del backend, descriptor
        seen_delays.append(policy.batch_schedule_delay_ms)
        return _FakeProvider()

    monkeypatch.setattr(tracing_module, '_register_provider', _fake_register)
    monkeypatch.setattr(tracing_module, '_instrument', lambda config, provider, *, sink=None: ())
    first = PhoenixTracingConfig(
        enabled=True,
        probe=False,
        batch=True,
        batch_schedule_delay_ms=9000,
        mask_spans=False,
        capture_content=False,
        quiet_exporter_logs=False,
    )
    second = first.model_copy(update={'batch_schedule_delay_ms': 12000})

    await setup_tracing(first, force=True)
    assert SCHEDULE_DELAY_ENV not in os.environ
    await shutdown_tracing()
    assert SCHEDULE_DELAY_ENV not in os.environ
    await setup_tracing(second)
    assert SCHEDULE_DELAY_ENV not in os.environ

    assert seen_delays == [9000, 12000]
    await shutdown_tracing()


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_quiet_exporter_logs_restore_previous_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Приглушение логгера экспортёра снимается при shutdown и force-пересборке."""
    monkeypatch.setattr(tracing_module, '_register_provider', lambda *args, **kwargs: _FakeProvider())
    monkeypatch.setattr(tracing_module, '_instrument', lambda config, provider, *, sink=None: ())
    logger_name = 'test.tracing.quiet_exporter'
    logger = logging.getLogger(logger_name)
    previous = logger.level
    logger.setLevel(logging.WARNING)
    config = PhoenixTracingConfig(
        enabled=True,
        probe=False,
        batch=True,
        mask_spans=False,
        capture_content=False,
        quiet_exporter_logs=True,
        exporter_loggers=(logger_name,),
        exporter_log_level='ERROR',
    )

    try:
        await setup_tracing(config, force=True)
        assert logger.level == logging.ERROR

        rebuilt = config.model_copy(update={'exporter_log_level': 'CRITICAL'})
        await setup_tracing(rebuilt, force=True)
        assert logger.level == logging.CRITICAL

        await shutdown_tracing()
        assert logger.level == logging.WARNING
    finally:
        await shutdown_tracing()
        logger.setLevel(previous)


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_force_setup_shuts_down_old_provider_and_reinstruments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`force=True` закрывает старый provider, снимает и заново ставит инструментацию."""
    providers = [_FakeProvider(), _FakeProvider()]
    seen: list[dict[str, Any]] = []

    def _fake_register(policy: Any, backend: Any, descriptor: Any) -> Any:
        seen.append({'policy': policy, 'backend': backend, 'descriptor': descriptor})
        return providers[len(seen) - 1]

    class _FakeInstrumentor:
        def __init__(self) -> None:
            self._instrumented = False
            self.instrument_calls: list[dict[str, Any]] = []
            self.uninstrument_calls = 0

        @property
        def is_instrumented_by_opentelemetry(self) -> bool:
            return self._instrumented

        def instrument(self, **kwargs: Any) -> None:
            self._instrumented = True
            self.instrument_calls.append(kwargs)

        def uninstrument(self) -> None:
            self._instrumented = False
            self.uninstrument_calls += 1

    instrumentor = _FakeInstrumentor()
    monkeypatch.setattr(tracing_module, '_register_provider', _fake_register)
    monkeypatch.setattr(tracing_module, '_langchain_instrumentor', lambda: instrumentor)
    monkeypatch.setattr(tracing_module, '_openinference_entry_point_instrumentors', lambda: ())
    config = PhoenixTracingConfig(
        enabled=True,
        probe=False,
        batch=True,
        mask_spans=False,
        capture_content=False,
        quiet_exporter_logs=False,
        instrument_langchain=True,
    )

    await setup_tracing(config, force=True)
    assert len(seen) == 1
    assert seen[0]['backend'].id == 'phoenix'
    assert seen[0]['descriptor'].endpoint == config.traces_url
    assert len(instrumentor.instrument_calls) == 1
    await setup_tracing(config, force=True)
    assert len(seen) == 2
    assert providers[0].shutdown_calls >= 1
    assert instrumentor.uninstrument_calls == 1
    assert len(instrumentor.instrument_calls) == 2
    assert instrumentor.instrument_calls[1]['tracer_provider'] is providers[1]
    await shutdown_tracing()
    assert providers[1].shutdown_calls >= 1
    assert instrumentor.uninstrument_calls == 2


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_disabled_handle_keeps_backend_and_closes_once() -> None:
    """Disabled handle сохраняет backend и освобождает его без повторного close."""
    backend = _LifecycleBackend()
    try:
        handle = await setup_tracing(_lifecycle_policy(enabled=False), backend=backend, force=True)

        assert handle.enabled is False
        assert handle.backend is backend
        assert backend.close_calls == 1
        assert backend.resource_open is False
    finally:
        await shutdown_tracing()

    assert backend.close_calls == 1


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_force_and_repeated_setup_close_previous_backend_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Force-пересборка закрывает прежний backend ровно один раз и не трогает чужой."""
    monkeypatch.setattr(tracing_module, '_register_provider', lambda *args, **kwargs: _FakeProvider())
    monkeypatch.setattr(tracing_module, '_instrument', lambda config, provider, *, sink=None: ())
    policy = _lifecycle_policy()
    first = _LifecycleBackend()
    second = _LifecycleBackend()
    foreign = _LifecycleBackend()
    try:
        await setup_tracing(policy, backend=first, force=True)
        assert first.close_calls == 0

        active = await setup_tracing(policy, backend=foreign)
        assert active.backend is first
        assert foreign.close_calls == 0

        await setup_tracing(policy, backend=first, force=True)
        assert first.close_calls == 0

        await setup_tracing(policy, backend=second, force=True)
        assert first.close_calls == 1
        assert second.close_calls == 0
    finally:
        await shutdown_tracing()

    assert second.close_calls == 1


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_unavailable_collector_closes_backend_without_leak() -> None:
    """Недоступный коллектор при optional-старте не оставляет открытый backend."""
    backend = _LifecycleBackend(unavailable=True)
    try:
        handle = await setup_tracing(_lifecycle_policy(probe=True), backend=backend, force=True)

        assert handle.enabled is False
        assert handle.backend is backend
        assert handle.reason == 'collector down'
        assert backend.close_calls == 1
        assert backend.resource_open is False
    finally:
        await shutdown_tracing()

    assert backend.close_calls == 1


@pytest.mark.usefixtures('_reset_tracing_state')
async def test_required_unavailable_collector_closes_backend_before_raising() -> None:
    """При required=True недоступный коллектор закрывает backend до исключения."""
    backend = _LifecycleBackend(unavailable=True)
    policy = _lifecycle_policy(required=True, probe=True)

    with pytest.raises(CollectorUnavailableError):
        await setup_tracing(policy, backend=backend, force=True)

    assert backend.close_calls == 1
    assert backend.resource_open is False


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
