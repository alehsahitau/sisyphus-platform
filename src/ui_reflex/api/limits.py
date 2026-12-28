"""Границы API v1: лимит JSON-тела и размеры страниц."""

from __future__ import annotations

__all__ = [
    'DEFAULT_CONVERSATION_PAGE',
    'DEFAULT_EVENT_PAGE',
    'DEFAULT_RUN_PAGE',
    'MAX_CITATION_KIND_CHARS',
    'MAX_IDEMPOTENCY_KEY_CHARS',
    'MAX_JSON_BODY_BYTES',
]

#: Лимит JSON-тела write-эндпоинтов (ожидание W4): больше — `413`.
MAX_JSON_BODY_BYTES = 64 * 1024

#: Максимальная длина `Idempotency-Key` (W4 использует; W2 не парсит ключ).
MAX_IDEMPOTENCY_KEY_CHARS = 128

#: Граница query-параметра `kind` detail-маршрута citation: длиннее — `422`.
MAX_CITATION_KIND_CHARS = 64

#: Размер страницы по умолчанию для списка разговоров.
DEFAULT_CONVERSATION_PAGE = 50

#: Размер страницы по умолчанию для списка запусков.
DEFAULT_RUN_PAGE = 50

#: Размер страницы по умолчанию для журнала событий.
DEFAULT_EVENT_PAGE = 200
