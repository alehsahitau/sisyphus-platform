"""Логирование приложения: настройки в `LoggingConfig`, реализация в `logger.py`."""

from src.infrastructure.logging.correlation import (
    CORRELATION_KEYS,
    mask_json_metadata_preserving_correlation,
    mask_mapping_preserving_correlation,
)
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
    'CORRELATION_KEYS',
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
    'mask_json_metadata_preserving_correlation',
    'mask_mapping_preserving_correlation',
    'masked_error_detail',
    'setup_logging',
]
