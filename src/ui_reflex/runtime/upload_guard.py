"""Ограничение тела загрузки до парсинга multipart.

Reflex принимает файл на `/_upload` и передаёт обработчику уже разобранный
`UploadFile`; компонентный `max_size` действует на клиенте и не защищает сервер.
Middleware отклоняет слишком большое тело по `Content-Length` и по факту потока,
поэтому дорогая обработка и spool-файл не создаются.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.logging import get_logger
from src.ui_reflex.runtime.body_limit import BodyLimitMiddleware, BodyLimitPolicy, PayloadTooLargeError

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Scope

__all__ = ['UploadSizeLimitMiddleware']

_log = get_logger(__name__)

#: Лимит тела: 5 МБ файла + запас на multipart-заголовки.
MAX_UPLOAD_BYTES = 6 * 1024 * 1024

#: Совместимый алиас внутреннего сигнала для тестов middleware.
_PayloadTooLargeError = PayloadTooLargeError


def _is_upload(scope: Scope) -> bool:
    """Лимит действует только на HTTP-запросы `/_upload`."""
    return str(scope.get('type', '')) == 'http' and str(scope.get('path', '')).endswith('/_upload')


class UploadSizeLimitMiddleware(BodyLimitMiddleware):
    """Отклонять `/_upload` больше лимита до дорогой обработки."""

    def __init__(self, app: ASGIApp, *, max_bytes: int = MAX_UPLOAD_BYTES) -> None:
        """Сохранить приложение и лимит."""
        super().__init__(
            app,
            policy=BodyLimitPolicy(
                max_bytes=max_bytes,
                matches=_is_upload,
                log=lambda: _log,
                warning_event='загрузка отклонена по размеру',
                invalid_length_event='загрузка: Content-Length не число',
                rejection_message='Файл больше допустимого размера.',
                rejection_params=True,
                include_max_bytes=True,
            ),
        )
