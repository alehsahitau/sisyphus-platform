"""Адаптеры пользовательских триггеров."""

from src.infrastructure.persistence.triggers.trigger_repository_postgres import PostgresUserTriggerRepository

__all__ = ['PostgresUserTriggerRepository']
