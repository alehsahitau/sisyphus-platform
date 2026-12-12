"""Production-реализация без SMTP: честный отказ вместо фиктивной отправки."""

from __future__ import annotations

from src.application.errors import MailNotConfiguredError

__all__ = ['UnavailablePasswordResetMailer']


class UnavailablePasswordResetMailer:
    """Почта не настроена: сценарий обязан отказать до обращения к БД."""

    @property
    def available(self) -> bool:
        """Доставка недоступна."""
        return False

    @property
    def inline_delivery(self) -> bool:
        """Ссылка в ответе не возвращается никогда."""
        return False

    async def send_password_reset(self, *, email: str, reset_url: str, locale: str = 'ru') -> None:
        """Отказать: вызов означает ошибку ветки, а не штатную доставку.

        Raises:
            MailNotConfiguredError: Всегда.
        """
        del email, reset_url, locale
        raise MailNotConfiguredError('Отправка писем не настроена. Обратитесь к администратору.')
