"""Стендовая доставка: ссылка возвращается вызывающему коду, письмо не уходит.

Это не «тихая отправка»: `inline_delivery=True` означает, что HTTP-граница
вернёт ссылку в ответе. URL не логируется — токен в логе равен утечке
credential.
"""

from __future__ import annotations

import logging

__all__ = ['DevPasswordResetMailer']

_log = logging.getLogger(__name__)


class DevPasswordResetMailer:
    """Доставка без SMTP для локального стенда и тестов."""

    @property
    def available(self) -> bool:
        """Почта не нужна: ссылка отдаётся в ответе."""
        return True

    @property
    def inline_delivery(self) -> bool:
        """Ссылку нужно вернуть в HTTP-ответе."""
        return True

    async def send_password_reset(self, *, email: str, reset_url: str, locale: str = 'ru') -> None:
        """Зафиксировать факт формирования ссылки без адреса и токена в логе.

        Args:
            email: Адрес получателя; в лог не попадает.
            reset_url: Ссылка с токеном; не логируется.
            locale: Язык письма (зарезервирован под шаблоны).
        """
        del email, reset_url, locale
        _log.debug('ссылка восстановления сформирована (доставка отключена)')
