"""Настройка трейсинга Arize Phoenix для агентного ядра.

Публичный вход — `setup_tracing()`: вызывается один раз на старте приложения
(например, в `@cl.on_chat_start` или в lifespan сервиса) и возвращает
`TracingHandle`. Если коллектор не поднят, handle приходит выключенным, и
приложение продолжает работать без спанов.

Инструментируется не отдельный агент, а библиотека: OpenInference оборачивает
callback-manager LangChain, поэтому спаны появляются у всего, что строится
через `create_agent`, включая tool-вызовы и узлы LangGraph.

Example:
    ```python
    from src.agent_core.agent_tracing import setup_tracing, shutdown_tracing

    handle = await setup_tracing()
    ...
    await shutdown_tracing()  # дожать буфер спанов перед выходом
    ```
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, cast

from src.agent_core.agent_tracing.ca import (
    OTEL_CA_CERTIFICATE_ENV,
    resolve_ca_certificate,
)
from src.agent_core.agent_tracing.collector import (
    CollectorHealth,
    check_collector,
    close_local_collector,
    launch_local_collector,
    local_session_url,
)
from src.agent_core.agent_tracing.errors import (
    CollectorUnavailableError,
    TracingError,
    TracingNotInstalledError,
)
from src.agent_core.agent_tracing.masking import attach_masking_exporter
from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.infrastructure.config.app_config import detect_profile
from src.infrastructure.config.runtime_env import DEFAULT_SERVICE_VERSION, RuntimeEnvConfig
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

#: Переменная окружения с версией сборки; приходит build-arg'ом образа.
SERVICE_VERSION_ENV: str = 'SISYPHUS_VERSION'


@dataclass(slots=True)
class TracingHandle:
    """Состояние слоя трейсинга.

    Attributes:
        enabled: Отправляются ли спаны в коллектор.
        project_name: Проект Phoenix, в который пишутся трейсы.
        endpoint: Адрес приёма трейсов.
        ui_url: Адрес UI Phoenix, если он известен.
        reason: Причина, по которой трейсинг выключен.
        health: Результат проверки коллектора.
        instrumented: Имена включённых инструментаторов.
        provider: Зарегистрированный `TracerProvider` — единственный владелец
            провайдера этого слоя.
        config: Конфиг, с которым слой был поднят: нужен `shutdown_tracing`,
            чтобы дожать буфер и приглушить экспортёр теми же настройками.
        instrumentors: Инструментаторы, включённые этим слоем: снимаются при
            остановке/пересборке, чтобы старый провайдер не остался в обёртках.
        quiet_logger_levels: Прежние уровни логгеров экспортёра для восстановления
            при остановке/пересборке.
        flush_thread: Поток периодического flush, если он включён конфигом.
        flush_stop: Событие остановки этого потока.
    """

    enabled: bool
    project_name: str
    endpoint: str
    ui_url: str | None = None
    reason: str | None = None
    health: CollectorHealth | None = None
    instrumented: tuple[str, ...] = ()
    provider: Any = field(default=None, repr=False)
    config: PhoenixTracingConfig | None = field(default=None, repr=False)
    instrumentors: tuple[Any, ...] = field(default=(), repr=False)
    quiet_logger_levels: dict[str, int] = field(default_factory=dict, repr=False)
    flush_thread: Any = field(default=None, repr=False)
    flush_stop: Any = field(default=None, repr=False)


#: Текущее состояние слоя: настройка идемпотентна в рамках процесса.
_HANDLE: TracingHandle | None = None


class _GlobalProviderBridge:
    """Совместимый мост для потребителей, берущих tracer через глобальный OTel API.

    Владелец провайдера — только `_HANDLE`: `phoenix.otel.register` вызывается с
    `set_global_tracer_provider=False`, поэтому глобальный провайдер не становится
    вторым владельцем и не устаревает после `setup_tracing(force=True)`/shutdown.
    Мост ставится один раз (OTel разрешает установить глобальный провайдер только
    однажды) и делегирует `get_tracer` текущему `_HANDLE.provider` (или no-op).
    Это сохраняет работоспособность devtools/bench и screening-спанов.
    """

    __slots__ = ('_target',)

    def __init__(self) -> None:
        """Создать мост без активного провайдера."""
        self._target: Any = None

    def bind(self, provider: Any) -> None:
        """Переключить мост на новый провайдер (или `None` при остановке)."""
        self._target = provider

    def get_tracer(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Вернуть tracer активного провайдера либо no-op tracer."""
        target = self._target
        if target is None:
            from opentelemetry import trace as trace_api  # noqa: PLC0415 - опциональная зависимость

            return trace_api.NoOpTracerProvider().get_tracer(name, *args, **kwargs)
        try:
            return target.get_tracer(name, *args, **kwargs)
        except TypeError as exc:
            _log.debug('провайдер не принял расширенные аргументы get_tracer', extra={'error_type': type(exc).__name__})
            return target.get_tracer(name)

    def add_span_processor(self, processor: Any) -> None:
        """Делегировать добавление процессора активному провайдеру, если он это умеет."""
        target = self._target
        if target is not None:
            method = getattr(target, 'add_span_processor', None)
            if callable(method):
                method(processor)

    def shutdown(self) -> None:
        """Не завершать провайдер через глобальный мост: им владеет слой трейсинга."""
        return

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Делегировать flush активному провайдеру либо вернуть успех для no-op."""
        target = self._target
        if target is None:
            return True
        method = getattr(target, 'force_flush', None)
        if callable(method):
            return bool(method(timeout_millis))
        return True


_GLOBAL_BRIDGE = _GlobalProviderBridge()

#: Стандартная переменная OTel: период фонового экспорта батча спанов.
SCHEDULE_DELAY_ENV = 'OTEL_BSP_SCHEDULE_DELAY'

#: Исполнитель точечных flush'ей: один рабочий поток на процесс.
_FLUSH_EXECUTOR: ThreadPoolExecutor | None = None

#: Замок одиночного запуска: пока flush выполняется, новый не ставится в очередь.
_FLUSH_GATE = threading.Lock()


async def setup_tracing(  # noqa: C901, PLR0912, PLR0915 - линейный протокол настройки и деградации слоя
    config: PhoenixTracingConfig | None = None,
    *,
    force: bool = False,
) -> TracingHandle:
    """Настроить экспорт трейсов в Phoenix.

    Порядок действий: проверка выключателя -> проверка доступности коллектора
    (при необходимости — локальный запуск) -> регистрация tracer provider ->
    инструментация LangChain. Любой неуспешный шаг при `required=False` даёт
    выключенный handle, а не исключение.

    Args:
        config: Конфиг трейсинга; при `None` используется `PhoenixTracingConfig.load()`.
        force: Пересобрать состояние, даже если трейсинг уже настроен.

    Returns:
        Состояние слоя трейсинга.

    Raises:
        CollectorUnavailableError: Если `required=True`, а коллектор недоступен.
        TracingNotInstalledError: Если `required=True`, а пакеты трейсинга
            не установлены.
    """
    global _HANDLE  # noqa: PLW0603 - состояние слоя одно на процесс

    if _HANDLE is not None and not force:
        return _HANDLE
    if _HANDLE is not None:
        # Пересборка: старый провайдер, инструментаторы и уровни логов закрываются
        # до создания нового, иначе остаётся второй таймер и обёртки на старый provider.
        old_handle = _HANDLE
        _HANDLE = None
        await _shutdown_handle(old_handle, restore_logs=True, close_collector=False, context='force')

    resolved = config or PhoenixTracingConfig.load()

    if not resolved.enabled:
        _log.debug('трейсинг Phoenix выключен конфигурацией', extra={'project': resolved.project_name})
        _HANDLE = _disabled(resolved, 'трейсинг выключен конфигурацией')
        return _HANDLE

    health = await _ensure_collector(resolved)
    if health is not None and not health.available:
        detail = health.detail or 'коллектор не ответил'
        if resolved.required:
            _log.fatal(
                'обязательный коллектор Phoenix недоступен (required=True)',
                extra={'endpoint': health.endpoint, 'detail': detail},
            )
            raise CollectorUnavailableError(health.endpoint, detail)
        _log.error(
            'Phoenix недоступен, трейсинг выключен',
            extra={'endpoint': health.endpoint, 'detail': detail, 'hint': _autostart_hint(resolved)},
        )
        _HANDLE = _disabled(resolved, detail, health=health)
        return _HANDLE

    provider: Any = None
    instrumented: tuple[str, ...] = ()
    instrumentor_sink: list[Any] = []
    quiet_logger_levels: dict[str, int] = {}
    try:
        provider = _register_provider(resolved)
        instrumented = _instrument(resolved, provider, sink=instrumentor_sink)
        if resolved.quiet_exporter_logs:
            quiet_logger_levels = _quiet_exporter_logs(resolved)
    except TracingNotInstalledError as exc:
        if provider is not None:
            await _dispose_provider(provider, flush_timeout_ms=_handle_timeout(resolved), context='init_failure')
        if resolved.required:
            _log.fatal(
                'пакеты трейсинга не установлены при required=True',
                extra={'package': exc.package, 'purpose': exc.purpose},
            )
            raise
        _log.error('пакеты трейсинга не установлены, трейсинг выключен', extra={'package': exc.package})
        _HANDLE = _disabled(resolved, str(exc), health=health)
        return _HANDLE
    except Exception as exc:  # контракт: required=False не роняет старт
        for instrumentor in instrumentor_sink:
            _safe_uninstrument(instrumentor)
        if provider is not None:
            await _dispose_provider(provider, flush_timeout_ms=_handle_timeout(resolved), context='init_failure')
        if resolved.required:
            _log.fatal(
                'инициализация трейсинга не удалась при required=True',
                extra={'error_type': type(exc).__name__},
                exc_info=True,
            )
            raise
        _log.error(
            'инициализация трейсинга не удалась, трейсинг выключен',
            extra={'error_type': type(exc).__name__},
            exc_info=True,
        )
        _HANDLE = _disabled(resolved, type(exc).__name__, health=health)
        return _HANDLE

    handle = TracingHandle(
        enabled=True,
        project_name=resolved.project_name,
        endpoint=resolved.traces_url,
        ui_url=resolved.base_url,
        health=health,
        instrumented=instrumented,
        provider=provider,
        config=resolved,
        instrumentors=tuple(instrumentor_sink),
        quiet_logger_levels=quiet_logger_levels,
    )
    _HANDLE = handle
    handle.ui_url = local_session_url() or handle.ui_url
    if callable(getattr(provider, 'get_tracer', None)):
        _bind_global_provider(provider)
    _start_periodic_flush(handle)
    _log.info(
        'трейсинг Phoenix включён',
        extra={
            'project': resolved.project_name,
            'endpoint': resolved.traces_url,
            'batch': resolved.batch,
            'batch_schedule_delay_ms': resolved.batch_schedule_delay_ms,
            'instrumented': list(instrumented),
        },
    )
    return handle


async def shutdown_tracing() -> None:
    """Дожать буфер спанов и снять инструментацию.

    Обязательный шаг при `batch=True`: незавершённый батч иначе теряется.
    Восстанавливает прежние уровни логгеров экспортёра и снимает только
    инструментаторы, включённые этим слоем. Вызовы при выключенном трейсинге
    безопасны.
    """
    global _HANDLE  # noqa: PLW0603 - состояние слоя одно на процесс

    handle = _HANDLE
    _HANDLE = None
    if handle is None:
        return
    await _shutdown_handle(handle, restore_logs=True, close_collector=handle.enabled, context='shutdown')
    if handle.enabled:
        _log.info('трейсинг Phoenix остановлен', extra={'project': handle.project_name})


async def _shutdown_handle(
    handle: TracingHandle,
    *,
    restore_logs: bool,
    close_collector: bool,
    context: str,
) -> None:
    """Остановить провайдер, таймер, инструментаторы и мост для одного handle."""
    _stop_periodic_flush(handle)
    await _dispose_provider(handle.provider, flush_timeout_ms=_handle_flush_timeout(handle), context=context)
    _uninstrument(handle)
    if restore_logs:
        _restore_exporter_logs(handle)
    _GLOBAL_BRIDGE.bind(None)
    if close_collector:
        await close_local_collector()


async def _dispose_provider(provider: Any, *, flush_timeout_ms: int | None, context: str) -> None:
    """Дожать и остановить провайдер, не подменяя исходную ошибку сбоем закрытия."""
    if provider is None:
        return
    flush = getattr(provider, 'force_flush', None)
    if callable(flush):
        try:
            if flush_timeout_ms is not None:
                await asyncio.to_thread(flush, flush_timeout_ms)
            else:
                await asyncio.to_thread(flush)
        except Exception as exc:  # noqa: BLE001 - остановка трейсинга не должна ронять сценарий
            _log.warning(
                'flush трейсов при остановке не удался',
                extra={'reason': context, 'error_type': type(exc).__name__},
            )
    shutdown = getattr(provider, 'shutdown', None)
    if callable(shutdown):
        try:
            await asyncio.to_thread(shutdown)
        except Exception as exc:  # noqa: BLE001 - остановка трейсинга не должна ронять сценарий
            _log.warning(
                'остановка провайдера трейсинга не удалась',
                extra={'reason': context, 'error_type': type(exc).__name__},
            )


def _handle_timeout(config: PhoenixTracingConfig) -> int | None:
    """Вернуть таймаут flush для конфига инициализации."""
    return config.flush_timeout_ms


def _bind_global_provider(provider: Any) -> None:
    """Привязать совместимый глобальный мост к активному провайдеру слоя."""
    try:
        from opentelemetry import trace as trace_api  # noqa: PLC0415 - опциональная зависимость

        current = trace_api.get_tracer_provider()
        if current is _GLOBAL_BRIDGE:
            _GLOBAL_BRIDGE.bind(provider)
            return
        if isinstance(current, trace_api.ProxyTracerProvider):
            trace_api.set_tracer_provider(cast('Any', _GLOBAL_BRIDGE))
            _GLOBAL_BRIDGE.bind(provider)
            return
        _log.debug('глобальный OTel-провайдер занят внешним кодом: мост не установлен')
    except Exception as exc:  # noqa: BLE001 - совместимый мост не должен ломать инициализацию
        _log.debug('глобальный мост трейсинга не установлен', extra={'error_type': type(exc).__name__})


def flush_tracing(timeout_millis: int | None = None) -> Future[bool] | None:
    """Запланировать дожатие буфера спанов, не дожидаясь экспорта.

    Вызывается после фиксации терминального статуса запуска: спаны завершённого
    запуска уходят раньше, чем пользователь увидит ответ. Вызов не блокирует
    вызывающий поток: `force_flush` ограничивает только экспортёр (на мёртвом
    коллекторе один вызов ≈9–10 секунд), поэтому работа идёт в отдельном потоке,
    а финализация запуска не ждёт сеть.

    Args:
        timeout_millis: Таймаут дожатия; `None` — `flush_timeout_ms` из конфига
            активного handle. Установленный `BatchSpanProcessor` таймаут
            игнорирует, поэтому `True` от `force_flush` не доказывает доставку.

    Returns:
        `Future` с результатом flush'а; `None`, если flush не запланирован:
        трейсинг выключен, провайдера нет или предыдущий flush ещё выполняется.
        Задание одно за раз: мёртвый коллектор не должен копить экспортёры.
    """
    handle = _HANDLE
    if handle is None or not handle.enabled or handle.provider is None:
        _log.debug('flush трейсов пропущен: провайдер не активен')
        return None
    if not _FLUSH_GATE.acquire(blocking=False):
        _log.debug('flush трейсов пропущен: предыдущий ещё выполняется')
        return None
    provider = handle.provider
    timeout = timeout_millis if timeout_millis is not None else _handle_flush_timeout(handle)
    try:
        return _flush_executor().submit(_run_flush, provider, timeout)
    except RuntimeError as exc:  # интерпретатор останавливается: flush уже невозможен
        _FLUSH_GATE.release()
        _log.warning(
            'flush трейсов не запланирован',
            extra={'reason': 'executor_unavailable', 'error_type': type(exc).__name__},
        )
        return None


def _run_flush(provider: Any, timeout: int | None) -> bool:
    """Выполнить flush в рабочем потоке, не выпуская ошибку наружу."""
    started = time.monotonic()
    try:
        result = provider.force_flush(timeout_millis=timeout) if timeout is not None else provider.force_flush()
    except Exception as exc:  # noqa: BLE001 - трейсинг не должен ронять сценарий
        _log.warning(
            'принудительный flush трейсов не удался',
            extra={
                'reason': 'force_flush_error',
                'error_type': type(exc).__name__,
                'duration_ms': _elapsed_ms(started),
            },
        )
        return False
    finally:
        _FLUSH_GATE.release()
    # Результат `force_flush` не доказывает доставку: таймаут игнорируется,
    # при провале экспорта возвращается `True`. Пишем факт вызова, не успех.
    _log.debug(
        'flush трейсов завершён',
        extra={'duration_ms': _elapsed_ms(started), 'timeout_ms': timeout, 'result': bool(result)},
    )
    return True


def _flush_executor() -> ThreadPoolExecutor:
    """Вернуть исполнитель точечных flush'ей (создаётся при первом вызове)."""
    global _FLUSH_EXECUTOR  # noqa: PLW0603 - один исполнитель на процесс
    if _FLUSH_EXECUTOR is None:
        _FLUSH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='phoenix-flush')
    return _FLUSH_EXECUTOR


def _start_periodic_flush(handle: TracingHandle) -> None:
    """Запустить фоновый таймер flush, если он включён конфигом.

    Таймер — страховка, а не основной путь: `BatchSpanProcessor` экспортирует
    сам. Поток, а не `asyncio.Task`: состояние слоя глобально для процесса, а
    задачи вызывающих сторон живут в разных event loop'ах.
    """
    config = handle.config
    if config is None or config.periodic_flush_interval_ms <= 0:
        return
    provider = handle.provider
    if not handle.enabled or provider is None:
        return
    interval = config.periodic_flush_interval_ms / 1000
    timeout = config.flush_timeout_ms
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(interval):
            started = time.monotonic()
            try:
                provider.force_flush(timeout_millis=timeout)
            except Exception as exc:  # noqa: BLE001 - фоновый flush не роняет сценарий
                _log.warning(
                    'периодический flush трейсов не удался',
                    extra={
                        'reason': 'periodic_flush_error',
                        'error_type': type(exc).__name__,
                        'duration_ms': _elapsed_ms(started),
                    },
                )
            else:
                _log.debug(
                    'периодический flush трейсов завершён',
                    extra={'duration_ms': _elapsed_ms(started), 'interval_ms': config.periodic_flush_interval_ms},
                )

    thread = threading.Thread(target=_loop, name='phoenix-trace-flush', daemon=True)
    handle.flush_stop = stop
    handle.flush_thread = thread
    thread.start()


def _stop_periodic_flush(handle: TracingHandle | None) -> None:
    """Остановить таймер до `provider.shutdown`.

    Иначе тик может уйти в уже закрытый провайдер и вернуть `False` в журнал,
    который примут за дефект.
    """
    if handle is None:
        return
    stop, thread = handle.flush_stop, handle.flush_thread
    handle.flush_stop = None
    handle.flush_thread = None
    if stop is not None:
        stop.set()
    if thread is not None and thread.is_alive():
        join_timeout = max((handle.config.flush_timeout_ms if handle.config is not None else 1000) / 1000, 1.0)
        thread.join(timeout=join_timeout)


def _handle_flush_timeout(handle: TracingHandle) -> int | None:
    """Вернуть таймаут дожатия из конфига активного handle."""
    return handle.config.flush_timeout_ms if handle.config is not None else None


def _elapsed_ms(started: float) -> float:
    """Перевести монотонное время в миллисекунды для лога длительности."""
    return round((time.monotonic() - started) * 1000, 3)


def current_handle() -> TracingHandle | None:
    """Вернуть текущее состояние слоя трейсинга.

    Returns:
        Handle либо `None`, если `setup_tracing` ещё не вызывался.
    """
    return _HANDLE


def is_tracing_enabled() -> bool:
    """Проверить, включён ли экспорт трейсов.

    Returns:
        `True`, если спаны уходят в коллектор.
    """
    return _HANDLE is not None and _HANDLE.enabled


async def _ensure_collector(config: PhoenixTracingConfig) -> CollectorHealth | None:
    """Проверить коллектор и при необходимости поднять локальный инстанс.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Результат проверки либо `None`, если проверка отключена.

    Raises:
        TracingNotInstalledError: Если `autostart` включён, а пакет `arize-phoenix`
            не установлен и `required=True`.
    """
    if not config.probe:
        return None

    health = await check_collector(config)
    if health.available or not config.autostart:
        return health

    _log.info('коллектор не найден, поднимаем локальный Phoenix', extra={'port': config.autostart_port})
    try:
        return await launch_local_collector(config)
    except TracingNotInstalledError as exc:
        if config.required:
            _log.error(
                'пакет arize-phoenix не установлен: локальный коллектор не запущен',
                extra={'package': exc.package, 'autostart': True},
            )
            raise
        _log.warning(
            'локальный запуск Phoenix невозможен: пакет не установлен',
            extra={'package': exc.package},
        )
        return CollectorHealth(endpoint=health.endpoint, available=False, detail=str(exc))


@contextlib.contextmanager
def _scoped_env(updates: dict[str, str]) -> Any:
    """Временно выставить переменные окружения и вернуть прежние значения.

    Экспортёр читает `OTEL_EXPORTER_OTLP_CERTIFICATE` и период батча только в
    конструкторе; после `register()` глобальное окружение процесса не должно
    оставаться изменённым, иначе следующие настройки/тесты видят чужой след.
    """
    previous = {name: os.environ.get(name) for name in updates}
    os.environ.update(updates)
    try:
        yield
    finally:
        for name, old in previous.items():
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old


@contextlib.contextmanager
def _schedule_delay_scope(config: PhoenixTracingConfig) -> Any:
    """Передать период батча в `register()` через scoped env и восстановить окружение.

    `phoenix.otel.register()` создаёт `BatchSpanProcessor` внутри и не принимает
    `schedule_delay_millis`, поэтому период читается SDK из
    `OTEL_BSP_SCHEDULE_DELAY` в момент конструирования процессора. Явная внешняя
    переменная сохраняет приоритет и не перезаписывается; выставленное нами
    значение восстанавливается сразу после `register()`.
    """
    if not config.batch:
        yield
        return
    desired = str(config.batch_schedule_delay_ms)
    current = os.environ.get(SCHEDULE_DELAY_ENV)
    if current is not None and current.strip() != desired:
        _log.warning(
            'период экспорта батча задан переменной окружения, конфиг не применён',
            extra={'env_value': current, 'batch_schedule_delay_ms': config.batch_schedule_delay_ms},
        )
        yield
        return
    previous = current
    os.environ[SCHEDULE_DELAY_ENV] = desired
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(SCHEDULE_DELAY_ENV, None)
        else:
            os.environ[SCHEDULE_DELAY_ENV] = previous


def _register_provider(config: PhoenixTracingConfig) -> Any:
    """Создать tracer provider Phoenix.

    Провайдер принадлежит только этому слою: `register()` вызывается с
    `set_global_tracer_provider=False`, `auto_instrument=False` (инструментаторы
    подключает `_instrument` с проектным `TraceConfig`), а CA и период батча
    подставляются в env лишь на время конструирования экспортёра.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Зарегистрированный `TracerProvider`.

    Raises:
        TracingNotInstalledError: Если не установлен `arize-phoenix-otel`.
        TracingError: Если CA-сертификат нечитаем или источники конфликтуют.
    """
    try:
        from phoenix.otel import register  # noqa: PLC0415 - ленивый импорт опционального пакета
    except ImportError as exc:
        raise TracingNotInstalledError('arize-phoenix-otel', 'экспорта трейсов в Phoenix') from exc

    resolution = resolve_ca_certificate(config.ca_certificate)
    if resolution.error is not None:
        raise TracingError(resolution.detail or f'CA-сертификат Phoenix: {resolution.error}')
    env_updates: dict[str, str] = {}
    if resolution.path is not None:
        # Экспортёр читает стандартный OTLP-путь; health-check и feedback обязаны
        # доверять тому же файлу, поэтому значение синхронизировано resolver'ом.
        env_updates[OTEL_CA_CERTIFICATE_ENV] = resolution.path
    with _scoped_env(env_updates), _schedule_delay_scope(config):
        provider = register(
            endpoint=config.traces_url,
            project_name=config.project_name,
            protocol=config.protocol,
            batch=config.batch,
            headers=dict(config.headers) or None,
            api_key=config.api_key.get_secret_value() if config.api_key else None,
            auto_instrument=False,
            set_global_tracer_provider=False,
            config=_trace_config(config),
            # Окружение стенда в спанах: без него prod и локальный коллектор неразличимы.
            resource=_resource_attributes(config),
            # Логи ведём сами: register печатает конфигурацию в stdout без маскирования.
            verbose=False,
        )
    if config.mask_spans:
        try:
            attach_masking_exporter(provider)
        except Exception:
            # Провайдер уже создал экспортёр/поток; без маскирования экспорт
            # недопустим, поэтому закрываем его до отказа настройки.
            with contextlib.suppress(Exception):
                shutdown = getattr(provider, 'shutdown', None)
                if callable(shutdown):
                    shutdown()
            raise
    return provider


def _resource_attributes(config: PhoenixTracingConfig) -> Any:
    """Собрать OTel-ресурс с метками окружения.

    `deployment.environment` берётся из процесса (`APP_ENV`), а не из конфига:
    профиль — граница запуска, и второй источник разошёлся бы с набором
    прочитанных dotenv-файлов. Имя сервиса (`sisyphus-<роль>`) задаёт стенд через
    `PHOENIX_SERVICE_NAME`: процесс не угадывает свою роль. В ресурс попадают
    только метки стенда — `user_id`, `run_id` и тексты относятся к атрибутам
    спанов, а не к ресурсу.

    Args:
        config: Конфиг трейсинга.

    Returns:
        `Resource` для `phoenix.otel.register`.
    """
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415 - рядом с ленивым импортом phoenix

    version = RuntimeEnvConfig.load().version.strip() or DEFAULT_SERVICE_VERSION
    return Resource.create(
        {
            'deployment.environment': detect_profile().value,
            'service.name': config.service_name,
            'service.version': version,
        }
    )


def _instrument(  # noqa: C901 - явная ветка auto-инструментаторов с cleanup при ошибке
    config: PhoenixTracingConfig,
    provider: Any,
    *,
    sink: list[Any] | None = None,
) -> tuple[str, ...]:
    """Включить инструментаторы OpenInference с проектным `TraceConfig`.

    `auto_instrument` не передаётся в `phoenix.otel.register`: его auto-режим
    вызывает `instrument(tracer_provider=...)` без `config`, из-за чего скрытие
    контента не применяется, а `instrument_langchain=False` не соблюдается.
    Entry points группы `openinference_instrumentor` инструментируются здесь
    явно с `config=_trace_config(config)`; LangChain обрабатывается отдельно и
    пропускается в auto-цикле, если он выключен.

    Args:
        config: Конфиг трейсинга.
        provider: Tracer provider, к которому привязываются спаны.
        sink: Необязательный список, куда складываются включённые инструментаторы
            для последующего `shutdown_tracing`.

    Returns:
        Имена включённых инструментаторов.

    Raises:
        TracingNotInstalledError: Если не установлен `openinference-instrumentation-langchain`.
    """
    trace_config = _trace_config(config)
    enabled: list[str] = []
    instrumentors: list[Any] = sink if sink is not None else []
    if config.auto_instrument:
        enabled.append('openinference-auto')

    def _remember(name: str, instrumentor: Any) -> None:
        if name not in enabled:
            enabled.append(name)
        instrumentors.append(instrumentor)

    try:
        if config.instrument_langchain:
            instrumentor = _langchain_instrumentor()
            if not instrumentor.is_instrumented_by_opentelemetry:
                instrumentor.instrument(tracer_provider=provider, config=trace_config)
            _remember('langchain', instrumentor)

        if config.auto_instrument:
            for name, instrumentor_cls in _openinference_entry_point_instrumentors():
                if _is_langchain_instrumentor(name, instrumentor_cls):
                    continue
                try:
                    instrumentor = instrumentor_cls()
                    if not getattr(instrumentor, 'is_instrumented_by_opentelemetry', False):
                        instrumentor.instrument(tracer_provider=provider, config=trace_config)
                except Exception as exc:  # noqa: BLE001 - несовместимый сторонний инструментатор не оставляет полунастройку
                    _log.warning(
                        'инструментатор OpenInference не подключён',
                        extra={'instrumentor': name, 'error_type': type(exc).__name__},
                    )
                    continue
                _remember(name, instrumentor)
    except Exception:
        for instrumentor in instrumentors:
            _safe_uninstrument(instrumentor)
        raise
    return tuple(enabled)


def _openinference_entry_point_instrumentors() -> tuple[tuple[str, Any], ...]:
    """Загрузить классы инструментаторов из entry points `openinference_instrumentor`."""
    from importlib.metadata import entry_points  # noqa: PLC0415 - ленивый импорт для тестовой подмены

    loaded: list[tuple[str, Any]] = []
    for entry_point in entry_points(group='openinference_instrumentor'):
        loaded.append((str(entry_point.name), entry_point.load()))
    return tuple(loaded)


def _is_langchain_instrumentor(name: str, instrumentor_or_cls: Any) -> bool:
    """Отличить инструментатор LangChain, который управляется `instrument_langchain`."""
    if name.strip().lower() == 'langchain':
        return True
    cls = instrumentor_or_cls if isinstance(instrumentor_or_cls, type) else type(instrumentor_or_cls)
    module = str(getattr(cls, '__module__', '') or '')
    class_name = str(getattr(cls, '__name__', '') or '')
    is_langchain_module = module == 'openinference.instrumentation.langchain' or module.startswith(
        'openinference.instrumentation.langchain.'
    )
    return is_langchain_module or class_name == 'LangChainInstrumentor'


def _uninstrument(handle: TracingHandle | None = None) -> None:
    """Снять только те инструментаторы, которые включил этот слой."""
    if handle is not None:
        for instrumentor in handle.instrumentors:
            _safe_uninstrument(instrumentor)
        return
    try:
        instrumentor = _langchain_instrumentor()
    except TracingNotInstalledError:
        return
    _safe_uninstrument(instrumentor)


def _safe_uninstrument(instrumentor: Any) -> None:
    """Снять инструментатор, не роняя остановку трейсинга."""
    try:
        if getattr(instrumentor, 'is_instrumented_by_opentelemetry', True):
            instrumentor.uninstrument()
    except Exception as exc:  # noqa: BLE001 - остановка трейсинга не должна ронять сценарий
        _log.warning('снятие инструментации не удалось', extra={'error_type': type(exc).__name__})


def _langchain_instrumentor() -> Any:
    """Вернуть инструментатор LangChain.

    Returns:
        Экземпляр `LangChainInstrumentor` (синглтон внутри OpenInference).

    Raises:
        TracingNotInstalledError: Если пакет инструментации не установлен.
    """
    try:
        from openinference.instrumentation.langchain import (  # noqa: PLC0415 - ленивый импорт
            LangChainInstrumentor,
        )
    except ImportError as exc:
        raise TracingNotInstalledError(
            'openinference-instrumentation-langchain', 'трейсинга LangChain/LangGraph'
        ) from exc
    return LangChainInstrumentor()


def _trace_config(config: PhoenixTracingConfig) -> Any:
    """Собрать `TraceConfig` OpenInference по настройкам приватности.

    Args:
        config: Конфиг трейсинга.

    Returns:
        `TraceConfig` со скрытием содержимого при `capture_content=False`.
    """
    from openinference.instrumentation import TraceConfig  # noqa: PLC0415 - ленивый импорт

    if config.capture_content:
        return TraceConfig()
    return TraceConfig(hide_inputs=True, hide_outputs=True, hide_input_messages=True, hide_output_messages=True)


def _disabled(
    config: PhoenixTracingConfig,
    reason: str,
    *,
    health: CollectorHealth | None = None,
) -> TracingHandle:
    """Собрать handle выключенного трейсинга.

    Args:
        config: Конфиг трейсинга.
        reason: Причина отключения.
        health: Результат проверки коллектора, если она выполнялась.

    Returns:
        Handle с `enabled=False`.
    """
    return TracingHandle(
        enabled=False,
        project_name=config.project_name,
        endpoint=config.traces_url,
        reason=reason,
        health=health,
    )


def _autostart_hint(config: PhoenixTracingConfig) -> str:
    """Подсказка, как поднять коллектор.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Строка с подсказкой для локального или удалённого сценария.
    """
    if not config.is_local:
        return 'проверьте доступность удалённого Phoenix и PHOENIX_COLLECTOR_ENDPOINT'
    return 'запустите `docker compose up phoenix` либо включите PHOENIX_AUTOSTART=true'


def _quiet_exporter_logs(config: PhoenixTracingConfig) -> dict[str, int]:
    """Приглушить логи OTLP-экспортёра и вернуть прежние уровни для восстановления.

    Нужно на случай, когда коллектор отваливается уже после старта: экспортёр
    пишет ошибку на каждую неудачную отправку батча. Имена логгеров и уровень
    задаются в `config/tracing.toml`. Прежние уровни сохраняются, чтобы
    `shutdown_tracing`/пересборка не оставляли чужой процессный след.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Отображение имени логгера в прежний числовой уровень.
    """
    level = config.exporter_log_level_value
    previous: dict[str, int] = {}
    try:
        for name in config.exporter_loggers:
            logger = logging.getLogger(name)
            previous[name] = logger.level
            logger.setLevel(level)
    except Exception:
        for name, old_level in previous.items():
            logging.getLogger(name).setLevel(old_level)
        raise
    return previous


def _restore_exporter_logs(handle: TracingHandle) -> None:
    """Вернуть логгерам экспортёра уровни, которые были до приглушения."""
    for name, level in handle.quiet_logger_levels.items():
        logging.getLogger(name).setLevel(level)
    handle.quiet_logger_levels.clear()
