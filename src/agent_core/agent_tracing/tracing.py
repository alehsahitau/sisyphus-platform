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
import logging
import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from src.agent_core.agent_tracing.collector import (
    CollectorHealth,
    check_collector,
    close_local_collector,
    launch_local_collector,
    local_session_url,
)
from src.agent_core.agent_tracing.errors import CollectorUnavailableError, TracingNotInstalledError
from src.agent_core.agent_tracing.masking import attach_masking_processor
from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.infrastructure.config.app_config import detect_profile
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

#: Переменная окружения с версией сборки; приходит build-arg'ом образа.
SERVICE_VERSION_ENV: str = 'SISYPHUS_VERSION'

#: Версия по умолчанию: локальный запуск и сборка без build-arg.
DEFAULT_SERVICE_VERSION: str = 'dev'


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
        provider: Зарегистрированный `TracerProvider`.
        config: Конфиг, с которым слой был поднят: нужен `shutdown_tracing`,
            чтобы дожать буфер и приглушить экспортёр теми же настройками.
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
    flush_thread: Any = field(default=None, repr=False)
    flush_stop: Any = field(default=None, repr=False)


#: Текущее состояние слоя: настройка идемпотентна в рамках процесса.
_HANDLE: TracingHandle | None = None

#: Стандартная переменная OTel: период фонового экспорта батча спанов.
SCHEDULE_DELAY_ENV = 'OTEL_BSP_SCHEDULE_DELAY'

#: Исполнитель точечных flush'ей: один рабочий поток на процесс.
_FLUSH_EXECUTOR: ThreadPoolExecutor | None = None

#: Замок одиночного запуска: пока flush выполняется, новый не ставится в очередь.
_FLUSH_GATE = threading.Lock()


async def setup_tracing(config: PhoenixTracingConfig | None = None, *, force: bool = False) -> TracingHandle:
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
    # Пересборка не должна оставить второй таймер на старый провайдер.
    _stop_periodic_flush(_HANDLE)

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

    try:
        provider = _register_provider(resolved)
        instrumented = _instrument(resolved, provider)
    except TracingNotInstalledError as exc:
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

    if resolved.quiet_exporter_logs:
        _quiet_exporter_logs(resolved)

    _HANDLE = TracingHandle(
        enabled=True,
        project_name=resolved.project_name,
        endpoint=resolved.traces_url,
        ui_url=resolved.base_url,
        health=health,
        instrumented=instrumented,
        provider=provider,
        config=resolved,
    )
    _HANDLE.ui_url = local_session_url() or _HANDLE.ui_url
    _start_periodic_flush(_HANDLE)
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
    return _HANDLE


async def shutdown_tracing() -> None:
    """Дожать буфер спанов и снять инструментацию.

    Обязательный шаг при `batch=True`: незавершённый батч иначе теряется.
    Вызовы при выключенном трейсинге безопасны.
    """
    global _HANDLE  # noqa: PLW0603 - состояние слоя одно на процесс

    handle = _HANDLE
    _HANDLE = None
    if handle is None or not handle.enabled:
        return

    flush_timeout_ms = _handle_flush_timeout(handle)
    _stop_periodic_flush(handle)
    if handle.provider is not None:
        if flush_timeout_ms is not None:
            await asyncio.to_thread(handle.provider.force_flush, flush_timeout_ms)
        else:
            await asyncio.to_thread(handle.provider.force_flush)
        await asyncio.to_thread(handle.provider.shutdown)

    _uninstrument()
    await close_local_collector()
    _log.info('трейсинг Phoenix остановлен', extra={'project': handle.project_name})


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


def _apply_schedule_delay(config: PhoenixTracingConfig) -> None:
    """Выставить период батча до создания процессора.

    `phoenix.otel.register()` создаёт `BatchSpanProcessor` внутри себя и не
    принимает `schedule_delay_millis`, поэтому период передаётся стандартной
    переменной OpenTelemetry: SDK читает её в конструкторе процессора.
    `setdefault` сохраняет приоритет явной внешней настройки — так же, как
    `OTEL_EXPORTER_OTLP_CERTIFICATE` выше.
    """
    desired = str(config.batch_schedule_delay_ms)
    current = os.environ.setdefault(SCHEDULE_DELAY_ENV, desired)
    if current.strip() != desired:
        _log.warning(
            'период экспорта батча задан переменной окружения, конфиг не применён',
            extra={'env_value': current, 'batch_schedule_delay_ms': config.batch_schedule_delay_ms},
        )


def _register_provider(config: PhoenixTracingConfig) -> Any:
    """Создать tracer provider Phoenix.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Зарегистрированный `TracerProvider`.

    Raises:
        TracingNotInstalledError: Если не установлен `arize-phoenix-otel`.
    """
    try:
        from phoenix.otel import register  # noqa: PLC0415 - ленивый импорт опционального пакета
    except ImportError as exc:
        raise TracingNotInstalledError('arize-phoenix-otel', 'экспорта трейсов в Phoenix') from exc

    if config.ca_certificate:
        # Экспортёр читает стандартный OTLP-путь; health-check использует
        # PHOENIX_CA_CERTIFICATE. Держим оба пути согласованными.
        os.environ.setdefault('OTEL_EXPORTER_OTLP_CERTIFICATE', config.ca_certificate)
    if config.batch:
        _apply_schedule_delay(config)
    provider = register(
        endpoint=config.traces_url,
        project_name=config.project_name,
        protocol=config.protocol,
        batch=config.batch,
        headers=dict(config.headers) or None,
        api_key=config.api_key.get_secret_value() if config.api_key else None,
        auto_instrument=config.auto_instrument,
        # Окружение стенда в спанах: без него prod и локальный коллектор неразличимы.
        resource=_resource_attributes(config),
        # Логи ведём сами: register печатает конфигурацию в stdout без маскирования.
        verbose=False,
    )
    if config.mask_spans:
        attach_masking_processor(provider)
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

    version = os.getenv(SERVICE_VERSION_ENV, '').strip() or DEFAULT_SERVICE_VERSION
    return Resource.create(
        {
            'deployment.environment': detect_profile().value,
            'service.name': config.service_name,
            'service.version': version,
        }
    )


def _instrument(config: PhoenixTracingConfig, provider: Any) -> tuple[str, ...]:
    """Включить инструментаторы OpenInference.

    Args:
        config: Конфиг трейсинга.
        provider: Tracer provider, к которому привязываются спаны.

    Returns:
        Имена включённых инструментаторов.

    Raises:
        TracingNotInstalledError: Если не установлен `openinference-instrumentation-langchain`.
    """
    enabled: list[str] = []
    if config.auto_instrument:
        enabled.append('openinference-auto')

    if not config.instrument_langchain:
        return tuple(enabled)

    instrumentor = _langchain_instrumentor()
    if not instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.instrument(tracer_provider=provider, config=_trace_config(config))
    enabled.append('langchain')
    return tuple(enabled)


def _uninstrument() -> None:
    """Снять инструментацию LangChain, если она была включена."""
    try:
        instrumentor = _langchain_instrumentor()
    except TracingNotInstalledError:
        return

    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()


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


def _quiet_exporter_logs(config: PhoenixTracingConfig) -> None:
    """Приглушить логи OTLP-экспортёра.

    Нужно на случай, когда коллектор отваливается уже после старта: экспортёр
    пишет ошибку на каждую неудачную отправку батча. Имена логгеров и уровень
    задаются в `config/tracing.toml`.

    Args:
        config: Конфиг трейсинга.
    """
    level = config.exporter_log_level_value
    for name in config.exporter_loggers:
        logging.getLogger(name).setLevel(level)
