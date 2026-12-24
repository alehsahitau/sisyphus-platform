"""Настройки поддержки: публикация обращений в GitHub.

Флаг доступности самой поддержки живёт в `FeatureConfig` (`config/features.toml`).
Здесь — только единственная внешняя запись: репозиторий, метки и PAT. Токен не
хранится в TOML и не попадает в логи: `SecretStr` + env/secrets.
"""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

__all__ = ['GithubSection', 'SupportConfig']

_REPO = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')


class GithubSection(ConfigSection):
    """Параметры GitHub issue для обращений поддержки."""

    enabled: bool = False
    repo: str = ''
    labels: tuple[str, ...] = ()
    api_url: str = 'https://api.github.com'
    timeout_sec: float = Field(default=10.0, gt=0)
    token: SecretStr = SecretStr('')

    @field_validator('api_url')
    @classmethod
    def _require_https_api_url(cls, value: str) -> str:
        """Не отправлять PAT на открытый HTTP: API обязан быть HTTPS."""
        normalized = value.strip().rstrip('/')
        parsed = urlsplit(normalized)
        if (
            parsed.scheme.lower() != 'https'
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError('SUPPORT_GITHUB__API_URL обязан быть https://-адресом без логина')
        return normalized


class SupportConfig(BaseAppConfig):
    """Настройки поддержки; файл существует, когда включает GitHub-обращения."""

    model_config = BaseAppConfig.build_config(env_prefix='SUPPORT_')
    config_files: ClassVar[tuple[str, ...]] = ('config/support.toml',)

    github: GithubSection = Field(default_factory=GithubSection)

    def check_invariants(self) -> None:
        """Проверить формат репозитория и меток до старта.

        Raises:
            ValueError: Репозиторий не `owner/name` или метка пустая.
        """
        if self.github.repo and not _REPO.match(self.github.repo):
            raise ValueError(f'SUPPORT_GITHUB__REPO должен быть owner/name: {self.github.repo!r}')
        if self.github.enabled and not self.github.repo:
            raise ValueError('SUPPORT_GITHUB__ENABLED=true требует SUPPORT_GITHUB__REPO')
        if any(not label.strip() for label in self.github.labels):
            raise ValueError('SUPPORT_GITHUB__LABELS не может содержать пустые метки')
