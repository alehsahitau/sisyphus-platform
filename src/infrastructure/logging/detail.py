"""Короткая выдержка из исключения для структурного лога.

`extra['detail']` — диагностика, а не сообщение: маскирование обязательно, а
предел длины общий. Копии `mask_text(str(exc))[:300]` стояли в middleware,
рантайме и ретраях с двумя разными пределами, поэтому одно и то же исключение
описывалось по-разному в зависимости от слоя.
"""

from __future__ import annotations

from src.infrastructure.masking import mask_text

__all__ = ['ERROR_DETAIL_LIMIT', 'RETRY_DETAIL_LIMIT', 'masked_error_detail']

#: Предел выдержки для ошибки, которая прерывает шаг.
ERROR_DETAIL_LIMIT = 300

#: Предел выдержки для промежуточной попытки: лог повторяется на каждый retry.
RETRY_DETAIL_LIMIT = 240


def masked_error_detail(exc: BaseException, *, limit: int = ERROR_DETAIL_LIMIT) -> str:
    """Замаскировать текст исключения и обрезать его до предела.

    Args:
        exc: Исключение, которое попадает в лог как диагностика.
        limit: Предел длины выдержки; по умолчанию — предел для терминальной ошибки.

    Returns:
        Замаскированная строка без PII и секретов.
    """
    return mask_text(str(exc))[:limit]
