"""Логирование приложения: настройки в `config/logging.toml`, реализация в `logger.py`."""

from src.infrastructure.logging.detail import (
    ERROR_DETAIL_LIMIT,
    RETRY_DETAIL_LIMIT,
    masked_error_detail,
)
from src.infrastructure.logging.logger import (
    FATAL,
    AppLogger,
    ContextLogger,
    JsonFormatter,
    MaskingFilter,
    ProfileFilter,
    bind_log_context,
    clear_log_context,
    current_log_context,
    current_profile,
    get_logger,
    log_context,
    setup_logging,
)
from src.infrastructure.logging.settings import LoggingConfig

__all__ = [
    'ERROR_DETAIL_LIMIT',
    'FATAL',
    'RETRY_DETAIL_LIMIT',
    'AppLogger',
    'ContextLogger',
    'JsonFormatter',
    'LoggingConfig',
    'MaskingFilter',
    'ProfileFilter',
    'bind_log_context',
    'clear_log_context',
    'current_log_context',
    'current_profile',
    'get_logger',
    'log_context',
    'masked_error_detail',
    'setup_logging',
]
