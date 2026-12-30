"""Детерминированная проверка готовности и явных блокеров production sandbox.

Модуль оценивает конфигурацию и (опционально) локальный Docker daemon без
внешних сетевых или API-вызовов. Оценка не снимает fail-closed запрет в
`SandboxConfig.check_invariants()`: пока не закрыты блокеры изолированного
daemon, kernel-изоляции и квот диска на volume, `production_allowed=False`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from src.infrastructure.config.app_config import Environment
from src.infrastructure.sandbox.contracts import SandboxUnavailableError
from src.infrastructure.sandbox.docker import DockerCli, _error_text
from src.infrastructure.sandbox.settings import (
    SandboxConfig,
    SandboxProviderKind,
    parse_memory_limit_bytes,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'TRUSTED_ISOLATION_RUNTIMES',
    'ReadinessStatus',
    'SandboxReadinessCheck',
    'SandboxReadinessReport',
    'evaluate_production_readiness',
    'is_digest_pinned_image',
    'sandbox_config_from_env_for_readiness',
]

#: Allowlist OCI runtime с изоляцией ядра (default `runc` делит ядро хоста).
TRUSTED_ISOLATION_RUNTIMES: frozenset[str] = frozenset({'runsc', 'kata', 'kata-runtime', 'kata-qemu', 'kata-fc'})

_DIGEST_RE = re.compile(r'@sha256:[0-9a-f]{64}$')
_PROD_MAX_COMMAND_TIMEOUT_SEC = 300
_PROD_MAX_TTL_SEC = 86_400
_PROD_MAX_MEMORY_BYTES = 2 * 1024 * 1024 * 1024
_PROD_MAX_CPU_LIMIT = 2.0
_PROD_MAX_PIDS_LIMIT = 256
_PROD_MAX_TMPFS_MB = 128
_PROD_MAX_WORKSPACES_PER_USER = 10
_PROD_MAX_TOTAL_WORKSPACES = 100
_PROD_MAX_FILE_BYTES = 25 * 1024 * 1024
_ROOT_USERS = frozenset({'', '0', '0:0', 'root', 'root:root'})


class ReadinessStatus(StrEnum):
    """Статус проверки production-готовности."""

    READY = 'ready'
    BLOCKED = 'blocked'
    FAILED = 'failed'


@dataclass(frozen=True, slots=True)
class SandboxReadinessCheck:
    """Результат одной проверки готовности sandbox."""

    name: str
    status: ReadinessStatus
    summary: str
    blocker_code: str = ''
    details: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать проверку без секретов и PII."""
        return {
            'name': self.name,
            'status': self.status.value,
            'summary': self.summary,
            'blocker_code': self.blocker_code,
            'details': list(self.details),
        }


@dataclass(frozen=True, slots=True)
class SandboxReadinessReport:
    """Сводный отчёт production-готовности sandbox с явными блокерами."""

    overall_status: ReadinessStatus
    production_allowed: bool
    provider: str
    checks: tuple[SandboxReadinessCheck, ...]

    @property
    def blockers(self) -> tuple[SandboxReadinessCheck, ...]:
        """Проверки со статусом `blocked` или `failed`."""
        return tuple(item for item in self.checks if item.status != ReadinessStatus.READY)

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать отчёт в безопасный JSON-словарь."""
        return {
            'overall_status': self.overall_status.value,
            'production_allowed': self.production_allowed,
            'provider': self.provider,
            'blockers': [
                {'name': item.name, 'code': item.blocker_code, 'status': item.status.value, 'summary': item.summary}
                for item in self.blockers
            ],
            'checks': [item.to_dict() for item in self.checks],
        }


def is_digest_pinned_image(image: str) -> bool:
    """Проверить, что ссылка на Docker-образ зафиксирована по `@sha256:...`."""
    return bool(_DIGEST_RE.search(image.strip()))


def sandbox_config_from_env_for_readiness(env: Mapping[str, str]) -> SandboxConfig:
    """Собрать кандидат `SandboxConfig` из снимка env для офлайн-оценки готовности.

    Использует `Environment.LOCAL`, чтобы проинспектировать поля кандидата
    (например, `SANDBOX_ENABLED=true`) без ослабления fail-closed запрета в
    рабочем `APP_ENV=prod`.
    """
    return SandboxConfig.from_env_mapping(env, app_env=Environment.LOCAL)


def evaluate_production_readiness(
    config: SandboxConfig,
    *,
    probe_daemon: bool = False,
    docker: DockerCli | None = None,
) -> SandboxReadinessReport:
    """Оценить готовность `SandboxConfig` к production без внешних сетевых вызовов."""
    checks = (
        _check_prod_policy_gate(),
        _check_provider_trust(config),
        _check_fallback_disabled(config),
        _check_image_digest(config),
        _check_isolation_runtime(config),
        _check_quotas_and_ttl(config),
        _check_daemon_and_storage(config, probe_daemon=probe_daemon, docker=docker),
    )
    if any(item.status == ReadinessStatus.FAILED for item in checks):
        overall = ReadinessStatus.FAILED
    elif any(item.status == ReadinessStatus.BLOCKED for item in checks):
        overall = ReadinessStatus.BLOCKED
    else:
        overall = ReadinessStatus.READY
    return SandboxReadinessReport(
        overall_status=overall,
        production_allowed=overall == ReadinessStatus.READY,
        provider=config.provider.value,
        checks=checks,
    )


def _check_prod_policy_gate() -> SandboxReadinessCheck:
    """Зафиксировать действующий fail-closed запрет production sandbox."""
    return SandboxReadinessCheck(
        name='prod_policy_gate',
        status=ReadinessStatus.BLOCKED,
        blocker_code='prod_ban_active',
        summary='Fail-closed запрет SANDBOX_ENABLED в APP_ENV=prod остаётся активным.',
        details=(
            'compose.prod-like.yml не содержит выделенного изолированного sandbox daemon.',
            'Проброс хостового /var/run/docker.sock в worker запрещён.',
            'Снятие запрета требует подтверждённого isolated runtime и квоты диска volume на стенде.',
        ),
    )


def _check_provider_trust(config: SandboxConfig) -> SandboxReadinessCheck:
    """Проверить, что выбран локально контролируемый изолированный провайдер."""
    if config.provider == SandboxProviderKind.DOCKER:
        return SandboxReadinessCheck(
            name='provider_trust_boundary',
            status=ReadinessStatus.READY,
            summary='Провайдер docker поддерживает детерминированный --network none, read-only rootfs и non-root UID.',
        )
    return SandboxReadinessCheck(
        name='provider_trust_boundary',
        status=ReadinessStatus.FAILED,
        blocker_code='untrusted_or_unverified_provider',
        summary=f'Провайдер {config.provider.value!r} запрещён для production.',
        details=(
            'Внешний SaaS-провайдер E2B не входит в runtime-зависимости pyproject.toml.',
            'Сетевая изоляция и egress-политика E2B не подтверждаются офлайн.',
            'Локальный JSON-файл сессий e2b-sessions.json не подходит для multi-replica worker.',
        ),
    )


def _check_fallback_disabled(config: SandboxConfig) -> SandboxReadinessCheck:
    """Убедиться, что тихий VFS fallback отключён для production-конфигурации."""
    if not config.fallback_to_vfs:
        return SandboxReadinessCheck(
            name='no_unverified_fallback',
            status=ReadinessStatus.READY,
            summary='SANDBOX_FALLBACK_TO_VFS=false: деградация без изоляции отключена.',
        )
    return SandboxReadinessCheck(
        name='no_unverified_fallback',
        status=ReadinessStatus.FAILED,
        blocker_code='fallback_to_vfs_enabled',
        summary='Для production требуется SANDBOX_FALLBACK_TO_VFS=false (запрет тихой деградации).',
    )


def _check_image_digest(config: SandboxConfig) -> SandboxReadinessCheck:
    """Проверить фиксацию sandbox-образа по immutable `@sha256:...` digest."""
    if config.provider != SandboxProviderKind.DOCKER:
        return SandboxReadinessCheck(
            name='image_digest_pinning',
            status=ReadinessStatus.FAILED,
            blocker_code='unverified_provider_image',
            summary='Фиксация образа по digest не применима к неподтверждённому внешнему провайдеру.',
        )
    if is_digest_pinned_image(config.image):
        return SandboxReadinessCheck(
            name='image_digest_pinning',
            status=ReadinessStatus.READY,
            summary='Образ sandbox зафиксирован по SHA-256 digest.',
        )
    return SandboxReadinessCheck(
        name='image_digest_pinning',
        status=ReadinessStatus.FAILED,
        blocker_code='mutable_image_tag',
        summary=f'Образ {config.image!r} использует изменяемый тег вместо @sha256:<64 hex>.',
    )


def _check_isolation_runtime(config: SandboxConfig) -> SandboxReadinessCheck:
    """Проверить, что указан OCI runtime с изоляцией ядра (gVisor/Kata)."""
    if config.provider != SandboxProviderKind.DOCKER:
        return SandboxReadinessCheck(
            name='isolation_runtime',
            status=ReadinessStatus.FAILED,
            blocker_code='unverified_external_runtime',
            summary='Изоляция runtime внешнего провайдера не может быть проверена локально.',
        )
    if config.docker_runtime in TRUSTED_ISOLATION_RUNTIMES:
        return SandboxReadinessCheck(
            name='isolation_runtime',
            status=ReadinessStatus.READY,
            summary=f'Задан доверенный OCI runtime с изоляцией ядра: {config.docker_runtime}.',
        )
    allowed = ', '.join(sorted(TRUSTED_ISOLATION_RUNTIMES))
    current = config.docker_runtime or 'default(runc)'
    return SandboxReadinessCheck(
        name='isolation_runtime',
        status=ReadinessStatus.FAILED,
        blocker_code='unhardened_oci_runtime',
        summary=f'OCI runtime {current!r} не изолирует ядро хоста; допустимы: {allowed}.',
    )


def _check_quotas_and_ttl(config: SandboxConfig) -> SandboxReadinessCheck:
    """Проверить строгие production-потолки для TTL, памяти, CPU, PIDs и квот."""
    mem_bytes = parse_memory_limit_bytes(config.memory_limit)
    limits: tuple[tuple[bool, str], ...] = (
        (
            config.command_timeout_sec > _PROD_MAX_COMMAND_TIMEOUT_SEC,
            f'command_timeout_sec={config.command_timeout_sec} > {_PROD_MAX_COMMAND_TIMEOUT_SEC}',
        ),
        (
            config.workspace_ttl_sec > _PROD_MAX_TTL_SEC,
            f'workspace_ttl_sec={config.workspace_ttl_sec} > {_PROD_MAX_TTL_SEC}',
        ),
        (mem_bytes > _PROD_MAX_MEMORY_BYTES, f'memory_limit={config.memory_limit} > 2g'),
        (config.cpu_limit > _PROD_MAX_CPU_LIMIT, f'cpu_limit={config.cpu_limit} > {_PROD_MAX_CPU_LIMIT}'),
        (config.pids_limit > _PROD_MAX_PIDS_LIMIT, f'pids_limit={config.pids_limit} > {_PROD_MAX_PIDS_LIMIT}'),
        (config.tmpfs_size_mb > _PROD_MAX_TMPFS_MB, f'tmpfs_size_mb={config.tmpfs_size_mb} > {_PROD_MAX_TMPFS_MB}'),
        (
            config.max_workspaces_per_user > _PROD_MAX_WORKSPACES_PER_USER,
            f'max_workspaces_per_user={config.max_workspaces_per_user} > {_PROD_MAX_WORKSPACES_PER_USER}',
        ),
        (
            config.max_total_workspaces > _PROD_MAX_TOTAL_WORKSPACES,
            f'max_total_workspaces={config.max_total_workspaces} > {_PROD_MAX_TOTAL_WORKSPACES}',
        ),
        (
            config.max_file_bytes > _PROD_MAX_FILE_BYTES,
            f'max_file_bytes={config.max_file_bytes} > {_PROD_MAX_FILE_BYTES}',
        ),
    )
    violations = tuple(msg for exceeded, msg in limits if exceeded)
    if violations:
        return SandboxReadinessCheck(
            name='resource_quotas_and_ttl',
            status=ReadinessStatus.FAILED,
            blocker_code='quotas_exceed_prod_ceiling',
            summary='Лимиты или квоты превышают допустимые потолки для production sandbox.',
            details=violations,
        )
    return SandboxReadinessCheck(
        name='resource_quotas_and_ttl',
        status=ReadinessStatus.READY,
        summary=(
            f'TTL={config.workspace_ttl_sec}s, memory={config.memory_limit}, cpu={config.cpu_limit}, '
            f'pids={config.pids_limit}, quotas={config.max_workspaces_per_user}/{config.max_total_workspaces}.'
        ),
    )


def _probe_daemon_info(cli: DockerCli) -> tuple[dict[str, Any] | None, SandboxReadinessCheck | None]:
    """Прочитать и распарсить JSON `docker info`, либо вернуть проваленную проверку."""
    try:
        info_res = cli.run(('info', '--format', '{{json .}}'))
    except SandboxUnavailableError as exc:
        return None, SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.FAILED,
            blocker_code='docker_cli_unavailable',
            summary=str(exc),
        )
    if info_res.returncode != 0:
        return None, SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.FAILED,
            blocker_code='docker_daemon_unreachable',
            summary=f'Docker daemon недоступен: {_error_text(info_res, "docker info failed")}',
        )
    info_payload = _safe_json_dict(info_res.stdout)
    if info_payload is None:
        return None, SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.FAILED,
            blocker_code='invalid_docker_info',
            summary='Некорректный JSON-ответ docker info.',
        )
    return info_payload, None


def _check_daemon_and_storage(
    config: SandboxConfig,
    *,
    probe_daemon: bool,
    docker: DockerCli | None,
) -> SandboxReadinessCheck:
    """Проверить локальный Docker daemon и зафиксировать блокер квоты диска volume."""
    if config.provider != SandboxProviderKind.DOCKER:
        return SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.FAILED,
            blocker_code='external_provider_not_locally_verifiable',
            summary='Локальная проверка daemon неприменима к внешнему провайдеру.',
        )
    if not probe_daemon:
        return SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.BLOCKED,
            blocker_code='daemon_and_storage_unverified',
            summary='Живая проверка Docker daemon и storage не выполнялась (передайте --probe-daemon).',
            details=(
                'Требуется проверка rootless/userns daemon, зарегистрированного OCI runtime и non-root образа.',
                'Docker local volume driver не гарантирует переносимую per-volume квоту диска без storage-настройки.',
            ),
        )

    cli = docker or DockerCli(binary=config.docker_bin)
    info_payload, error_check = _probe_daemon_info(cli)
    if error_check is not None or info_payload is None:
        return error_check or SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.FAILED,
            blocker_code='invalid_docker_info',
            summary='Некорректный JSON-ответ docker info.',
        )
    return _evaluate_probed_daemon(cli, config, info_payload)


def _evaluate_probed_daemon(
    cli: DockerCli,
    config: SandboxConfig,
    info_payload: dict[str, Any],
) -> SandboxReadinessCheck:
    """Оценить runtime, rootless/userns, образ и volume-блокер по данным daemon."""
    failures: list[str] = []
    blockers: list[str] = []

    runtimes = info_payload.get('Runtimes')
    available_runtimes = set(runtimes) if isinstance(runtimes, dict) else set()
    if config.docker_runtime and config.docker_runtime not in available_runtimes:
        failures.append(f'OCI runtime {config.docker_runtime!r} не зарегистрирован в Docker daemon')

    security_opts = info_payload.get('SecurityOptions')
    sec_text = ' '.join(str(item).lower() for item in security_opts) if isinstance(security_opts, list) else ''
    if 'rootless' not in sec_text and 'userns' not in sec_text:
        blockers.append('Docker daemon работает без rootless/userns изоляции')

    image_res = cli.run(('image', 'inspect', '--format', '{{json .}}', config.image))
    if image_res.returncode != 0:
        failures.append(f'образ {config.image!r} не найден в локальном Docker daemon')
    else:
        image_payload = _safe_json_dict(image_res.stdout)
        image_config = image_payload.get('Config') if isinstance(image_payload, dict) else None
        image_user = str(image_config.get('User') or '').strip().lower() if isinstance(image_config, dict) else ''
        if image_user in _ROOT_USERS:
            failures.append(f'образ {config.image!r} настроен на запуск от root (Config.User={image_user!r})')

    if failures:
        return SandboxReadinessCheck(
            name='daemon_and_storage_verification',
            status=ReadinessStatus.FAILED,
            blocker_code='daemon_or_image_check_failed',
            summary='Проверка локального Docker daemon/образа выявила критические несоответствия.',
            details=tuple(failures + blockers),
        )

    blockers.append('Per-volume квота диска Docker local driver не подтверждена на уровне storage/FS')
    code = 'daemon_not_rootless_or_userns' if len(blockers) > 1 else 'volume_disk_quota_unverified'
    return SandboxReadinessCheck(
        name='daemon_and_storage_verification',
        status=ReadinessStatus.BLOCKED,
        blocker_code=code,
        summary='Docker daemon и образ проверены, но сохраняются инфраструктурные блокеры.',
        details=tuple(blockers),
    )


def _safe_json_dict(payload: bytes) -> dict[str, Any] | None:
    """Разобрать JSON-словарь без исключений для диагностической проверки."""
    try:
        parsed = json.loads(payload.decode('utf-8', errors='replace'))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
