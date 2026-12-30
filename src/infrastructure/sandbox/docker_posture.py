"""Fail-closed проверка posture изоляции, владельца и TTL Docker-контейнеров."""

from __future__ import annotations

import json
from typing import Any

from src.infrastructure.sandbox.contracts import SandboxOwnershipError, SandboxPolicyError

__all__ = [
    'CONTAINER_TMP_DIR',
    'CONTAINER_USER',
    'CONVERSATION_LABEL',
    'CREATED_AT_LABEL',
    'EXPIRES_AT_LABEL',
    'MANAGED_LABEL',
    'USER_LABEL',
    'as_dict',
    'parse_json_object',
    'parse_optional_int',
    'verify_container_posture',
]

MANAGED_LABEL = 'sisyphus.sandbox.managed'
CONVERSATION_LABEL = 'sisyphus.sandbox.conversation_hash'
USER_LABEL = 'sisyphus.sandbox.user_hash'
CREATED_AT_LABEL = 'sisyphus.sandbox.created_at'
EXPIRES_AT_LABEL = 'sisyphus.sandbox.expires_at'
CONTAINER_USER = '1000:1000'
CONTAINER_TMP_DIR = '/tmp'  # noqa: S108 - путь внутри изолированного tmpfs контейнера
_FORBIDDEN_SECURITY_TOKENS = ('unconfined', 'label=disable', 'label:disable')
_ALLOWED_NAMESPACE_MODES = frozenset({'', 'private'})


def parse_json_object(payload: bytes, source: str) -> dict[str, Any]:
    """Разобрать JSON-объект из вывода `docker inspect`; ошибка — `SandboxPolicyError`."""
    try:
        parsed = json.loads(payload.decode('utf-8', errors='replace'))
    except ValueError as exc:
        raise SandboxPolicyError(f'некорректный JSON из {source}') from exc
    if not isinstance(parsed, dict):
        raise SandboxPolicyError(f'ожидался JSON-объект из {source}')
    return parsed


def parse_optional_int(value: Any) -> int | None:
    """Безопасно разобрать положительную целую метку времени из Docker labels."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _require_positive_int(value: Any, error_message: str) -> int:
    """Проверить, что значение — целое число > 0 (и не `bool`), иначе бросить `SandboxPolicyError`."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise SandboxPolicyError(error_message)
    return value


def as_dict(value: Any) -> dict[str, Any]:
    """Безопасно вернуть словарь (или пустой словарь при другом типе)."""
    return value if isinstance(value, dict) else {}


def _assert_security_opt_isolated(security_opt: Any) -> None:
    """Проверить `no-new-privileges` и отсутствие `seccomp/apparmor=unconfined`."""
    if not isinstance(security_opt, list):
        raise SandboxPolicyError('отсутствует security-opt no-new-privileges')
    has_nnp = False
    for raw in security_opt:
        item = str(raw).strip().lower()
        if any(token in item for token in _FORBIDDEN_SECURITY_TOKENS):
            raise SandboxPolicyError(f'обнаружена ослабленная опция безопасности контейнера: {item}')
        if item in {'no-new-privileges', 'no-new-privileges:true', 'no-new-privileges=true'}:
            has_nnp = True
    if not has_nnp:
        raise SandboxPolicyError('отсутствует security-opt no-new-privileges')


def _assert_mounts_isolated(
    payload: dict[str, Any],
    *,
    expected_volume: str,
    expected_workspace_dir: str,
) -> None:
    """Проверить, что у контейнера нет bind-монтирований и подключён только ожидаемый volume."""
    mounts = payload.get('Mounts')
    if not isinstance(mounts, list):
        raise SandboxPolicyError('некорректный список Mounts в container inspect')
    volume_mounts: list[dict[str, Any]] = []
    for entry in mounts:
        if not isinstance(entry, dict):
            raise SandboxPolicyError('некорректная запись Mounts в container inspect')
        mount_type = str(entry.get('Type') or '').strip().lower()
        destination = str(entry.get('Destination') or '').strip()
        if mount_type == 'tmpfs':
            if destination != CONTAINER_TMP_DIR:
                raise SandboxPolicyError(f'недопустимый tmpfs-mount вне /tmp: {destination!r}')
            continue
        if mount_type != 'volume':
            raise SandboxPolicyError(f'запрещён не-volume mount контейнера: Type={mount_type!r}')
        volume_mounts.append(entry)

    if len(volume_mounts) != 1:
        raise SandboxPolicyError(f'ожидался ровно один volume mount, обнаружено: {len(volume_mounts)}')
    mount = volume_mounts[0]
    if expected_volume and str(mount.get('Name') or '') != expected_volume:
        raise SandboxPolicyError('к контейнеру подключён неожиданный Docker volume')
    if expected_workspace_dir and str(mount.get('Destination') or '') != expected_workspace_dir:
        raise SandboxPolicyError('Docker volume смонтирован не в workspace_dir')


def verify_container_posture(  # noqa: PLR0913 - явные ожидания политики изоляции
    payload: dict[str, Any],
    *,
    expected_user_hash: str,
    expected_runtime: str = '',
    expected_image: str = '',
    expected_volume: str = '',
    expected_workspace_dir: str = '',
    max_memory_bytes: int | None = None,
    max_nano_cpus: int | None = None,
    max_pids_limit: int | None = None,
) -> tuple[bool, int]:
    """Fail-closed проверить изоляцию, TTL и владельца существующего Docker-контейнера.

    Raises:
        SandboxOwnershipError: Владелец контейнера не совпадает с `expected_user_hash`.
        SandboxPolicyError: Контейнер ослаблен, не содержит TTL или нарушает изоляцию.
    """
    config = payload.get('Config')
    host_config = payload.get('HostConfig')
    state = payload.get('State')
    if not isinstance(config, dict) or not isinstance(host_config, dict) or not isinstance(state, dict):
        raise SandboxPolicyError('некорректный payload container inspect: отсутствуют Config/HostConfig/State')

    labels = config.get('Labels')
    if not isinstance(labels, dict) or str(labels.get(MANAGED_LABEL) or '') != 'true':
        raise SandboxPolicyError('контейнер не помечен как управляемый sandbox')

    actual_user_hash = str(labels.get(USER_LABEL) or '')
    if actual_user_hash != expected_user_hash:
        raise SandboxOwnershipError('sandbox workspace принадлежит другому владельцу')

    _assert_host_config_isolated(
        config,
        host_config,
        expected_runtime=expected_runtime,
        expected_image=expected_image,
        max_memory_bytes=max_memory_bytes,
        max_nano_cpus=max_nano_cpus,
        max_pids_limit=max_pids_limit,
    )
    _assert_mounts_isolated(
        payload,
        expected_volume=expected_volume,
        expected_workspace_dir=expected_workspace_dir,
    )
    expires_at = parse_optional_int(labels.get(EXPIRES_AT_LABEL))
    if expires_at is None:
        raise SandboxPolicyError('контейнер не содержит валидной метки TTL (expires_at)')
    return bool(state.get('Running')), expires_at


def _assert_host_config_isolated(  # noqa: C901, PLR0912 - исчерпывающий checklist изоляции
    config: dict[str, Any],
    host_config: dict[str, Any],
    *,
    expected_runtime: str,
    expected_image: str,
    max_memory_bytes: int | None,
    max_nano_cpus: int | None,
    max_pids_limit: int | None,
) -> None:
    """Проверить обязательные параметры изоляции контейнера (network-off, rootfs, caps, quotas)."""
    if expected_image and str(config.get('Image') or '') != expected_image:
        raise SandboxPolicyError('образ контейнера не соответствует настроенному sandbox image')
    if str(config.get('User') or '') != CONTAINER_USER:
        raise SandboxPolicyError('контейнер должен работать под non-root UID 1000:1000')
    if str(host_config.get('NetworkMode') or '') != 'none':
        raise SandboxPolicyError('нарушен network-off контейнера (ожидался NetworkMode=none)')
    if host_config.get('ReadonlyRootfs') is not True:
        raise SandboxPolicyError('нарушен read-only rootfs контейнера')
    if host_config.get('Privileged') is not False:
        raise SandboxPolicyError('запрещён privileged-режим контейнера')

    cap_drop = host_config.get('CapDrop')
    dropped = {str(item).upper() for item in cap_drop} if isinstance(cap_drop, list) else set()
    if 'ALL' not in dropped:
        raise SandboxPolicyError('контейнер не сбросил Linux capabilities (--cap-drop ALL)')
    if host_config.get('CapAdd'):
        raise SandboxPolicyError('запрещено добавление Linux capabilities (CapAdd)')

    _assert_security_opt_isolated(host_config.get('SecurityOpt'))

    for mode_key in ('PidMode', 'IpcMode', 'UTSMode'):
        mode_value = str(host_config.get(mode_key) or '').strip().lower()
        if mode_value not in _ALLOWED_NAMESPACE_MODES:
            raise SandboxPolicyError(f'недопустимый namespace-режим {mode_key}={mode_value!r}')
    if str(host_config.get('UsernsMode') or '').strip().lower() == 'host':
        raise SandboxPolicyError('запрещён UsernsMode=host')
    if host_config.get('Devices'):
        raise SandboxPolicyError('запрещён проброс устройств хоста (Devices)')
    if host_config.get('Binds'):
        raise SandboxPolicyError('запрещены bind-монтирования хоста (Binds)')

    memory = _require_positive_int(host_config.get('Memory'), 'отсутствует лимит памяти контейнера')
    if max_memory_bytes is not None and memory > max_memory_bytes:
        raise SandboxPolicyError('лимит памяти контейнера превышает политику конфигурации')

    memory_swap = _require_positive_int(
        host_config.get('MemorySwap'), 'нарушен запрет swap контейнера (ожидался MemorySwap <= Memory)'
    )
    if memory_swap > memory:
        raise SandboxPolicyError('нарушен запрет swap контейнера (ожидался MemorySwap <= Memory)')

    nano_cpus = _require_positive_int(host_config.get('NanoCpus'), 'отсутствует лимит CPU контейнера (NanoCpus)')
    if max_nano_cpus is not None and nano_cpus > max_nano_cpus:
        raise SandboxPolicyError('лимит CPU контейнера превышает политику конфигурации')

    pids_limit = _require_positive_int(
        host_config.get('PidsLimit'), 'отсутствует лимит процессов (pids-limit) контейнера'
    )
    if max_pids_limit is not None and pids_limit > max_pids_limit:
        raise SandboxPolicyError('лимит процессов контейнера превышает политику конфигурации')

    if expected_runtime and str(host_config.get('Runtime') or '') != expected_runtime:
        raise SandboxPolicyError(f'несоответствие OCI runtime контейнера (ожидался {expected_runtime})')
