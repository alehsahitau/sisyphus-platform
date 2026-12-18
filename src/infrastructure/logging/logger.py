"""Логирование приложения.

Модуль настраивает единый логгер, читая параметры из `LoggingConfig`
(`config/logging.toml` + env `LOG_*`). Уровень и формат по умолчанию зависят от
профиля запуска (`APP_ENV`):

    * `local`  -> DEBUG, человекочитаемый текст;
    * остальные профили -> INFO, JSON-строки для сборщиков логов.

Таксономия уровней логирования в проекте:
    * `DEBUG`   — всё, что нужно для точечной отладки: вход/выход функции, параметры
                  без PII, ветки, кэш, размеры, `rowcount`, длительности, шаги middleware;
    * `INFO`    — только ключевые бизнес-события и жизненный цикл: вход/выход
                  пользователя, приём и финал запуска, HITL-решение, старт/стоп сервиса,
                  удаление данных, делегирование саб-агенту;
    * `WARNING` — ожидаемый отказ без ошибки: ACL/CSRF-отказ, истёкшая сессия,
                  достижение мягкого лимита, retry, пустой результат, чужой advisory lock;
    * `ERROR`   — ошибка, после которой happy-path не потерян: fallback/деградация
                  сработала, операция пользователя провалилась, процесс продолжает работу;
    * `FATAL`   — критичная ошибка, ломающая happy-path без fallback: приложение не
                  стартует, запуск нельзя финализировать, недоступен обязательный
                  коллектор при `required=True`, нарушена граница приватности
                  `FallbackPrivacyError`.

Явное переопределение — через `LOG_LEVEL` / `LOG_FORMAT` либо аргументы
`setup_logging(level=..., json_format=...)`.

Example:
    ```python
    from src.infrastructure.logging import get_logger, log_context, setup_logging

    setup_logging()  # один раз на входе в приложение
    log = get_logger(__name__)
    with log_context(session_id='s-1', user_id='u-42'):
        log.debug('виден только при APP_ENV=local')
        log.info('запрос обработан', extra={'duration_ms': 42})
        log.fatal('критическая ошибка инициализации')
    ```
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from src.infrastructure.config.app_config import detect_profile
from src.infrastructure.logging.settings import LoggingConfig
from src.infrastructure.masking.masker import mask_data, mask_text

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable, Mapping, MutableMapping

#: Числовой уровень `FATAL` (50) — каноническое имя критического уровня в проекте.
FATAL: int = logging.FATAL

#: Namespaces модульных логгеров слоёв, которые не импортируют `src.infrastructure`:
#: `src.*` — приложение, agent_core и UI-адаптер.
_SOURCE_NAMESPACES: tuple[str, ...] = ('src',)
logging.addLevelName(FATAL, 'FATAL')

#: Task-local контекст структурированных полей лога (`session_id`, `user_id`, `agent`, `trace_id`, `span_id`).
_LOG_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    'sisyphus_log_context',
    default=None,
)


class AppLogger(logging.Logger):
    """Расширенный класс `logging.Logger` с типизированным методом `.fatal()`."""

    def fatal(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Записать критическую ошибку уровня `FATAL` (50).

        Используется для критических сбоев приложения, падений и ошибок,
        влекущих сильный эффект на бизнес-логику.

        Args:
            msg: Сообщение лога.
            *args: Аргументы форматирования сообщения.
            **kwargs: Дополнительные параметры (`extra`, `exc_info`, `stack_info`, `stacklevel`).
        """
        if self.isEnabledFor(FATAL):
            self._log(FATAL, msg, args, **kwargs)


logging.setLoggerClass(AppLogger)


def current_profile() -> str:
    """Вернуть профиль запуска из окружения.

    Returns:
        Значение `APP_ENV` в нижнем регистре либо `local`.
    """
    return detect_profile().value


def current_log_context() -> dict[str, Any]:
    """Вернуть копию текущего `contextvars`-контекста логирования.

    Returns:
        Словарь активных контекстных полей (пустой, если контекст не задан).
    """
    ctx = _LOG_CONTEXT.get()
    return dict(ctx) if ctx else {}


def bind_log_context(**fields: Any) -> dict[str, Any]:
    """Добавить или обновить поля в текущем `contextvars`-контексте логирования.

    Поля со значением `None` или пустой строкой `''` игнорируются, чтобы не засорять
    структурированные логи пустыми ключами.

    Args:
        **fields: Ключи и значения контекста (`session_id`, `user_id`, `agent` и др.).

    Returns:
        Обновлённый словарь контекста.
    """
    clean = {k: v for k, v in fields.items() if v is not None and v != ''}
    current = dict(_LOG_CONTEXT.get() or {})
    if clean:
        current.update(clean)
        _LOG_CONTEXT.set(current)
    return current


def clear_log_context() -> None:
    """Очистить `contextvars`-контекст логирования текущей задачи."""
    _LOG_CONTEXT.set(None)


@contextlib.contextmanager
def log_context(**fields: Any) -> Generator[None, None, None]:
    """Временно привязать структурированные поля к записям лога внутри блока.

    Безопасен для вложенных вызовов и асинхронных корутин: при выходе из блока
    восстанавливается previous-value. `ContextVar.reset(token)` здесь не годится:
    async-генератор может продвигаться из другой задачи, и токен тогда чужой.

    Args:
        **fields: Поля контекста (`session_id`, `user_id`, `thread_id`, `agent`, ...).

    Yields:
        Управление вызывающему коду.
    """
    clean = {k: v for k, v in fields.items() if v is not None and v != ''}
    if not clean:
        yield
        return

    merged = {**(_LOG_CONTEXT.get() or {}), **clean}
    previous = _LOG_CONTEXT.get()
    _LOG_CONTEXT.set(merged)
    try:
        yield
    finally:
        _LOG_CONTEXT.set(previous)


def _extract_valid_span_ids(span: Any) -> dict[str, str]:
    """Вернуть `trace_id` и `span_id` из объекта спана, если его контекст валиден."""
    span_ctx = span.get_span_context() if span is not None else None
    if span_ctx is not None and getattr(span_ctx, 'is_valid', False):
        return {
            'trace_id': f'{span_ctx.trace_id:032x}',
            'span_id': f'{span_ctx.span_id:016x}',
        }
    return {}


def _otel_trace_ids() -> dict[str, str]:
    """Извлечь `trace_id` и `span_id` активного спана OpenTelemetry или LangChain/OpenInference.

    Поскольку `OpenInferenceTracer` в `openinference-instrumentation-langchain` намеренно
    не вызывает `context_api.attach()` для спанов обратных вызовов LangChain, при отсутствии
    активного спана в контексте OTel функция дополнительно опрашивает
    `openinference.instrumentation.langchain.get_current_span()`.

    Returns:
        Словарь с `trace_id` (32 hex) и `span_id` (16 hex) либо пустой словарь.
    """
    try:
        from opentelemetry import trace as trace_api  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

        ids = _extract_valid_span_ids(trace_api.get_current_span())
        if ids:
            return ids
    except Exception:  # noqa: BLE001, S110 - ошибка чтения OTel не должна ломать логирование
        pass

    try:
        from openinference.instrumentation.langchain import (  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
            get_current_span as get_lc_span,
        )

        return _extract_valid_span_ids(get_lc_span())
    except Exception:  # noqa: BLE001 - отсутствие пакета или контекста LangChain безопасно
        return {}


#: Признак того, что сбой маскирования уже показан в `sys.__stderr__`.
_MASKING_FAILURE_REPORTED = False


def _report_masking_failure(exc: BaseException) -> None:
    """Сообщить о сбое маскирования в обход stdlib logging.

    Использовать `logging` здесь нельзя: фильтр вызывается из обработчика, и
    повторный лог из фильтра дал бы рекурсию. Пишем один раз в исходный stderr.
    """
    global _MASKING_FAILURE_REPORTED  # noqa: PLW0603 - одноразовый сигнал процесса
    if _MASKING_FAILURE_REPORTED:
        return
    _MASKING_FAILURE_REPORTED = True
    try:
        print(
            f'sisyphus logging: маскирование не удалось ({type(exc).__name__}); запись заменена на <MASKING_FAILED>',
            file=sys.__stderr__,
        )
    except Exception:  # noqa: BLE001 - диагностика не должна ломать логирование
        return


class MaskingFilter(logging.Filter):
    """Фильтр, маскирующий чувствительные данные в сообщениях, аргументах, `extra` и исключениях."""

    #: Стандартные служебные поля `LogRecord`, которые не нужно маскировать как `extra`.
    _STD_ATTRS: ClassVar[frozenset[str]] = frozenset(
        {
            'args',
            'asctime',
            'created',
            'exc_info',
            'exc_text',
            'filename',
            'funcName',
            'levelname',
            'levelno',
            'lineno',
            'module',
            'msecs',
            'msg',
            'message',
            'name',
            'pathname',
            'process',
            'processName',
            'profile',
            'relativeCreated',
            'stack_info',
            'taskName',
            'thread',
            'threadName',
            'trace_id',
            'span_id',
        }
    )

    #: Набор correlation-ключей трассировки/сессии, чьи имена не являются секретами,
    #: но чьи строковые значения всё равно проверяются контент-правилами `mask_text`.
    _CORRELATION_KEYS: ClassVar[frozenset[str]] = frozenset(
        {'session_id', 'thread_id', 'user_id', 'run_id', 'conversation_id', 'worker_id', 'agent'}
    )

    def filter(self, record: logging.LogRecord) -> bool:
        """Замаскировать полезную нагрузку записи (`msg`, `args`, `extra` и `exc_info`).

        Фильтр работает по принципу fail-closed: если маскирование не удалось,
        запись не выпускается с исходными данными, а заменяется безопасным
        маркером. Иначе сбой правил маскирования превратился бы в утечку PII.

        Args:
            record: Запись лога.

        Returns:
            Всегда `True` — запись не отбрасывается, только очищается.
        """
        try:
            self._mask_record(record)
        except Exception as exc:  # noqa: BLE001 - сбой маскирования не должен пропускать PII
            _report_masking_failure(exc)
            self._fail_closed(record)
        return True

    def _mask_record(self, record: logging.LogRecord) -> None:
        """Замаскировать все каналы утечки записи."""
        self._mask_message(record)
        self._mask_extra(record)
        self._mask_exception(record)

    @staticmethod
    def _mask_message(record: logging.LogRecord) -> None:
        """Замаскировать сообщение и аргументы форматирования."""
        if isinstance(record.msg, str):
            record.msg = mask_data(record.msg)
        elif record.msg is not None:
            record.msg = mask_text(str(record.msg))
        if record.args:
            record.args = mask_data(record.args)

    def _mask_extra(self, record: logging.LogRecord) -> None:
        """Замаскировать пользовательские поля `extra`, сохранив корреляцию."""
        extra_keys = [key for key in record.__dict__ if key not in self._STD_ATTRS]
        if not extra_keys:
            return
        extra_map = {key: record.__dict__[key] for key in extra_keys if key not in self._CORRELATION_KEYS}
        masked_map = mask_data(extra_map)
        if isinstance(masked_map, dict):
            record.__dict__.update(masked_map)
        for corr_key in self._CORRELATION_KEYS:
            if corr_key in record.__dict__ and isinstance(record.__dict__[corr_key], str):
                record.__dict__[corr_key] = mask_text(record.__dict__[corr_key])

    @staticmethod
    def _mask_exception(record: logging.LogRecord) -> None:
        """Замаскировать traceback и `stack_info`."""
        if record.exc_info and record.exc_info[0] is not None:
            formatted = ''.join(traceback.format_exception(*record.exc_info)).rstrip('\n')
            record.exc_text = mask_text(formatted)
        elif record.exc_text:
            record.exc_text = mask_text(record.exc_text)
        if record.stack_info:
            record.stack_info = mask_text(record.stack_info)

    def _fail_closed(self, record: logging.LogRecord) -> None:
        """Заменить запись безопасным маркером, если маскирование не удалось."""
        record.msg = '<MASKING_FAILED>'
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        for key in [key for key in record.__dict__ if key not in self._STD_ATTRS]:
            # Correlation-поля не несут пользовательского текста и нужны для
            # разбора инцидента: сохраняем их, даже когда маскирование упало.
            if key not in self._CORRELATION_KEYS:
                record.__dict__[key] = '<MASKING_FAILED>'


class ProfileFilter(logging.Filter):
    """Фильтр, обогащающий запись профилем запуска, полями `log_context` и `trace_id`/`span_id`."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Проставить атрибут `profile`, контекстные поля и идентификаторы трейса OTel.

        Явные поля, переданные в `extra={...}` конкретного вызова, имеют приоритет
        над фоновым контекстом `log_context`.

        Args:
            record: Запись лога.

        Returns:
            Всегда `True`.
        """
        try:
            record.profile = current_profile()
        except Exception:  # noqa: BLE001 - лог не должен падать из-за неизвестного APP_ENV
            record.profile = 'unknown'
        if record.levelno >= FATAL:
            record.levelname = 'FATAL'

        ctx = _LOG_CONTEXT.get()
        if ctx:
            for key, value in ctx.items():
                if key not in record.__dict__:
                    record.__dict__[key] = value

        for key, value in _otel_trace_ids().items():
            if key not in record.__dict__:
                record.__dict__[key] = value

        return True


class JsonFormatter(logging.Formatter):
    """Форматтер, выводящий записи одной JSON-строкой.

    Поля, переданные через `extra`, попадают в результат как есть. Профиль
    запуска выводится под ключом `env`: у факта «какой стенд» должно быть одно
    имя в логах, а `profile` остаётся внутренним атрибутом `LogRecord`.
    """

    #: Атрибуты записи, которые не дублируются в JSON как отдельные поля.
    INTERNAL_FIELDS: ClassVar[frozenset[str]] = frozenset({'profile'})

    #: Стандартные атрибуты `LogRecord`, не попадающие в блок дополнительных полей.
    #: Список привязан к stdlib, а не к окружению, поэтому остаётся в коде.
    RESERVED: ClassVar[frozenset[str]] = frozenset(
        {
            'args',
            'asctime',
            'created',
            'exc_info',
            'exc_text',
            'filename',
            'funcName',
            'levelname',
            'levelno',
            'lineno',
            'module',
            'msecs',
            'msg',
            'message',
            'name',
            'pathname',
            'process',
            'processName',
            'relativeCreated',
            'stack_info',
            'taskName',
            'thread',
            'threadName',
        }
    )

    def format(self, record: logging.LogRecord) -> str:
        """Собрать JSON-представление записи.

        Args:
            record: Запись лога.

        Returns:
            JSON-строка без переводов строки внутри.
        """
        level_name = 'FATAL' if record.levelno >= FATAL else record.levelname
        payload: dict[str, Any] = {
            'ts': datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec='milliseconds'),
            'level': level_name,
            'env': self._env(record),
            'logger': record.name,
            'message': record.getMessage(),
            'source': f'{record.module}:{record.funcName}:{record.lineno}',
        }
        payload.update(self._extra_fields(record))

        if record.exc_text:
            payload['exception'] = record.exc_text
        elif record.exc_info:
            payload['exception'] = mask_text(self.formatException(record.exc_info))
        if record.stack_info:
            payload['stack'] = mask_text(self.formatStack(record.stack_info))

        return json.dumps(payload, ensure_ascii=False, default=str)

    def _extra_fields(self, record: logging.LogRecord) -> dict[str, Any]:
        """Извлечь пользовательские поля записи.

        Args:
            record: Запись лога.

        Returns:
            Словарь полей, добавленных через `extra` или фильтры.
        """
        return {
            key: value
            for key, value in record.__dict__.items()
            if key not in self.RESERVED and key not in self.INTERNAL_FIELDS
        }

    @staticmethod
    def _env(record: logging.LogRecord) -> str:
        """Вернуть профиль запуска для записи.

        `ProfileFilter` уже проставил `profile`; при прямом использовании
        форматтера (без фильтра) профиль читается из `APP_ENV`. Неизвестное
        значение не роняет лог: строка важнее классификации.

        Args:
            record: Запись лога.

        Returns:
            Имя профиля либо `unknown`.
        """
        profile = getattr(record, 'profile', '')
        if profile:
            return str(profile)
        try:
            return current_profile()
        except Exception:  # noqa: BLE001 - лог не должен падать из-за неизвестного APP_ENV
            return 'unknown'


def build_handler(
    config: LoggingConfig,
    *,
    stream: Any = None,
    json_format: bool | None = None,
    mask: bool | None = None,
) -> logging.Handler:
    """Создать обработчик вывода логов.

    Args:
        config: Конфиг логирования.
        stream: Поток вывода; по умолчанию `sys.stderr`.
        json_format: Принудительный выбор формата; при `None` решает конфиг.
        mask: Включить маскирование; при `None` берётся `config.mask`.

    Returns:
        Настроенный `StreamHandler`.
    """
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    as_json = config.use_json() if json_format is None else json_format
    use_mask = config.mask if mask is None else mask
    handler.setFormatter(
        JsonFormatter() if as_json else logging.Formatter(config.text_format, datefmt=config.text_date_format)
    )

    handler.addFilter(ProfileFilter())
    if use_mask:
        handler.addFilter(MaskingFilter())
    return handler


def setup_logging(
    *,
    config: LoggingConfig | None = None,
    name: str | None = None,
    level: int | str | None = None,
    json_format: bool | None = None,
    stream: Any = None,
    mask: bool | None = None,
    quiet_loggers: Iterable[str] | None = None,
    force: bool = False,
) -> AppLogger:
    """Настроить логгер приложения. Повторные вызовы безопасны.

    Args:
        config: Конфиг логирования; при `None` используется `LoggingConfig.load()`.
        name: Имя логгера; при `None` берётся `config.name`.
        level: Явный уровень; при `None` решают `LOG_LEVEL` и профиль запуска.
        json_format: Принудительный формат вывода; при `None` решает конфиг.
        stream: Поток вывода; по умолчанию `sys.stderr`.
        mask: Включить маскирование; при `None` берётся `config.mask`.
        quiet_loggers: Логгеры сторонних библиотек, которым поднимается порог;
            при `None` берётся `config.noisy_loggers`.
        force: Пересоздать обработчики, даже если логгер уже настроен.

    Returns:
        Настроенный логгер.
    """
    logging.addLevelName(FATAL, 'FATAL')
    resolved = config or LoggingConfig.load()
    logger = _ensure_app_logger(logging.getLogger(name or resolved.name))
    resolved_level = resolved.resolve_level(level)

    if (
        logger.handlers
        and _source_handlers_ready()
        and not force
        and stream is None
        and json_format is None
        and mask is None
    ):
        logger.setLevel(resolved_level)
        for namespace in _SOURCE_NAMESPACES:
            logging.getLogger(namespace).setLevel(resolved_level)
        return logger

    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    logger.setLevel(resolved_level)
    logger.addHandler(build_handler(resolved, stream=stream, json_format=json_format, mask=mask))
    logger.propagate = False
    _attach_source_namespaces(resolved, resolved_level, stream=stream, json_format=json_format, mask=mask)
    _attach_root_handler(resolved, resolved_level, stream=stream, json_format=json_format, mask=mask)

    for noisy in resolved.noisy_loggers if quiet_loggers is None else quiet_loggers:
        logging.getLogger(noisy).setLevel(resolved.noisy_level_value)

    return logger


def _attach_source_namespaces(
    config: LoggingConfig,
    level: int,
    *,
    stream: Any,
    json_format: bool | None,
    mask: bool | None,
) -> None:
    """Подключить namespace `src.*` к обработчику приложения.

    Слои `application`/`agent_core` и UI-адаптер используют стандартный
    `logging.getLogger(__name__)`, чтобы не импортировать `src.infrastructure`.
    Без этой привязки их записи уходят в корневой логгер без обработчика и без
    `MaskingFilter` (PII не маскируется).

    Args:
        config: Конфиг логирования.
        level: Уровень для namespace.
        stream: Поток вывода (по умолчанию `sys.stderr`).
        json_format: Принудительный формат; при `None` решает конфиг.
        mask: Принудительное маскирование; при `None` решает конфиг.
    """
    for namespace in _SOURCE_NAMESPACES:
        source_logger = logging.getLogger(namespace)
        for handler in tuple(source_logger.handlers):
            source_logger.removeHandler(handler)
            handler.close()
        source_logger.setLevel(level)
        source_logger.addHandler(build_handler(config, stream=stream, json_format=json_format, mask=mask))
        source_logger.propagate = False


def _source_handlers_ready() -> bool:
    """Проверить, что каждому namespace'у уже назначен обработчик приложения."""
    return all(logging.getLogger(namespace).handlers for namespace in _SOURCE_NAMESPACES)


def _attach_root_handler(
    config: LoggingConfig,
    level: int,
    *,
    stream: Any,
    json_format: bool | None,
    mask: bool | None,
) -> None:
    """Подключить маскирующий обработчик к root для логов сторонних библиотек.

    `sisyphus` и `src` не пропагируют записи в root, поэтому
    дублей нет. Если root уже настроен снаружи (uvicorn, pytest), не переопределяем
    его: иначе можно потерять обработчики хоста. Уровень root — не ниже `WARNING`,
    чтобы INFO сторонних библиотек не попадал в журнал без запроса.
    """
    root = logging.getLogger()
    if root.handlers:
        return
    handler = build_handler(config, stream=stream, json_format=json_format, mask=mask)
    handler.setLevel(max(level, logging.WARNING))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.WARNING:
        root.setLevel(logging.WARNING)


def _ensure_app_logger(logger: logging.Logger) -> AppLogger:
    """Гарантировать наличие метода `.fatal()` даже на логгерах, созданных до `setLoggerClass`."""
    if not isinstance(logger, AppLogger):
        logger.__class__ = AppLogger
    return logger  # type: ignore[return-value]  # LoggerAdapter приводится к AppLogger


def get_logger(module: str | None = None, /, **context: Any) -> AppLogger | ContextLogger:
    """Вернуть дочерний логгер приложения, настроив его при первом вызове.

    Args:
        module: Имя модуля (обычно `__name__`); префикс имени приложения
            добавляется автоматически и не удваивается.
        context: Постоянные поля, которые попадут в каждую запись.

    Returns:
        Логгер `AppLogger` либо адаптер `ContextLogger` с привязанным контекстом.
    """
    config = LoggingConfig.load()
    root = _ensure_app_logger(logging.getLogger(config.name))
    if not root.handlers or not _source_handlers_ready():
        setup_logging(config=config)

    logger = root if module is None else _ensure_app_logger(logging.getLogger(config.child_name(module)))
    if not context:
        return logger
    return ContextLogger(logger, context)


class ContextLogger(logging.LoggerAdapter[Any]):
    """Адаптер, добавляющий постоянные поля в каждую запись и поддерживающий `.fatal()`."""

    def process(self, msg: Any, kwargs: MutableMapping[str, Any]) -> tuple[Any, MutableMapping[str, Any]]:
        """Слить привязанный контекст с полями конкретного вызова.

        Args:
            msg: Сообщение лога.
            kwargs: Аргументы вызова логгера.

        Returns:
            Кортеж из сообщения и обновлённых аргументов.
        """
        bound: Mapping[str, Any] = self.extra or {}
        kwargs['extra'] = {**bound, **kwargs.get('extra', {})}
        return msg, kwargs

    def fatal(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        """Записать критическую ошибку уровня `FATAL` (50) с привязанным контекстом.

        Args:
            msg: Сообщение лога.
            *args: Аргументы форматирования сообщения.
            **kwargs: Дополнительные параметры (`extra`, `exc_info`, `stack_info`, `stacklevel`).
        """
        self.log(FATAL, msg, *args, **kwargs)

    def bind(self, **context: Any) -> ContextLogger:
        """Создать новый адаптер с дополненным контекстом.

        Args:
            context: Дополнительные поля.

        Returns:
            Новый адаптер поверх того же логгера.
        """
        merged = {**(self.extra or {}), **context}
        return ContextLogger(self.logger, merged)
