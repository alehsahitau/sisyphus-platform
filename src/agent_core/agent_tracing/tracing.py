"""Нейтральное ядро трейсинга: провайдер, инструментация, flush и маскирование.

Публичный вход — `setup_tracing()`: он принимает нейтральную `TracingPolicy`
либо конфиг с методом `to_tracing_setup()` и backend-адаптер, создаёт
единственный `TracerProvider`, подключает OpenInference-инструментаторы,
оборачивает exporter в обязательный masking pipeline и возвращает
`TracingHandle`. При недоступном коллекторе слой остаётся выключенным, если
`required=False`.
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from src.agent_core.agent_tracing.errors import (
    CollectorUnavailableError,
    TracingError,
    TracingNotInstalledError,
)
from src.agent_core.agent_tracing.lifecycle import (
    _close_backend,
    _close_handle_backend,
    _dispose_provider,
    _elapsed_ms,
    _handle_flush_timeout,
    _quiet_exporter_logs,
    _restore_exporter_logs,
    _start_periodic_flush,
    _stop_periodic_flush,
)
from src.agent_core.agent_tracing.masking import MaskingSpanExporter, SemanticMappingSpanExporter
from src.agent_core.agent_tracing.policy import (
    ExporterDescriptor,
    ExporterPlan,
    TracingPolicy,
    policy_from_config_like,
)
from src.agent_core.agent_tracing.provider_bridge import bind_global_provider, clear_global_provider
from src.infrastructure.config.app_config import detect_profile
from src.infrastructure.config.runtime_env import DEFAULT_SERVICE_VERSION, RuntimeEnvConfig
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

#: Переменная окружения с версией сборки; приходит build-arg'ом образа.
SERVICE_VERSION_ENV: str = 'SISYPHUS_VERSION'

#: Стандартная переменная OTel: период фонового экспорта батча спанов.
SCHEDULE_DELAY_ENV = 'OTEL_BSP_SCHEDULE_DELAY'


@dataclass(slots=True)
class TracingHandle:
    """Состояние слоя трейсинга.

    Attributes:
        enabled: Отправляются ли спаны в коллектор.
        project_name: Имя проекта/назначения для наблюдаемости.
        endpoint: Адрес приёма трейсов.
        ui_url: Адрес UI коллектора, если он известен.
        reason: Причина, по которой трейсинг выключен.
        health: Результат проверки коллектора.
        instrumented: Имена включённых инструментаторов.
        provider: Зарегистрированный `TracerProvider` — единственный владелец
            провайдера этого слоя.
        config: Политика/конфиг, с которым слой поднят: нужен `shutdown_tracing`,
            чтобы дожать буфер и приглушить exporter теми же настройками.
        instrumentors: Инструментаторы, включённые этим слоем.
        quiet_logger_levels: Прежние уровни логгеров exporter'а для восстановления.
        flush_thread: Поток периодического flush, если он включён конфигом.
        flush_stop: Событие остановки этого потока.
        backend: Адаптер, который создал exporter и владеет backend-ресурсами.
        backend_id: Идентификатор backend'а.
        backend_closed: Backend уже закрыт этим слоем; защищает от повторного close.
    """

    enabled: bool
    project_name: str
    endpoint: str
    ui_url: str | None = None
    reason: str | None = None
    health: Any = None
    instrumented: tuple[str, ...] = ()
    provider: Any = field(default=None, repr=False)
    config: Any = field(default=None, repr=False)
    instrumentors: tuple[Any, ...] = field(default=(), repr=False)
    quiet_logger_levels: dict[str, int] = field(default_factory=dict, repr=False)
    flush_thread: Any = field(default=None, repr=False)
    flush_stop: Any = field(default=None, repr=False)
    backend: Any = field(default=None, repr=False)
    backend_id: str = ''
    backend_closed: bool = field(default=False, repr=False)


#: Текущее состояние слоя: настройка идемпотентна в рамках процесса.
_HANDLE: TracingHandle | None = None

#: Загрузчик legacy-конфига по умолчанию; регистрируется совместимым слоем.
_DEFAULT_CONFIG_LOADER: Any = None

#: Загрузчик политики контента для prompts при отсутствии активного handle.
_DEFAULT_CONTENT_LOADER: Any = None

#: Ленивый резолвер backend'а по идентификатору из политики.
_DEFAULT_BACKEND_RESOLVER: Any = None


def _set_default_loaders(config_loader: Any, content_loader: Any) -> None:
    """Зарегистрировать совместимые загрузчики конфига и политики контента."""
    global _DEFAULT_CONFIG_LOADER, _DEFAULT_CONTENT_LOADER  # noqa: PLW0603 - совместимая точка входа
    _DEFAULT_CONFIG_LOADER = config_loader
    _DEFAULT_CONTENT_LOADER = content_loader


def set_default_backend_resolver(resolver: Any) -> None:
    """Зарегистрировать резолвер backend'а для вызовов с одной лишь политикой."""
    global _DEFAULT_BACKEND_RESOLVER  # noqa: PLW0603 - composition-root hook
    _DEFAULT_BACKEND_RESOLVER = resolver


#: Исполнитель точечных flush'ей: один рабочий поток на процесс.
_FLUSH_EXECUTOR: ThreadPoolExecutor | None = None

#: Замок одиночного запуска: пока flush выполняется, новый не ставится в очередь.
_FLUSH_GATE = threading.Lock()


def _coerce_setup(config: Any | None, backend: Any | None) -> tuple[TracingPolicy, Any | None]:
    """Привести вход `setup_tracing` к паре «нейтральная политика + backend»."""
    resolved_config = config
    if resolved_config is None and _DEFAULT_CONFIG_LOADER is not None:
        resolved_config = _DEFAULT_CONFIG_LOADER()
    if resolved_config is None:
        return TracingPolicy(enabled=False), backend

    converter = getattr(resolved_config, 'to_tracing_setup', None)
    if callable(converter):
        policy, converted_backend = converter()
        return policy, backend or converted_backend

    policy = policy_from_config_like(resolved_config)
    resolved_backend = backend
    if resolved_backend is None and _DEFAULT_BACKEND_RESOLVER is not None:
        resolved_backend = _DEFAULT_BACKEND_RESOLVER(policy)
    return policy, resolved_backend


def _backend_label(backend: Any, descriptor: ExporterDescriptor | None = None) -> str:
    """Вернуть человекочитаемое имя backend'а для логов и ошибок."""
    if backend is not None:
        label = getattr(backend, 'display_name', None)
        if isinstance(label, str) and label.strip():
            return f'{label.strip()}'
    if descriptor is not None and descriptor.display_name:
        return descriptor.display_name
    return 'трейсинг'


def _backend_id(backend: Any, policy: TracingPolicy) -> str:
    """Вернуть идентификатор backend'а."""
    if backend is not None:
        value = getattr(backend, 'id', None)
        if isinstance(value, str) and value.strip():
            return f'{value.strip()}'
    return policy.backend or 'unknown'


async def setup_tracing(  # noqa: C901, PLR0911, PLR0912, PLR0915 - линейный протокол настройки и деградации слоя
    config: Any | None = None,
    *,
    force: bool = False,
    backend: Any | None = None,
) -> TracingHandle:
    """Настроить экспорт трейсов через нейтральное ядро.

    Порядок действий: проверка выключателя -> probe backend'а -> подготовка
    exporter'а с обязательным маскированием -> регистрация tracer provider ->
    инструментация. Неуспешный шаг при `required=False` даёт выключенный handle.

    Args:
        config: `TracingPolicy`, конфиг с `to_tracing_setup()` либо legacy-конфиг;
            при `None` используется зарегистрированный совместимый загрузчик.
        force: Пересобрать состояние, даже если трейсинг уже настроен.
        backend: Явный backend-адаптер (composition root / тесты).

    Returns:
        Состояние слоя трейсинга.

    Raises:
        CollectorUnavailableError: Если `required=True`, а коллектор недоступен.
        TracingNotInstalledError: Если `required=True`, а пакеты трейсинга не установлены.
        TracingError: Если `required=True`, а инициализация не удалась.
    """
    global _HANDLE  # noqa: PLW0603 - состояние слоя одно на процесс

    if _HANDLE is not None and not force:
        return _HANDLE

    previous = _HANDLE
    policy, resolved_backend = _coerce_setup(config, backend)
    previous_backend_closed = False
    if previous is not None:
        # Один и тот же экземпляр backend переходит новому handle без закрытия.
        shared_backend = previous.backend is resolved_backend
        previous_backend_closed = shared_backend and previous.backend_closed
        _HANDLE = None
        await _shutdown_handle(previous, restore_logs=True, close_backend=not shared_backend, context='force')

    display = _backend_label(resolved_backend)
    backend_id = _backend_id(resolved_backend, policy)

    if not policy.enabled:
        _log.debug('трейсинг выключен конфигурацией', extra={'backend': backend_id})
        handle = _disabled(
            policy,
            display,
            backend_id,
            'трейсинг выключен конфигурацией',
            backend=resolved_backend,
            backend_closed=previous_backend_closed,
        )
        await _close_handle_backend(handle, context='disabled')
        _HANDLE = handle
        return _HANDLE

    if resolved_backend is None:
        reason = 'backend_not_configured'
        if policy.required:
            _log.fatal(
                'инициализация трейсинга не удалась при required=True',
                extra={'backend': backend_id, 'reason': reason, 'error_type': 'TracingError'},
            )
            raise TracingError(f'backend {backend_id!r} не настроен для трейсинга')
        _log.error(
            'инициализация трейсинга не удалась, трейсинг выключен',
            extra={'backend': backend_id, 'reason': reason, 'error_type': 'TracingError'},
        )
        _HANDLE = _disabled(policy, display, backend_id, reason)
        return _HANDLE

    handle_backend_closed = previous_backend_closed and resolved_backend is not None

    fallback_descriptor = ExporterDescriptor(
        endpoint=policy.endpoint,
        display_name=display,
        project_name=policy.project_name,
        ui_url=policy.ui_url,
        backend_id=backend_id,
    )
    try:
        descriptor = _describe_backend(resolved_backend, policy, backend_id)
    except Exception as exc:  # noqa: BLE001 - ошибка описания backend'а не роняет сценарий при required=False
        _HANDLE = await _fail_setup(
            policy,
            resolved_backend,
            fallback_descriptor,
            display,
            backend_id,
            exc,
            health=None,
            context='describe_failed',
            backend_closed=handle_backend_closed,
        )
        return _HANDLE
    display = _backend_label(resolved_backend, descriptor)
    health = None
    if policy.probe:
        try:
            probe = resolved_backend.probe
        except AttributeError:
            probe = None
        if callable(probe):
            try:
                health = await probe(policy, descriptor)
            except TracingNotInstalledError as exc:
                _HANDLE = await _fail_setup(
                    policy,
                    resolved_backend,
                    descriptor,
                    display,
                    backend_id,
                    exc,
                    health=None,
                    context='probe_not_installed',
                    backend_closed=handle_backend_closed,
                )
                return _HANDLE
            except Exception as exc:  # noqa: BLE001 - сбой probe не должен ронять сценарий при required=False
                _HANDLE = await _fail_setup(
                    policy,
                    resolved_backend,
                    descriptor,
                    display,
                    backend_id,
                    exc,
                    health=None,
                    context='probe_failed',
                    backend_closed=handle_backend_closed,
                )
                return _HANDLE
    health_available = True
    if health is not None:
        try:
            health_available = bool(health.available)
        except AttributeError:
            health_available = True
    if health is not None and not health_available:
        detail = getattr(health, 'detail', None) or 'коллектор не ответил'
        endpoint = getattr(health, 'endpoint', descriptor.endpoint)
        if policy.required:
            if not handle_backend_closed:
                await _close_backend(resolved_backend, context='collector_unavailable')
            _log.fatal(
                f'обязательный коллектор {display} недоступен (required=True)',
                extra={'endpoint': endpoint, 'detail': detail},
            )
            raise CollectorUnavailableError(endpoint, detail, label=display)
        _log.error(
            f'{display} недоступен, трейсинг выключен',
            extra={
                'endpoint': endpoint,
                'detail': detail,
                'hint': _autostart_hint(resolved_backend, policy),
            },
        )
        handle = _disabled(
            policy,
            display,
            backend_id,
            detail,
            health=health,
            descriptor=descriptor,
            backend=resolved_backend,
            backend_closed=handle_backend_closed,
        )
        await _close_handle_backend(handle, context='collector_unavailable')
        _HANDLE = handle
        return _HANDLE

    provider: Any = None
    instrumented: tuple[str, ...] = ()
    instrumentor_sink: list[Any] = []
    quiet_logger_levels: dict[str, int] = {}
    try:
        provider = _register_provider(policy, resolved_backend, descriptor)
        instrumented = _instrument(policy, provider, sink=instrumentor_sink)
        if policy.quiet_exporter_logs:
            quiet_logger_levels = _quiet_exporter_logs(policy)
    except TracingNotInstalledError as exc:
        _HANDLE = await _fail_setup(
            policy,
            resolved_backend,
            descriptor,
            display,
            backend_id,
            exc,
            health=health,
            provider=provider,
            instrumentors=instrumentor_sink,
            context='init_not_installed',
            backend_closed=handle_backend_closed,
        )
        return _HANDLE
    except Exception as exc:  # noqa: BLE001 - контракт: required=False не роняет старт
        _HANDLE = await _fail_setup(
            policy,
            resolved_backend,
            descriptor,
            display,
            backend_id,
            exc,
            health=health,
            provider=provider,
            instrumentors=instrumentor_sink,
            context='init_failed',
            backend_closed=handle_backend_closed,
        )
        return _HANDLE

    handle = TracingHandle(
        enabled=True,
        project_name=descriptor.project_name or policy.project_name or policy.backend or 'sisyphus',
        endpoint=descriptor.endpoint,
        ui_url=descriptor.ui_url,
        health=health,
        instrumented=instrumented,
        provider=provider,
        config=policy,
        instrumentors=tuple(instrumentor_sink),
        quiet_logger_levels=quiet_logger_levels,
        backend=resolved_backend,
        backend_id=backend_id,
        backend_closed=handle_backend_closed,
    )
    _HANDLE = handle
    backend_ui = getattr(resolved_backend, 'ui_url', None)
    if isinstance(backend_ui, str) and backend_ui:
        handle.ui_url = backend_ui
    if callable(getattr(provider, 'get_tracer', None)):
        bind_global_provider(provider)
    _start_periodic_flush(handle)
    _log.info(
        f'трейсинг {display} включён',
        extra={
            'backend': backend_id,
            'project': handle.project_name,
            'endpoint': handle.endpoint,
            'batch': policy.batch,
            'batch_schedule_delay_ms': policy.batch_schedule_delay_ms,
            'instrumented': list(instrumented),
        },
    )
    return handle


def _describe_backend(backend: Any, policy: TracingPolicy, backend_id: str) -> ExporterDescriptor:
    """Получить описание exporter'а у backend'а; при сбое — нейтральный fallback."""
    describe = getattr(backend, 'describe_exporter', None)
    if callable(describe):
        descriptor = describe(policy)
        if isinstance(descriptor, ExporterDescriptor):
            return descriptor
    return ExporterDescriptor(
        endpoint=policy.endpoint,
        display_name=_backend_label(backend),
        project_name=policy.project_name,
        ui_url=policy.ui_url,
        backend_id=backend_id,
    )


async def _fail_setup(  # noqa: PLR0913 - единая точка обработки сбоя настройки
    policy: TracingPolicy,
    backend: Any,
    descriptor: ExporterDescriptor,
    display: str,
    backend_id: str,
    exc: BaseException,
    *,
    health: Any = None,
    provider: Any = None,
    instrumentors: list[Any] | None = None,
    context: str,
    backend_closed: bool = False,
) -> TracingHandle:
    """Обработать сбой настройки по `required` и вернуть выключенный handle."""
    for instrumentor in tuple(instrumentors or ()):
        _safe_uninstrument(instrumentor)
    if provider is not None:
        await _dispose_provider(provider, flush_timeout_ms=policy.flush_timeout_ms, context=context)
    handle = _disabled(
        policy,
        display,
        backend_id,
        str(exc) or type(exc).__name__,
        health=health,
        descriptor=descriptor,
        backend=backend,
        backend_closed=backend_closed,
    )
    await _close_handle_backend(handle, context=context)
    if policy.required:
        if isinstance(exc, TracingNotInstalledError):
            _log.fatal(
                'пакеты трейсинга не установлены при required=True',
                extra={'package': exc.package, 'purpose': exc.purpose},
            )
        else:
            _log.fatal(
                'инициализация трейсинга не удалась при required=True',
                extra={'backend': backend_id, 'reason': context, 'error_type': type(exc).__name__},
                exc_info=True,
            )
        raise exc
    if isinstance(exc, TracingNotInstalledError):
        _log.error(
            'пакеты трейсинга не установлены, трейсинг выключен',
            extra={'backend': backend_id, 'package': exc.package, 'purpose': exc.purpose},
        )
    else:
        _log.error(
            'инициализация трейсинга не удалась, трейсинг выключен',
            extra={'backend': backend_id, 'reason': context, 'error_type': type(exc).__name__},
            exc_info=True,
        )
    return handle


async def shutdown_tracing() -> None:
    """Дожать буфер спанов и снять инструментацию.

    Обязательный шаг при `batch=True`: незавершённый батч иначе теряется.
    Восстанавливает прежние уровни логгеров exporter'а и снимает только
    инструментаторы, включённые этим слоем.
    """
    global _HANDLE  # noqa: PLW0603 - состояние слоя одно на процесс

    handle = _HANDLE
    _HANDLE = None
    if handle is None:
        return
    await _shutdown_handle(handle, restore_logs=True, close_backend=True, context='shutdown')
    if handle.enabled:
        display = _backend_label(handle.backend)
        _log.info(f'трейсинг {display} остановлен', extra={'project': handle.project_name})


async def _shutdown_handle(
    handle: TracingHandle,
    *,
    restore_logs: bool,
    close_backend: bool,
    context: str,
) -> None:
    """Остановить провайдер, таймер, инструментаторы, backend и мост."""
    _stop_periodic_flush(handle)
    await _dispose_provider(handle.provider, flush_timeout_ms=_handle_flush_timeout(handle), context=context)
    _uninstrument(handle)
    if restore_logs:
        _restore_exporter_logs(handle)
    clear_global_provider()
    if close_backend:
        await _close_handle_backend(handle, context=context)


def flush_tracing(timeout_millis: int | None = None) -> Future[bool] | None:
    """Запланировать дожатие буфера спанов, не дожидаясь экспорта.

    Вызывается после фиксации терминального статуса запуска: спаны завершённого
    запуска уходят раньше, чем пользователь увидит ответ. Вызов не блокирует
    вызывающий поток; работа идёт в отдельном потоке, одно задание за раз.

    Args:
        timeout_millis: Таймаут дожатия; `None` — `flush_timeout_ms` политики.

    Returns:
        `Future` с результатом flush'а; `None`, если flush не запланирован.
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
    _log.debug(
        'flush трейсов завершён',
        extra={'duration_ms': _elapsed_ms(started), 'timeout_ms': timeout, 'result': bool(result)},
    )
    return True


def _flush_executor() -> ThreadPoolExecutor:
    """Вернуть исполнитель точечных flush'ей (создаётся при первом вызове)."""
    global _FLUSH_EXECUTOR  # noqa: PLW0603 - один исполнитель на процесс
    if _FLUSH_EXECUTOR is None:
        _FLUSH_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='tracing-flush')
    return _FLUSH_EXECUTOR


def current_handle() -> TracingHandle | None:
    """Вернуть текущее состояние слоя трейсинга либо `None`."""
    return _HANDLE


def is_tracing_enabled() -> bool:
    """Проверить, включён ли экспорт трейсов."""
    return _HANDLE is not None and _HANDLE.enabled


def capture_content_enabled() -> bool:
    """Вернуть действующую политику записи контента промптов в спаны."""
    handle = _HANDLE
    if handle is not None and handle.enabled and handle.config is not None:
        return bool(getattr(handle.config, 'capture_content', False))
    loader = _DEFAULT_CONTENT_LOADER
    if loader is not None:
        try:
            return bool(loader())
        except Exception as exc:  # noqa: BLE001 - политика контента не должна ронять сборку промпта
            _log.debug('не удалось прочитать политику контента', extra={'error_type': type(exc).__name__})
    return False


def _resolve_schedule_delay(policy: TracingPolicy) -> int | None:
    """Вернуть период батча с учётом явной стандартной env-переменной."""
    desired = str(policy.batch_schedule_delay_ms)
    current = os.environ.get(SCHEDULE_DELAY_ENV)
    if current is not None and current.strip() and current.strip() != desired:
        _log.warning(
            'период экспорта батча задан переменной окружения, конфиг не применён',
            extra={'env_value': current, 'batch_schedule_delay_ms': policy.batch_schedule_delay_ms},
        )
        return None
    return policy.batch_schedule_delay_ms


def _resource_attributes(policy: TracingPolicy, descriptor: ExporterDescriptor) -> Any:
    """Собрать OTel-ресурс с метками окружения и backend-атрибутами."""
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415 - ленивый импорт OTel

    version = RuntimeEnvConfig.load().version.strip() or DEFAULT_SERVICE_VERSION
    base = {
        'deployment.environment': detect_profile().value,
        'service.name': policy.service_name,
        'service.version': version,
    }
    return Resource.create({**dict(descriptor.resource_attributes), **base})


def _build_pipeline_exporter(policy: TracingPolicy, backend: Any, descriptor: ExporterDescriptor) -> Any:
    """Подготовить exporter адаптера и обернуть его в обязательный pipeline.

    Semantic mapping адаптера выполняется первым, затем маскирование; при
    `mask_spans=True` адаптер не может вернуть необёрнутый exporter.
    """
    prepare = getattr(backend, 'prepare_exporter', None) or getattr(backend, 'build_exporter', None)
    if not callable(prepare):
        raise TracingError(f'backend {_backend_id(backend, policy)!r} не умеет готовить exporter')
    plan = prepare(policy, descriptor)
    if isinstance(plan, ExporterPlan):
        exporter = plan.exporter
        semantic_mapping = plan.semantic_mapping
    else:
        exporter = plan
        semantic_mapping = None
    if semantic_mapping is None:
        mapper = getattr(backend, 'semantic_mapping', None)
        if callable(mapper):
            candidate = mapper()
            if callable(candidate):
                semantic_mapping = candidate
    if not callable(getattr(exporter, 'export', None)):
        raise TracingError(f'backend {_backend_id(backend, policy)!r} вернул некорректный exporter')
    if policy.mask_spans:
        return MaskingSpanExporter(exporter, semantic_mapping=semantic_mapping)
    if semantic_mapping is not None:
        return SemanticMappingSpanExporter(exporter, semantic_mapping)
    return exporter


def _register_provider(
    config_or_policy: Any, backend: Any | None = None, descriptor: ExporterDescriptor | None = None
) -> Any:
    """Создать `TracerProvider` с процессором и exporter'ом адаптера.

    Поддерживает как нейтральный вызов `(policy, backend, descriptor)`, так и
    совместимый одноаргументный вызов с конфигом, у которого есть
    `to_tracing_setup()`.
    """
    if backend is None:
        policy, resolved_backend = _coerce_setup(config_or_policy, None)
        if resolved_backend is None:
            raise TracingError('backend не настроен для трейсинга')
        resolved_descriptor = _describe_backend(resolved_backend, policy, _backend_id(resolved_backend, policy))
    else:
        policy = (
            config_or_policy
            if isinstance(config_or_policy, TracingPolicy)
            else policy_from_config_like(config_or_policy)
        )
        resolved_backend = backend
        resolved_descriptor = descriptor or _describe_backend(
            resolved_backend, policy, _backend_id(resolved_backend, policy)
        )

    exporter = _build_pipeline_exporter(policy, resolved_backend, resolved_descriptor)
    resource = _resource_attributes(policy, resolved_descriptor)
    try:
        from openinference.instrumentation import TracerProvider as OpenInferenceTracerProvider  # noqa: PLC0415 - OpenInference-обёртка
    except ImportError:
        from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - базовый fallback

        provider: Any = TracerProvider(resource=resource)
    else:
        provider = OpenInferenceTracerProvider(config=_trace_config(policy), resource=resource)

    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor  # noqa: PLC0415 - ленивый импорт OTel

    if policy.batch:
        processor: Any = BatchSpanProcessor(exporter, schedule_delay_millis=_resolve_schedule_delay(policy))
    else:
        processor = SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    return provider


def _instrument(  # noqa: C901 - явная ветка auto-инструментаторов с cleanup при ошибке
    config: Any,
    provider: Any,
    *,
    sink: list[Any] | None = None,
) -> tuple[str, ...]:
    """Включить инструментаторы OpenInference с проектным `TraceConfig`."""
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
    """Вернуть инструментатор LangChain либо поднять `TracingNotInstalledError`."""
    try:
        from openinference.instrumentation.langchain import (  # noqa: PLC0415 - ленивый импорт
            LangChainInstrumentor,
        )
    except ImportError as exc:
        raise TracingNotInstalledError(
            'openinference-instrumentation-langchain', 'трейсинга LangChain/LangGraph'
        ) from exc
    return LangChainInstrumentor()


def _trace_config(config: Any) -> Any:
    """Собрать `TraceConfig` OpenInference по настройкам приватности."""
    from openinference.instrumentation import TraceConfig  # noqa: PLC0415 - ленивый импорт

    if config is not None and getattr(config, 'capture_content', False):
        return TraceConfig()
    return TraceConfig(hide_inputs=True, hide_outputs=True, hide_input_messages=True, hide_output_messages=True)


def _disabled(
    policy: TracingPolicy,
    display: str,
    backend_id: str,
    reason: str,
    *,
    health: Any = None,
    descriptor: ExporterDescriptor | None = None,
    backend: Any = None,
    backend_closed: bool = False,
) -> TracingHandle:
    """Собрать handle выключенного трейсинга."""
    project = (
        (descriptor.project_name if descriptor is not None else '') or policy.project_name or policy.backend or display
    )
    endpoint = (descriptor.endpoint if descriptor is not None else '') or policy.endpoint
    ui_url = descriptor.ui_url if descriptor is not None else policy.ui_url
    return TracingHandle(
        enabled=False,
        project_name=project,
        endpoint=endpoint,
        ui_url=ui_url,
        reason=reason,
        health=health,
        config=policy,
        backend=backend,
        backend_id=backend_id,
        backend_closed=backend_closed,
    )


def _autostart_hint(backend: Any, policy: TracingPolicy) -> str:
    """Вернуть подсказку backend'а по недоступному коллектору."""
    hint = getattr(backend, 'autostart_hint', None)
    if callable(hint):
        try:
            value = hint(policy)
            if isinstance(value, str) and value:
                return value
        except Exception as exc:  # noqa: BLE001 - подсказка не должна ломать деградацию
            _log.debug('подсказка backend не получена', extra={'error_type': type(exc).__name__})
    return 'проверьте доступность коллектора и настройки трейсинга'


__all__ = [
    'SCHEDULE_DELAY_ENV',
    'SERVICE_VERSION_ENV',
    'TracingHandle',
    'capture_content_enabled',
    'current_handle',
    'flush_tracing',
    'is_tracing_enabled',
    'set_default_backend_resolver',
    'setup_tracing',
    'shutdown_tracing',
]
