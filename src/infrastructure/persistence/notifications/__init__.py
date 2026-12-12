"""Адаптеры хранения уведомлений."""

from src.infrastructure.persistence.notifications.postgres import PostgresNotificationRepository

__all__ = ['PostgresNotificationRepository']
