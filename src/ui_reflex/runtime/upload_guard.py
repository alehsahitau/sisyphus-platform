"""Ограничение тела загрузки до парсинга multipart.

Reflex принимает файл на `/_upload` и передаёт обработчику уже разобранный
`UploadFile`; компонентный `max_size` действует на клиенте и не защищает сервер.
Политика общего `BodyLimitMiddleware` отклоняет слишком большое тело по
`Content-Length` и по факту потока, поэтому дорогая обработка и spool-файл не
создаются.
"""

from __future__ import annotations

from src.infrastructure.logging import get_logger
from src.ui_reflex.runtime.body_limit import BodyLimitPolicy, PayloadTooLargeError

__all__ = ['MAX_UPLOAD_BYTES', 'upload_body_limit_policy']

_log = get_logger(__name__)

#: Лимит тела: 5 МБ файла + запас на multipart-заголовки.
MAX_UPLOAD_BYTES = 6 * 1024 * 1024

#: Совместимый алиас внутреннего сигнала для тестов middleware.
_PayloadTooLargeError = PayloadTooLargeError


def upload_body_limit_policy(*, max_bytes: int = MAX_UPLOAD_BYTES) -> BodyLimitPolicy:
    """Собрать потоковую политику для `/_upload`."""
    return BodyLimitPolicy(
        max_bytes=max_bytes,
        path_suffixes=('/_upload',),
        mode='stream',
        warning_event='загрузка отклонена по размеру',
        invalid_length_event='загрузка: Content-Length не число',
        include_max_bytes=True,
        log=lambda: _log,
    )
