"""Hardening sandbox: prod ban, owner A/B, posture, TTL, quotas, bounds и readiness."""

from __future__ import annotations

import copy
import json
import sys
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from pydantic import ValidationError

from src.infrastructure.config.app_config import Environment
from src.infrastructure.sandbox import (
    ReadinessStatus,
    SandboxCleanupService,
    SandboxConfig,
    SandboxOwnershipError,
    SandboxPolicyError,
    SandboxProviderKind,
    SandboxQuotaExceededError,
    SandboxUnavailableError,
    SandboxWorkspaceBackend,
    WorkspaceKey,
    build_sandbox_workspace,
    evaluate_production_readiness,
    is_digest_pinned_image,
    normalize_workspace_path,
    parse_memory_limit_bytes,
    workspace_scope,
)
from src.infrastructure.sandbox.docker import (
    DockerCli,
    DockerResult,
    DockerSandboxBackend,
    DockerWorkspaceProvider,
    _run_bounded_subprocess,
    verify_container_posture,
)
from src.infrastructure.sandbox.docker_cli import is_not_found
from src.infrastructure.sandbox.e2b import E2BWorkspaceProvider

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

_PINNED_IMAGE = 'ghcr.io/example/sisyphus-sandbox@sha256:' + ('a' * 64)


class _Clock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _normalize(args: Sequence[str]) -> tuple[str, ...]:
    call = tuple(args)
    return call[1:] if call and str(call[0]).replace('\\', '/').endswith(('docker', 'docker.exe')) else call


def _extract_labels(call: tuple[str, ...]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for idx, arg in enumerate(call):
        if arg == '--label' and idx + 1 < len(call) and '=' in call[idx + 1]:
            key, val = call[idx + 1].split('=', 1)
            labels[key] = val
    return labels


def _extract_filters(call: tuple[str, ...]) -> dict[str, str]:
    filters: dict[str, str] = {}
    for idx, arg in enumerate(call):
        if arg == '--filter' and idx + 1 < len(call) and call[idx + 1].startswith('label='):
            pair = call[idx + 1].removeprefix('label=')
            if '=' in pair:
                key, val = pair.split('=', 1)
                filters[key] = val
    return filters


def _posture_payload(  # noqa: PLR0913 - тестовая фабрика payload container inspect
    *,
    name: str = 'sisyphus-sandbox-abc',
    image: str = 'sisyphus-sandbox:local',
    volume: str = 'sisyphus-sandbox-vol-abc',
    user_hash: str = 'owner-a',
    conversation_hash: str = 'abc',
    running: bool = True,
    expires_at: int = 1_700_003_600,
    memory_bytes: int = 256 * 1024 * 1024,
    nano_cpus: int = 500_000_000,
    pids_limit: int = 64,
    runtime: str = '',
) -> dict[str, Any]:
    labels: dict[str, str] = {
        'sisyphus.sandbox.managed': 'true',
        'sisyphus.sandbox.conversation_hash': conversation_hash,
        'sisyphus.sandbox.created_at': str(expires_at - 3600),
        'sisyphus.sandbox.expires_at': str(expires_at),
    }
    if user_hash:
        labels['sisyphus.sandbox.user_hash'] = user_hash
    return {
        'Name': f'/{name}',
        'State': {'Running': running},
        'Config': {'Image': image, 'User': '1000:1000', 'Labels': labels},
        'HostConfig': {
            'NetworkMode': 'none',
            'ReadonlyRootfs': True,
            'Privileged': False,
            'CapDrop': ['ALL'],
            'CapAdd': None,
            'SecurityOpt': ['no-new-privileges:true'],
            'PidMode': '',
            'IpcMode': 'private',
            'UTSMode': '',
            'UsernsMode': '',
            'Devices': [],
            'Binds': None,
            'Memory': memory_bytes,
            'MemorySwap': memory_bytes,
            'NanoCpus': nano_cpus,
            'PidsLimit': pids_limit,
            'Runtime': runtime,
        },
        'Mounts': [{'Type': 'volume', 'Name': volume, 'Destination': '/workspace', 'RW': True}],
    }


class _StatefulDockerFake:
    """Stateful Docker CLI двойник для проверки изоляции, TTL, квот и ошибок cleanup."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.containers: dict[str, dict[str, Any]] = {}
        self.volumes: dict[str, dict[str, Any]] = {}
        self.fail_on: dict[tuple[str, ...], DockerResult] = {}
        self.exec_handler: Callable[..., DockerResult] | None = None
        self.info_payload: dict[str, Any] = {
            'Runtimes': {'runc': {}, 'runsc': {}},
            'SecurityOptions': ['name=seccomp', 'name=rootless'],
        }
        self.image_payload: dict[str, Any] = {'Config': {'User': '1000:1000'}}
        self.image_missing: bool = False

    def run(  # noqa: C901, PLR0911, PLR0912 - тестовый диспетчер CLI
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> DockerResult:
        call = _normalize(args)
        self.calls.append(call)
        for prefix, forced in self.fail_on.items():
            if call[: len(prefix)] == prefix:
                return forced
        if call[:1] == ('info',):
            return DockerResult(0, json.dumps(self.info_payload).encode('utf-8'))
        if call[:2] == ('image', 'inspect'):
            if self.image_missing:
                return DockerResult(1, b'', b'No such image')
            return DockerResult(0, json.dumps(self.image_payload).encode('utf-8'))
        if call[:2] == ('container', 'inspect'):
            payload = self.containers.get(call[-1])
            if payload is None:
                return DockerResult(1, b'', b'No such container')
            return DockerResult(0, json.dumps(payload).encode('utf-8'))
        if call[:2] == ('volume', 'inspect'):
            vol = self.volumes.get(call[-1])
            if vol is None:
                return DockerResult(1, b'', b'No such volume')
            return DockerResult(0, json.dumps(vol).encode('utf-8'))
        if call[:2] == ('volume', 'create'):
            name = call[-1]
            if name not in self.volumes:
                self.volumes[name] = {'Name': name, 'Labels': _extract_labels(call)}
            return DockerResult(0, name.encode('utf-8'))
        if call[:2] == ('volume', 'ls'):
            filters = _extract_filters(call)
            matched = [
                name
                for name, meta in self.volumes.items()
                if all(meta.get('Labels', {}).get(k) == v for k, v in filters.items())
            ]
            return DockerResult(0, ('\n'.join(matched) + ('\n' if matched else '')).encode('utf-8'))
        if call[:2] == ('ps', '-aq'):
            filters = _extract_filters(call)
            matched = [
                name
                for name, meta in self.containers.items()
                if all(meta.get('Config', {}).get('Labels', {}).get(k) == v for k, v in filters.items())
            ]
            return DockerResult(0, ('\n'.join(matched) + ('\n' if matched else '')).encode('utf-8'))
        if call[:1] == ('create',):
            name = call[call.index('--name') + 1]
            labels = _extract_labels(call)
            mount_spec = call[call.index('--mount') + 1]
            volume_name = next(part.split('=', 1)[1] for part in mount_spec.split(',') if part.startswith('source='))
            runtime = call[call.index('--runtime') + 1] if '--runtime' in call else ''
            memory_bytes = parse_memory_limit_bytes(call[call.index('--memory') + 1])
            nano_cpus = round(float(call[call.index('--cpus') + 1]) * 1_000_000_000)
            pids_limit = int(call[call.index('--pids-limit') + 1])
            image = call[-3]
            self.containers[name] = _posture_payload(
                name=name,
                image=image,
                volume=volume_name,
                user_hash=labels.get('sisyphus.sandbox.user_hash', ''),
                conversation_hash=labels.get('sisyphus.sandbox.conversation_hash', ''),
                running=False,
                expires_at=int(labels['sisyphus.sandbox.expires_at']),
                memory_bytes=memory_bytes,
                nano_cpus=nano_cpus,
                pids_limit=pids_limit,
                runtime=runtime,
            )
            return DockerResult(0, b'cid')
        if call[:1] == ('start',):
            if call[-1] in self.containers:
                self.containers[call[-1]]['State']['Running'] = True
            return DockerResult(0)
        if call[:2] == ('rm', '-f'):
            existed = self.containers.pop(call[-1], None) is not None
            return DockerResult(0) if existed else DockerResult(1, b'', b'No such container')
        if call[:2] == ('volume', 'rm'):
            existed = self.volumes.pop(call[-1], None) is not None
            return DockerResult(0) if existed else DockerResult(1, b'', b'No such volume')
        if call[:1] == ('exec',) and self.exec_handler is not None:
            return self.exec_handler(call, input_bytes=input_bytes, timeout=timeout)
        return DockerResult(0, b'ok')


def _make_provider(fake: _StatefulDockerFake, clock: _Clock, **overrides: Any) -> DockerWorkspaceProvider:
    params: dict[str, Any] = {
        'image': 'sisyphus-sandbox:local',
        'container_prefix': 'sisyphus-sandbox',
        'workspace_dir': '/workspace',
        'command_timeout_sec': 30,
        'max_output_bytes': 1024,
        'memory_limit': '256m',
        'cpu_limit': 0.5,
        'pids_limit': 64,
        'tmpfs_size_mb': 64,
        'workspace_ttl_sec': 600,
        'max_workspaces_per_user': 2,
        'max_total_workspaces': 3,
        'max_file_bytes': 1024,
        'docker': DockerCli(binary='docker', runner=fake.run),
        'clock': clock,
    }
    params.update(overrides)
    return DockerWorkspaceProvider(**params)


def test_prod_ban_is_fail_closed_in_config_and_factory() -> None:
    """В production запрет действует и в SandboxConfig, и как второй контур в factory."""
    bypassed = SandboxConfig.model_construct(enabled=True, app_env=Environment.PROD)
    with pytest.raises(SandboxPolicyError, match='production'):
        build_sandbox_workspace(bypassed)

    with pytest.raises(ValidationError):
        SandboxConfig(memory_limit='unlimited')
    with pytest.raises(ValidationError):
        SandboxConfig(docker_runtime='bad runtime!')
    with pytest.raises(ValidationError):
        SandboxConfig(max_workspaces_per_user=10, max_total_workspaces=5)
    with pytest.raises(ValidationError):
        SandboxConfig(image='bad image;rm -rf /')
    assert parse_memory_limit_bytes('512m') == 512 * 1024 * 1024
    assert is_digest_pinned_image(_PINNED_IMAGE) is True
    assert is_digest_pinned_image('sisyphus-sandbox:local') is False


def test_docker_owner_a_b_isolation_and_targeted_cleanup() -> None:
    """User B не может открыть workspace или orphan volume User A; remove_user(A) сохраняет B."""
    fake = _StatefulDockerFake()
    clock = _Clock()
    provider = _make_provider(fake, clock)

    key_a = WorkspaceKey('shared-conv', 'user-A')
    key_b_same_conv = WorkspaceKey('shared-conv', 'user-B')
    key_b_own = WorkspaceKey('conv-B', 'user-B')

    provider.ensure(key_a)
    provider.ensure(key_b_own)

    with pytest.raises(SandboxOwnershipError):
        provider.ensure(key_b_same_conv)

    # Холодный провайдер (без in-memory кэша) также блокирует User B по Docker labels.
    cold_provider = _make_provider(fake, clock)
    with pytest.raises(SandboxOwnershipError):
        cold_provider.ensure(key_b_same_conv)

    # Даже если контейнер User A удалён, оставшийся volume User A нельзя смонтировать User B.
    fake.containers.pop(f'sisyphus-sandbox-{key_a.conversation_hash}')
    with pytest.raises(SandboxOwnershipError):
        cold_provider.ensure(key_b_same_conv)
    assert f'sisyphus-sandbox-vol-{key_a.conversation_hash}' in fake.volumes

    # remove_user(A) удаляет ресурсы A и не затрагивает активный workspace B.
    removed = provider.remove_user('user-A')
    assert removed >= 1
    assert f'sisyphus-sandbox-vol-{key_a.conversation_hash}' not in fake.volumes
    assert f'sisyphus-sandbox-{key_b_own.conversation_hash}' in fake.containers
    assert f'sisyphus-sandbox-vol-{key_b_own.conversation_hash}' in fake.volumes


def test_routing_never_swallows_ownership_or_policy_errors_into_vfs() -> None:
    """Ownership/Policy ошибки не переводят разговор в VFS даже при fallback_enabled=True."""

    class _PolicyFailProvider:
        name = 'docker'

        def __init__(self, exc: Exception) -> None:
            self.exc = exc

        def probe(self) -> None:
            return None

        def ensure(self, key: WorkspaceKey) -> Any:
            del key
            raise self.exc

        def remove(self, key: WorkspaceKey) -> bool:
            del key
            return False

        def remove_user(self, user_id: str) -> int:
            del user_id
            return 0

    for error in (SandboxOwnershipError('other owner'), SandboxPolicyError('weak posture')):
        routing = SandboxWorkspaceBackend(_PolicyFailProvider(error), fallback_enabled=True)
        with workspace_scope('conv-x', 'user-x'), pytest.raises(type(error)):
            routing.execute('ls')


@pytest.mark.parametrize(
    ('mutator', 'expected_exc'),
    [
        (lambda p: p['Config']['Labels'].__setitem__('sisyphus.sandbox.user_hash', 'other'), SandboxOwnershipError),
        (lambda p: p['Config']['Labels'].pop('sisyphus.sandbox.managed'), SandboxPolicyError),
        (lambda p: p['Config']['Labels'].pop('sisyphus.sandbox.expires_at'), SandboxPolicyError),
        (lambda p: p['Config'].__setitem__('User', '0:0'), SandboxPolicyError),
        (lambda p: p['Config'].__setitem__('Image', 'evil:latest'), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('NetworkMode', 'bridge'), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('ReadonlyRootfs', False), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('Privileged', True), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('CapDrop', []), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('CapAdd', ['SYS_ADMIN']), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('SecurityOpt', []), SandboxPolicyError),
        (
            lambda p: p['HostConfig'].__setitem__('SecurityOpt', ['no-new-privileges:true', 'seccomp=unconfined']),
            SandboxPolicyError,
        ),
        (lambda p: p['HostConfig'].__setitem__('PidMode', 'host'), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('IpcMode', 'host'), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('UTSMode', 'host'), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('UsernsMode', 'host'), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('Devices', [{'PathOnHost': '/dev/kvm'}]), SandboxPolicyError),
        (
            lambda p: p['HostConfig'].__setitem__('Binds', ['/var/run/docker.sock:/var/run/docker.sock']),
            SandboxPolicyError,
        ),
        (lambda p: p['HostConfig'].__setitem__('Memory', 0), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('Memory', 512 * 1024 * 1024), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('MemorySwap', -1), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('MemorySwap', 512 * 1024 * 1024), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('NanoCpus', 0), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('NanoCpus', 2_000_000_000), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('PidsLimit', 0), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('PidsLimit', 512), SandboxPolicyError),
        (lambda p: p['HostConfig'].__setitem__('Runtime', 'runc'), SandboxPolicyError),
        (
            lambda p: p['Mounts'].append(
                {'Type': 'bind', 'Source': '/var/run/docker.sock', 'Destination': '/var/run/docker.sock'}
            ),
            SandboxPolicyError,
        ),
        (lambda p: p['Mounts'][0].__setitem__('Name', 'wrong-vol'), SandboxPolicyError),
        (lambda p: p['Mounts'][0].__setitem__('Destination', '/etc'), SandboxPolicyError),
    ],
)
def test_verify_container_posture_rejects_every_weakened_setting(mutator: Any, expected_exc: type[Exception]) -> None:
    """Любое ослабление изоляции контейнера fail-closed отклоняется."""
    payload = copy.deepcopy(_posture_payload(runtime='runsc'))
    mutator(payload)
    with pytest.raises(expected_exc):
        verify_container_posture(
            payload,
            expected_user_hash='owner-a',
            expected_runtime='runsc',
            expected_image='sisyphus-sandbox:local',
            expected_volume='sisyphus-sandbox-vol-abc',
            expected_workspace_dir='/workspace',
            max_memory_bytes=256 * 1024 * 1024,
            max_nano_cpus=500_000_000,
            max_pids_limit=64,
        )


def test_docker_create_hardening_flags_and_expired_volume_recycling() -> None:
    """Создание передаёт --network none/--ipc private/--memory-swap/--runtime и чистит просроченный volume."""
    fake = _StatefulDockerFake()
    clock = _Clock(1_700_000_000.0)
    provider = _make_provider(fake, clock, docker_runtime='runsc')
    key = WorkspaceKey('conv-rec', 'user-1')
    vol_name = f'sisyphus-sandbox-vol-{key.conversation_hash}'
    # Оставляем просроченный volume того же владельца без контейнера.
    fake.volumes[vol_name] = {
        'Name': vol_name,
        'Labels': {
            'sisyphus.sandbox.managed': 'true',
            'sisyphus.sandbox.user_hash': key.user_hash,
            'sisyphus.sandbox.expires_at': str(int(clock.now) - 10),
        },
    }

    provider.ensure(key)

    assert ('volume', 'rm', vol_name) in fake.calls
    create = next(call for call in fake.calls if call[:1] == ('create',))
    joined = ' '.join(create)
    assert '--network none' in joined
    assert '--read-only' in joined
    assert '--tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m' in joined
    assert '--ipc private' in joined
    assert '--memory 256m --memory-swap 256m' in joined
    assert '--runtime runsc' in joined
    assert int(fake.volumes[vol_name]['Labels']['sisyphus.sandbox.expires_at']) == int(clock.now) + 600


def test_path_confinement_deepagents_tmp_and_memory_bounds() -> None:
    """Пути удерживаются в /workspace, /tmp/.deepagents_edit_* разрешён только на upload, вывод ограничен в памяти."""
    assert normalize_workspace_path('/workspace/dir/a.txt', '/workspace') == '/workspace/dir/a.txt'
    assert normalize_workspace_path('/etc/passwd', '/workspace') is None
    assert normalize_workspace_path('/workspace/../etc/passwd', '/workspace') is None
    assert normalize_workspace_path('/workspace', '/workspace') is None
    assert normalize_workspace_path('relative.txt', '/workspace') is None
    assert normalize_workspace_path('/workspace/a\x00b', '/workspace') is None
    tmp_prefix = '/tmp'  # noqa: S108 - путь внутри tmpfs контейнера
    assert normalize_workspace_path(f'{tmp_prefix}/other.txt', '/workspace', allow_deepagents_tmp=True) is None
    assert (
        normalize_workspace_path(
            f'{tmp_prefix}/.deepagents_edit_1/../etc/passwd', '/workspace', allow_deepagents_tmp=True
        )
        is None
    )
    edit_tmp = f'{tmp_prefix}/.deepagents_edit_abc-123'
    assert normalize_workspace_path(edit_tmp, '/workspace', allow_deepagents_tmp=True) == edit_tmp

    fake = _StatefulDockerFake()
    captured_calls: list[tuple[str, ...]] = []
    captured_timeouts: list[float | None] = []

    def exec_handler(call: tuple[str, ...], *, input_bytes: bytes | None, timeout: float | None) -> DockerResult:
        del input_bytes
        captured_calls.append(call)
        captured_timeouts.append(timeout)
        if 'head -c' in ' '.join(call):
            return DockerResult(0, b'x' * 20)
        return DockerResult(0, b'ok')

    fake.exec_handler = exec_handler
    backend = DockerSandboxBackend(
        docker=DockerCli(binary='docker', runner=fake.run),
        container_name='c1',
        command_timeout_sec=10,
        max_output_bytes=64,
        workspace_dir='/workspace',
        max_file_bytes=16,
    )

    # /tmp/.deepagents_edit_* проходит upload, но запрещён на download; > max_file_bytes режется.
    run_tmp = f'{tmp_prefix}/.deepagents_edit_run1'
    up = backend.upload_files(
        [
            (run_tmp, b'patch'),
            (f'{tmp_prefix}/evil', b'no'),
            ('/workspace/big.bin', b'x' * 17),
        ]
    )
    assert up[0].error is None
    assert up[1].error == 'invalid_path'
    assert up[2].error == 'file_too_large'

    down = backend.download_files([run_tmp, '/workspace/huge.bin'])
    assert down[0].error == 'invalid_path'
    assert down[1].error == 'file_too_large'
    assert any('head -c' in ' '.join(call) and '17' in call for call in captured_calls)

    # Таймаут команды ограничивается сверху настроенным порогом.
    backend.execute('echo 1', timeout=999)
    assert captured_timeouts[-1] == 10

    # Проверка жёсткого потолка памяти хоста в _run_bounded_subprocess.
    bounded = _run_bounded_subprocess(
        [sys.executable, '-c', 'print("A" * 50000)'],
        input_bytes=None,
        timeout=10.0,
        max_capture_bytes=128,
    )
    assert bounded.returncode == 0
    assert len(bounded.stdout) == 128


async def test_ttl_expiration_reap_quotas_and_cleanup_errors() -> None:
    """TTL-очистка удаляет просроченные и legacy-без-TTL ресурсы, квоты срабатывают, ошибки cleanup не глотаются."""
    fake = _StatefulDockerFake()
    clock = _Clock(1_700_000_000.0)
    provider = _make_provider(fake, clock, workspace_ttl_sec=100, max_workspaces_per_user=1, max_total_workspaces=2)

    b1 = provider.ensure(WorkspaceKey('c1', 'u1'))
    with pytest.raises(SandboxQuotaExceededError, match='пользователя'):
        provider.ensure(WorkspaceKey('c2', 'u1'))

    provider.ensure(WorkspaceKey('c3', 'u2'))
    with pytest.raises(SandboxQuotaExceededError, match='глобальная'):
        provider.ensure(WorkspaceKey('c4', 'u3'))

    # Добавляем legacy-контейнер без expires_at — он считается просроченным.
    fake.containers['legacy-no-ttl'] = {
        'Name': '/legacy-no-ttl',
        'State': {'Running': True},
        'Config': {
            'Image': 'sisyphus-sandbox:local',
            'User': '1000:1000',
            'Labels': {'sisyphus.sandbox.managed': 'true', 'sisyphus.sandbox.conversation_hash': 'legacy1'},
        },
        'HostConfig': {},
    }

    clock.advance(101.0)
    assert b1.is_expired is True
    assert b1.execute('pwd').exit_code == 1
    assert b1.upload_files([('/workspace/a.txt', b'1')])[0].error == 'workspace_expired'

    cleanup = SandboxCleanupService(provider)
    report = await cleanup.reap_expired_workspaces()
    assert report.removed_containers == 3
    assert report.active_remaining == 0
    assert report.errors == ()

    # После очистки квота свободна.
    provider.ensure(WorkspaceKey('c-new', 'u1'))

    # Ошибки remove_user и reap_expired не глотаются.
    fake.fail_on[('rm', '-f')] = DockerResult(1, b'', b'daemon permission denied')
    with pytest.raises(SandboxUnavailableError, match='неполная очистка'):
        provider.remove_user('u1')

    clock.advance(101.0)
    bad_report = provider.reap_expired()
    assert bad_report.errors


def test_e2b_fail_closed_network_off_ownership_and_kill_failure(tmp_path: Path) -> None:
    """E2B требует allow_internet_access=False, проверяет владельца/TTL и не теряет state при ошибке kill."""

    class _NoNetOffSdk:
        @classmethod
        def create(cls, *, timeout: int) -> Any:
            del timeout
            raise AssertionError('не должно вызываться без allow_internet_access')

    state = tmp_path / 'e2b.json'
    clock = _Clock(1_700_000_000.0)
    blocked = E2BWorkspaceProvider(
        api_key='k',
        template='',
        timeout_sec=60,
        workspace_dir='/workspace',
        command_timeout_sec=10,
        max_output_bytes=100,
        state_file=state,
        sdk_factory=lambda: _NoNetOffSdk,
        clock=clock,
    )
    with pytest.raises(SandboxPolicyError, match='allow_internet_access'):
        blocked.ensure(WorkspaceKey('c1', 'u1'))

    class _FakeSbx:
        def __init__(self, sid: str, *, allow_internet_access: bool = False) -> None:
            self.sandbox_id = sid
            self.allow_internet_access = allow_internet_access
            self.commands = type(
                '_Cmd',
                (),
                {'run': lambda _s, _c, timeout=None: type('_R', (), {'stdout': '', 'stderr': '', 'exit_code': 0})()},
            )()
            self.files = type('_Files', (), {'write': lambda _s, _p, _d: None, 'read': lambda _s, _p: b''})()

    class _KillFailSdk:
        fail_kill: ClassVar[bool] = False
        created: ClassVar[list[_FakeSbx]] = []

        @classmethod
        def create(cls, *, timeout: int, allow_internet_access: bool = False) -> _FakeSbx:
            del timeout
            sbx = _FakeSbx(f'sbx-{len(cls.created) + 1}', allow_internet_access=allow_internet_access)
            cls.created.append(sbx)
            return sbx

        @classmethod
        def connect(cls, sandbox_id: str, *, timeout: int | None = None) -> _FakeSbx:
            del timeout
            return next(item for item in cls.created if item.sandbox_id == sandbox_id)

        @classmethod
        def kill(cls, sandbox_id: str) -> bool:
            del sandbox_id
            if cls.fail_kill:
                raise RuntimeError('e2b api 500')
            return True

    _KillFailSdk.created = []
    _KillFailSdk.fail_kill = False
    provider = E2BWorkspaceProvider(
        api_key='k',
        template='',
        timeout_sec=60,
        workspace_dir='/workspace',
        command_timeout_sec=10,
        max_output_bytes=100,
        workspace_ttl_sec=60,
        state_file=state,
        sdk_factory=lambda: _KillFailSdk,
        clock=clock,
    )
    key_a = WorkspaceKey('conv-1', 'user-A')
    provider.ensure(key_a)

    with pytest.raises(SandboxOwnershipError):
        provider.ensure(WorkspaceKey('conv-1', 'user-B'))

    # Ошибка kill сохраняет запись в state-файле и бросает ошибку.
    _KillFailSdk.fail_kill = True
    with pytest.raises(SandboxUnavailableError, match='E2B kill failed'):
        provider.remove(key_a)
    assert key_a.conversation_hash in json.loads(state.read_text(encoding='utf-8'))['sessions']

    clock.advance(61.0)
    reap_report = provider.reap_expired()
    assert reap_report.removed_containers == 0
    assert reap_report.errors
    assert key_a.conversation_hash in json.loads(state.read_text(encoding='utf-8'))['sessions']


def test_production_readiness_validator_and_daemon_probe() -> None:
    """Readiness-валидатор фиксирует fail-closed prod ban и различает конфиг-ошибки vs инфраструктурные блокеры."""
    # Дефолтный local-конфиг: FAILED по fallback, mutable tag и runtime.
    default_report = evaluate_production_readiness(SandboxConfig())
    assert default_report.production_allowed is False
    assert default_report.overall_status == ReadinessStatus.FAILED
    by_name = {check.name: check for check in default_report.checks}
    assert by_name['prod_policy_gate'].status == ReadinessStatus.BLOCKED
    assert by_name['no_unverified_fallback'].status == ReadinessStatus.FAILED
    assert by_name['image_digest_pinning'].status == ReadinessStatus.FAILED
    assert by_name['isolation_runtime'].status == ReadinessStatus.FAILED

    # E2B всегда FAILED для production.
    e2b_report = evaluate_production_readiness(SandboxConfig(provider=SandboxProviderKind.E2B, fallback_to_vfs=False))
    assert e2b_report.production_allowed is False
    assert e2b_report.overall_status == ReadinessStatus.FAILED

    # Идеальный кандидат-конфиг: все конфиг-проверки READY, но prod gate и daemon/storage всё ещё BLOCKED.
    hardened_cfg = SandboxConfig(
        enabled=True,
        provider=SandboxProviderKind.DOCKER,
        image=_PINNED_IMAGE,
        docker_runtime='runsc',
        fallback_to_vfs=False,
        memory_limit='1g',
        cpu_limit=1.0,
        pids_limit=128,
        tmpfs_size_mb=64,
        workspace_ttl_sec=3600,
        max_workspaces_per_user=5,
        max_total_workspaces=50,
    )
    offline = evaluate_production_readiness(hardened_cfg, probe_daemon=False)
    assert offline.production_allowed is False
    assert offline.overall_status == ReadinessStatus.BLOCKED

    # Живой probe против мокнутого rootless daemon + runsc + non-root image всё ещё BLOCKED по volume disk quota.
    fake = _StatefulDockerFake()
    probed = evaluate_production_readiness(
        hardened_cfg, probe_daemon=True, docker=DockerCli(binary='docker', runner=fake.run)
    )
    assert probed.production_allowed is False
    assert probed.overall_status == ReadinessStatus.BLOCKED
    probed_map = {check.name: check for check in probed.checks}
    assert probed_map['daemon_and_storage_verification'].blocker_code == 'volume_disk_quota_unverified'

    # Образ от root или отсутствующий runtime → FAILED.
    fake.image_payload = {'Config': {'User': '0'}}
    root_img = evaluate_production_readiness(
        hardened_cfg, probe_daemon=True, docker=DockerCli(binary='docker', runner=fake.run)
    )
    assert root_img.overall_status == ReadinessStatus.FAILED


@pytest.mark.parametrize(
    'inspect_failure',
    [
        DockerResult(None, b'', b'timeout'),
        DockerResult(1, b'', b'Cannot connect to the Docker daemon'),
        DockerResult(1, b'', b'context "sandbox" not found'),
    ],
)
def test_prepare_volume_fails_closed_on_inspect_error_without_create_mount_or_rm(
    inspect_failure: DockerResult,
) -> None:
    """Ошибка/таймаут `volume inspect` не падает в `volume create`, не монтирует и не удаляет чужой volume."""
    fake = _StatefulDockerFake()
    clock = _Clock(1000.0)
    provider = _make_provider(fake, clock=clock, workspace_ttl_sec=300)
    owner_a = WorkspaceKey('conv-vol-err', 'user-A')
    owner_b = WorkspaceKey('conv-vol-err', 'user-B')
    vol_name = f'sisyphus-sandbox-vol-{owner_a.conversation_hash}'
    fake.volumes[vol_name] = {
        'Name': vol_name,
        'Labels': {
            'sisyphus.sandbox.managed': 'true',
            'sisyphus.sandbox.conversation_hash': owner_a.conversation_hash,
            'sisyphus.sandbox.user_hash': owner_a.user_hash,
            'sisyphus.sandbox.created_at': '900',
            'sisyphus.sandbox.expires_at': '1500',
        },
    }
    fake.fail_on[('volume', 'inspect')] = inspect_failure

    with pytest.raises(SandboxUnavailableError, match='не удалось проверить volume'):
        provider.ensure(owner_b)

    assert not any(call[:2] == ('volume', 'create') for call in fake.calls)
    assert not any(call[:2] == ('volume', 'rm') for call in fake.calls)
    assert not any(call[0] == 'create' for call in fake.calls)
    assert not any(call[0] == 'start' for call in fake.calls)
    assert vol_name in fake.volumes


def test_docker_is_not_found_matches_only_container_and_volume() -> None:
    """`is_not_found` не принимает произвольный `not found` (например, ошибку Docker context)."""
    assert is_not_found(DockerResult(1, b'', b'Error response from daemon: No such container: c1')) is True
    assert is_not_found(DockerResult(1, b'', b'Error response from daemon: No such volume: v1')) is True
    assert is_not_found(DockerResult(1, b'', b'context "sandbox" not found')) is False
    assert is_not_found(DockerResult(None, b'', b'timeout')) is False


def test_e2b_transient_connect_failure_preserves_sandbox_id_without_duplicate(tmp_path: Path) -> None:
    """Сбой `_connect` на непросроченной E2B-сессии не создаёт дубликат и сохраняет id для очистки."""

    class _TransientConnectSdk:
        created_ids: ClassVar[list[str]] = []
        killed_ids: ClassVar[list[str]] = []
        fail_connect: ClassVar[bool] = False

        def __init__(self, sid: str) -> None:
            self.sandbox_id = sid
            self.allow_internet_access = False
            self.commands = type(
                '_Cmd',
                (),
                {'run': lambda _s, _c, timeout=10: type('_R', (), {'exit_code': 0, 'stdout': '', 'stderr': ''})()},
            )()

        @classmethod
        def create(cls, *, api_key: str, timeout: int, allow_internet_access: bool = True) -> _TransientConnectSdk:
            del api_key, timeout
            assert allow_internet_access is False
            sid = f'sbx-t-{len(cls.created_ids) + 1}'
            cls.created_ids.append(sid)
            return cls(sid)

        @classmethod
        def connect(cls, sandbox_id: str, *, api_key: str, timeout: int) -> _TransientConnectSdk:
            del api_key, timeout
            if cls.fail_connect:
                raise RuntimeError('transient network error')
            return cls(sandbox_id)

        @classmethod
        def kill(cls, sandbox_id: str, *, api_key: str) -> None:
            del api_key
            cls.killed_ids.append(sandbox_id)

    state = tmp_path / 'e2b.json'
    clock = _Clock(1000.0)
    key = WorkspaceKey('conv-t', 'user-A')

    def build_provider() -> E2BWorkspaceProvider:
        return E2BWorkspaceProvider(
            api_key='secret',
            template='',
            timeout_sec=120,
            workspace_dir='/workspace',
            command_timeout_sec=10,
            max_output_bytes=100,
            workspace_ttl_sec=600,
            state_file=state,
            sdk_factory=lambda: _TransientConnectSdk,
            clock=clock,
        )

    first = build_provider().ensure(key)
    assert first.id == 'sbx-t-1'

    _TransientConnectSdk.fail_connect = True
    with pytest.raises(SandboxUnavailableError, match='переподключиться'):
        build_provider().ensure(key)

    # Дубликат не создан, старый sandbox_id сохранён в state и доступен для remove_user.
    assert _TransientConnectSdk.created_ids == ['sbx-t-1']
    saved = json.loads(state.read_text(encoding='utf-8'))['sessions'][key.conversation_hash]
    assert saved['sandbox_id'] == 'sbx-t-1'
    assert build_provider().remove_user('user-A') == 1
    assert _TransientConnectSdk.killed_ids == ['sbx-t-1']
