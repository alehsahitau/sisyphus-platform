"""Настройки опционального sandbox-workspace (префикс `SANDBOX_`).

Sandbox — локальная/бенчмарк-возможность, а не production-хранилище: по
умолчанию выключен, в production запрещён fail-closed до подтверждения
изолированной инфраструктуры, а при недоступном провайдере вне prod сборщик
может откатиться на VFS со скиллами. Секреты провайдера живут только в
`SecretStr`/env и не попадают в дамп конфига.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import ClassVar

from pydantic import Field, SecretStr, field_validator

from src.infrastructure.config.app_config import BaseAppConfig

__all__ = ['SandboxConfig', 'SandboxProviderKind', 'parse_memory_limit_bytes']

_IDENTIFIER_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,40}$')
_RUNTIME_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,31}$')
_MEMORY_LIMIT_RE = re.compile(r'^([1-9]\d*)([bBkKmMgG])?$')

_MIN_MEMORY_BYTES = 64 * 1024 * 1024
_MAX_MEMORY_BYTES = 8 * 1024 * 1024 * 1024
_MEMORY_MULTIPLIERS: dict[str, int] = {
    '': 1,
    'b': 1,
    'k': 1024,
    'm': 1024 * 1024,
    'g': 1024 * 1024 * 1024,
}


def parse_memory_limit_bytes(value: str) -> int:
    """Разобрать Docker-формат лимита памяти (`256m`, `1g`, `67108864`) в байты."""
    normalized = value.strip()
    match = _MEMORY_LIMIT_RE.match(normalized)
    if match is None:
        raise ValueError(f'memory_limit имеет недопустимый формат: {value!r} (пример: 512m, 1g)')
    amount = int(match.group(1))
    unit = (match.group(2) or '').lower()
    total = amount * _MEMORY_MULTIPLIERS[unit]
    if total < _MIN_MEMORY_BYTES or total > _MAX_MEMORY_BYTES:
        raise ValueError('memory_limit должен быть в диапазоне от 64m до 8g')
    return total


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
        memory_limit: Лимит памяти Docker-контейнера (64m..8g, swap запрещён).
        cpu_limit: Лимит CPU Docker-контейнера.
        pids_limit: Лимит процессов Docker-контейнера.
        tmpfs_size_mb: Размер `/tmp` tmpfs внутри контейнера (МБ).
        workspace_ttl_sec: Время жизни управляемого workspace до очистки (сек).
        max_workspaces_per_user: Квота активных workspace на одного владельца.
        max_total_workspaces: Глобальная квота активных workspace на провайдер.
        max_file_bytes: Предел размера одного файла при upload/download (байты).
        docker_bin: Явный путь к Docker CLI; пустая строка — поиск в PATH.
        docker_runtime: Опциональный OCI runtime (`--runtime`, например `runsc`).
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
    max_output_bytes: int = Field(default=100_000, ge=1024, le=5_000_000)
    memory_limit: str = Field(default='512m', min_length=2)
    cpu_limit: float = Field(default=1.0, gt=0, le=32)
    pids_limit: int = Field(default=128, ge=16, le=1024)
    tmpfs_size_mb: int = Field(default=64, ge=16, le=512)
    workspace_ttl_sec: int = Field(default=3600, ge=60, le=86_400)
    max_workspaces_per_user: int = Field(default=5, ge=1, le=50)
    max_total_workspaces: int = Field(default=50, ge=1, le=500)
    max_file_bytes: int = Field(default=10_485_760, ge=1024, le=104_857_600)
    docker_bin: str = ''
    docker_runtime: str = ''
    e2b_api_key: SecretStr = SecretStr('')
    e2b_template: str = ''
    e2b_timeout_sec: int = Field(default=600, ge=1, le=86_400)

    @field_validator('image')
    @classmethod
    def _validate_image(cls, value: str) -> str:
        """Отклонить пустой образ, пробелы и ведущий дефис (защита argv)."""
        normalized = value.strip()
        if not normalized or normalized.startswith('-') or any(ch.isspace() for ch in normalized):
            raise ValueError('image должен быть непустой ссылкой на образ без пробелов и ведущего "-"')
        return normalized

    @field_validator('container_prefix')
    @classmethod
    def _validate_container_prefix(cls, value: str) -> str:
        """Отклонить пустой или небезопасный префикс имён контейнеров/volume-ов."""
        normalized = value.strip()
        if not _IDENTIFIER_RE.match(normalized):
            raise ValueError('container_prefix должен содержать только [a-zA-Z0-9_.-] и начинаться с буквы/цифры')
        return normalized

    @field_validator('docker_runtime')
    @classmethod
    def _validate_docker_runtime(cls, value: str) -> str:
        """Проверить имя OCI runtime; пустая строка означает дефолт daemon."""
        normalized = value.strip()
        if not normalized:
            return ''
        if not _RUNTIME_RE.match(normalized):
            raise ValueError('docker_runtime должен содержать только [a-zA-Z0-9_.-] и начинаться с буквы/цифры')
        return normalized

    @field_validator('memory_limit')
    @classmethod
    def _validate_memory_limit(cls, value: str) -> str:
        """Проверить формат и границы лимита памяти Docker."""
        normalized = value.strip()
        parse_memory_limit_bytes(normalized)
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
        """Проверить кросс-полевые лимиты и fail-closed запрет в production.

        Raises:
            ValueError: Нарушены квоты или `SANDBOX_ENABLED=true` при `APP_ENV=prod`.
        """
        if self.max_workspaces_per_user > self.max_total_workspaces:
            raise ValueError('max_workspaces_per_user не может превышать max_total_workspaces')
        if self.is_production and self.enabled:
            raise ValueError(
                'SANDBOX_ENABLED запрещён в production (fail-closed): не подтверждены '
                'изолированный daemon, runtime с изоляцией ядра и квота диска volume '
                '(см. scripts/ops/sandbox_ops.py readiness)'
            )
