"""Настройки опционального sandbox-workspace (префикс `SANDBOX_`).

Sandbox — локальная/бенчмарк-возможность, а не production-хранилище: по
умолчанию выключен, в production запрещён, а при недоступном провайдере
сборщик откатывается на VFS со скиллами. Секреты провайдера живут только в
`SecretStr`/env и не попадают в дамп конфига.
"""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar

from pydantic import Field, SecretStr, field_validator

from src.infrastructure.config.app_config import BaseAppConfig

__all__ = ['SandboxConfig', 'SandboxProviderKind']


class SandboxProviderKind(StrEnum):
    """Поддерживаемые провайдеры sandbox-workspace."""

    DOCKER = 'docker'
    E2B = 'e2b'


class SandboxConfig(BaseAppConfig):
    """Параметры материализованного sandbox-workspace.

    Attributes:
        enabled: Включает sandbox-backend вместо VFS для локального стенда.
        provider: `docker` (локальный default) или `e2b` (опциональный remote).
        fallback_to_vfs: При недоступном провайдере/образе откатываться на VFS.
        image: Docker-образ sandbox (собирается `make sandbox-up`).
        workspace_dir: Материализованный корень workspace внутри песочницы.
        container_prefix: Префикс имён контейнеров/volume-ов Docker.
        state_dir: Каталог локального состояния E2B-сессий (относительно корня).
        command_timeout_sec: Таймаут одной shell-команды.
        max_output_bytes: Предел сохраняемого вывода команды.
        memory_limit: Лимит памяти Docker-контейнера.
        cpu_limit: Лимит CPU Docker-контейнера.
        pids_limit: Лимит процессов Docker-контейнера.
        docker_bin: Явный путь к Docker CLI; пустая строка — поиск в PATH.
        e2b_api_key: API-ключ E2B (секрет, только env/secrets).
        e2b_template: Шаблон E2B; пустая строка — дефолтный шаблон.
        e2b_timeout_sec: Время жизни E2B-песочницы до pause/kill.
    """

    model_config = BaseAppConfig.build_config(env_prefix='SANDBOX_')
    config_files: ClassVar[tuple[str, ...]] = ('config/sandbox.toml',)

    enabled: bool = False
    provider: SandboxProviderKind = SandboxProviderKind.DOCKER
    fallback_to_vfs: bool = True
    image: str = 'sisyphus-sandbox:local'
    workspace_dir: str = '/workspace'
    container_prefix: str = 'sisyphus-sandbox'
    state_dir: str = 'logs/sandbox'
    command_timeout_sec: int = Field(default=60, ge=1, le=3600)
    max_output_bytes: int = Field(default=100_000, ge=1024)
    memory_limit: str = Field(default='512m', min_length=3)
    cpu_limit: float = Field(default=1.0, gt=0, le=32)
    pids_limit: int = Field(default=128, ge=16)
    docker_bin: str = ''
    e2b_api_key: SecretStr = SecretStr('')
    e2b_template: str = ''
    e2b_timeout_sec: int = Field(default=600, ge=1, le=86_400)

    @field_validator('image', 'container_prefix')
    @classmethod
    def _non_empty_identifier(cls, value: str) -> str:
        """Отклонить пустые image/prefix: без них backend не собрать."""
        normalized = value.strip()
        if not normalized:
            raise ValueError('значение не может быть пустым')
        return normalized

    @field_validator('docker_bin')
    @classmethod
    def _strip_docker_bin(cls, value: str) -> str:
        """Обрезать края пути к CLI; пустая строка означает поиск в PATH."""
        return value.strip()

    @field_validator('workspace_dir')
    @classmethod
    def _absolute_workspace_dir(cls, value: str) -> str:
        """Workspace-корень должен быть абсолютным POSIX-путём без `..`."""
        normalized = value.strip().rstrip('/') or '/workspace'
        if not normalized.startswith('/') or normalized == '/' or '..' in normalized.split('/'):
            raise ValueError('workspace_dir должен быть абсолютным путём внутри контейнера, например /workspace')
        return normalized

    def check_invariants(self) -> None:
        """Запретить sandbox в production до отдельного решения по изоляции.

        Raises:
            ValueError: `SANDBOX_ENABLED=true` при `APP_ENV=prod`.
        """
        if self.is_production and self.enabled:
            raise ValueError(
                'SANDBOX_ENABLED запрещён в production: sandbox-контур доступен только локальному стенду и бенчмаркам'
            )
