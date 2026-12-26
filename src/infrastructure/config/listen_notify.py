"""Настройки LISTEN/NOTIFY (`LISTEN_NOTIFY_`): эмиссия сигналов UI и воркеру.

Секрет нужен для HMAC-канала без открытого `user_id`. Явный `LISTEN_NOTIFY_SECRET`
сильнее; если он пуст, берётся `APPLICATION_KEY` или `REFLEX_SECRET_KEY` из
окружения процесса. В production включённый LISTEN/NOTIFY без секрета
запрещён инвариантом. DSN слушателя в конфиг не входит: его читает UI-клиент
из `SISYPHUS_LISTEN_DSN` / `SISYPHUS_WORKER_LOCK_DSN`.
"""

from __future__ import annotations

import os
from typing import ClassVar

from pydantic import Field, SecretStr

from src.infrastructure.config.app_config import BaseAppConfig
from src.infrastructure.config.secrets import APPLICATION_KEY_ENV

__all__ = ['REFLEX_SECRET_KEY_ENV', 'ListenNotifyConfig']

REFLEX_SECRET_KEY_ENV = 'REFLEX_SECRET_KEY'  # noqa: S105 - имя переменной окружения, не секрет


class ListenNotifyConfig(BaseAppConfig):
    """Параметры эмиссии `pg_notify` и ритма сверки UI-слушателя."""

    model_config = BaseAppConfig.build_config(env_prefix='LISTEN_NOTIFY_')
    config_files: ClassVar[tuple[str, ...]] = ()
    secret_field_names: ClassVar[frozenset[str]] = BaseAppConfig.secret_field_names | {'secret'}

    enabled: bool = False
    reconcile_interval_seconds: float = Field(default=12.0, ge=10.0, le=15.0)
    secret: SecretStr = SecretStr('')

    def resolved_secret(self) -> str:
        """Вернуть секрет подписи канала: явный, затем `APPLICATION_KEY`, затем `REFLEX_SECRET_KEY`."""
        own = self.secret.get_secret_value().strip()
        if own:
            return own
        for env_name in (APPLICATION_KEY_ENV, REFLEX_SECRET_KEY_ENV):
            value = os.getenv(env_name, '').strip()
            if value:
                return value
        return ''

    def check_invariants(self) -> None:
        """В production включённый LISTEN/NOTIFY обязан иметь секрет подписи."""
        if self.is_production and self.enabled and not self.resolved_secret():
            raise ValueError(
                'LISTEN_NOTIFY_ENABLED=true в production требует LISTEN_NOTIFY_SECRET '
                '(или APPLICATION_KEY / REFLEX_SECRET_KEY)'
            )
