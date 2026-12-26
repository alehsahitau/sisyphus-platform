"""Адаптеры Secret Vault: PostgreSQL-хранилище зашифрованных секретов."""

from src.infrastructure.persistence.secrets.secret_repository_postgres import PostgresUserSecretRepository

__all__ = ['PostgresUserSecretRepository']
