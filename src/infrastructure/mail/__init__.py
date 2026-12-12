"""Доставка ссылок восстановления.

SMTP-инфраструктуры в контуре нет, поэтому реализаций две: стенд без почты
возвращает ссылку прямо в ответе (только `APP_ENV != prod`), а production
честно сообщает, что почта не настроена. Ложное «письмо отправлено» запрещено:
владелец аккаунта не получил бы ссылку и не понял почему.
"""

from __future__ import annotations

from src.infrastructure.config.app_config import Environment
from src.infrastructure.mail.dev import DevPasswordResetMailer
from src.infrastructure.mail.unavailable import UnavailablePasswordResetMailer

__all__ = [
    'DevPasswordResetMailer',
    'UnavailablePasswordResetMailer',
    'build_password_reset_mailer',
]


def build_password_reset_mailer(profile: Environment) -> DevPasswordResetMailer | UnavailablePasswordResetMailer:
    """Выбрать доставку по профилю: dev-ссылка физически недоступна в prod."""
    if profile is Environment.PROD:
        return UnavailablePasswordResetMailer()
    return DevPasswordResetMailer()
