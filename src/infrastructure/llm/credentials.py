"""Разрешение credential app-соединений на границе сборки клиента.

Ключ читается из профиля (`api_key`), затем из явной ссылки `credential_ref`
(имя переменной окружения), затем из исторической глобальной env-переменной
вида провайдера. Значение не логируется и не попадает в каталог.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from src.agent_core.models.settings import ApiProviderProfile, ProviderKind, ProviderProfile

if TYPE_CHECKING:
    from src.agent_core.models.settings import LLMConfig
    from src.domain.llm_resolution import ProviderConnection

__all__ = ['ConfigAppCredentialResolver']


class ConfigAppCredentialResolver:
    """Адаптер чтения ключа app-профиля из `LLMConfig`/окружения."""

    def __init__(self, config: LLMConfig) -> None:
        """Запомнить конфигурацию, из которой читаются app-профили."""
        self._config = config

    def has_credential(self, connection: ProviderConnection) -> bool:
        """Есть ли у app-соединения непустой ключ доступа."""
        return self.resolve(connection) is not None

    def resolve(self, connection: ProviderConnection) -> str | None:
        """Вернуть ключ app-соединения либо `None`, не раскрывая его в логах."""
        profile = self._profile(connection.provider_id)
        if not isinstance(profile, ApiProviderProfile):
            return None
        if profile.api_key is not None:
            value = profile.api_key.get_secret_value().strip()
            if value:
                return value
        credential_ref = (profile.credential_ref or connection.credential_ref or '').strip()
        if credential_ref:
            value = os.getenv(credential_ref)
            if value and value.strip():
                return value.strip()
        env_var = self._global_env_var(profile.provider_kind)
        if env_var:
            value = os.getenv(env_var)
            if value and value.strip():
                return value.strip()
        return None

    def _profile(self, provider_id: str) -> ProviderProfile | None:
        """Найти профиль конфигурации; неизвестный профиль даёт `None`."""
        try:
            return self._config.profile(provider_id)
        except Exception:  # noqa: BLE001 - отсутствие профиля не должно утекать в UI/логи
            return None

    def _global_env_var(self, kind: ProviderKind) -> str:
        """Вернуть историческую глобальную переменную ключа вида провайдера."""
        mapping = getattr(self._config, 'api_key_env_vars', None)
        if isinstance(mapping, dict):
            return str(mapping.get(kind, '') or '').strip()
        return ''
