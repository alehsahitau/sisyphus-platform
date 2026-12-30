"""Sandbox-workspace: Docker/E2B провайдеры, routing и graceful degradation."""

from __future__ import annotations

import json
import os
import sys
import time
import types
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from deepagents.backends import StateBackend
from deepagents.backends.composite import CompositeBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.sandbox import BaseSandbox
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.settings import AgentCapabilities, AgentSpec, PreActionReviewerSpec
from src.agent_core.harness.profiles import build_harness_profile, set_shell_execute_allowed
from src.agent_core.skills import build_agent_backend
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.bootstrap.factories.sandbox_wiring import SANDBOX_WORKSPACE_PROMPT, with_sandbox_workspace
from src.infrastructure.sandbox import (
    SandboxConfig,
    SandboxProviderKind,
    SandboxUnavailableError,
    SandboxWorkspaceBackend,
    WorkspaceKey,
    build_sandbox_workspace,
    docker as docker_module,
    docker_cli as docker_cli_module,
    make_workspace_provider,
    task_scope,
    workspace_scope,
)
from src.infrastructure.sandbox.docker import (
    DockerCli,
    DockerResult,
    DockerSandboxBackend,
    DockerWorkspaceProvider,
    _error_text,
)
from src.infrastructure.sandbox.e2b import E2BWorkspaceProvider
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


def _normalize_docker(args: Sequence[str]) -> tuple[str, ...]:
    """Убрать путь к Docker CLI из argv для проверок в тестах."""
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


def _make_posture_payload(  # noqa: PLR0913 - тестовая фабрика payload container inspect
    *,
    name: str,
    image: str = 'sisyphus-sandbox:local',
    volume: str,
    user_hash: str,
    conversation_hash: str,
    running: bool = False,
    expires_at: int | None = None,
    memory_bytes: int = 256 * 1024 * 1024,
    nano_cpus: int = 500_000_000,
    pids_limit: int = 64,
    runtime: str = '',
) -> dict[str, Any]:
    now = int(time.time())
    labels: dict[str, str] = {
        'sisyphus.sandbox.managed': 'true',
        'sisyphus.sandbox.conversation_hash': conversation_hash,
        'sisyphus.sandbox.created_at': str(now),
        'sisyphus.sandbox.expires_at': str(expires_at if expires_at is not None else now + 3600),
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


class _FakeDocker:
    """Записывает argv Docker CLI и отвечает реалистичным JSON по сценарию."""

    def __init__(self, *, info_rc: int = 0, image_rc: int = 0, running: bool = False) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.info_rc = info_rc
        self.image_rc = image_rc
        self.running = running
        self.containers: dict[str, dict[str, Any]] = {}
        self.volumes: dict[str, dict[str, Any]] = {}

    def register_container(self, name: str, payload: dict[str, Any]) -> None:
        self.containers[name] = payload

    def run(  # noqa: C901, PLR0911, PLR0912 - тестовый сценарий-диспетчер CLI
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> DockerResult:
        del input_bytes, timeout
        call = _normalize_docker(args)
        self.calls.append(call)
        if call[:1] == ('info',):
            return DockerResult(self.info_rc, b'29.0' if self.info_rc == 0 else b'')
        if call[:2] == ('image', 'inspect'):
            return DockerResult(self.image_rc)
        if call[:2] == ('container', 'inspect'):
            name = call[-1]
            payload = self.containers.get(name)
            if payload is not None:
                return DockerResult(0, json.dumps(payload).encode('utf-8'))
            return DockerResult(1, b'', b'No such container')
        if call[:2] == ('volume', 'inspect'):
            name = call[-1]
            vol = self.volumes.get(name)
            if vol is not None:
                return DockerResult(0, json.dumps(vol).encode('utf-8'))
            return DockerResult(1, b'', b'No such volume')
        if call[:2] == ('volume', 'create'):
            name = call[-1]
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
            image = call[-3]
            self.containers[name] = _make_posture_payload(
                name=name,
                image=image,
                volume=volume_name,
                user_hash=labels.get('sisyphus.sandbox.user_hash', ''),
                conversation_hash=labels.get('sisyphus.sandbox.conversation_hash', ''),
                running=False,
                expires_at=int(labels['sisyphus.sandbox.expires_at']),
            )
            return DockerResult(0, b'id')
        if call[:1] == ('start',):
            name = call[-1]
            if name in self.containers:
                self.containers[name]['State']['Running'] = True
            self.running = True
            return DockerResult(0)
        if call[:1] == ('run',):
            self.running = True
            return DockerResult(0)
        if call[:2] == ('rm', '-f'):
            existed = self.containers.pop(call[-1], None) is not None
            return DockerResult(0) if existed else DockerResult(1, b'', b'No such container')
        if call[:2] == ('volume', 'rm'):
            existed = self.volumes.pop(call[-1], None) is not None
            return DockerResult(0) if existed else DockerResult(1, b'', b'No such volume')
        if call[:1] == ('exec',):
            return DockerResult(0, b'ok')
        return DockerResult(0)


def _docker_provider(fake: _FakeDocker, **overrides: Any) -> DockerWorkspaceProvider:
    defaults: dict[str, Any] = {
        'image': 'sisyphus-sandbox:local',
        'container_prefix': 'sisyphus-sandbox',
        'workspace_dir': '/workspace',
        'command_timeout_sec': 30,
        'max_output_bytes': 10_000,
        'memory_limit': '256m',
        'cpu_limit': 0.5,
        'pids_limit': 64,
        'docker': DockerCli(binary='docker', runner=fake.run),
    }
    defaults.update(overrides)
    return DockerWorkspaceProvider(**defaults)


def test_docker_workspace_creates_isolated_persistent_container() -> None:
    """Контейнер создаётся с volume, без сети/root-capabilities и без сырого id."""
    fake = _FakeDocker()
    provider = _docker_provider(fake)
    key = WorkspaceKey('conversation-secret-1', 'user-secret-1')

    first = provider.ensure(key)
    second = provider.ensure(key)

    assert first is second
    assert first.id == f'sisyphus-sandbox-{key.conversation_hash}'
    create = next(call for call in fake.calls if call[:1] == ('create',))
    joined = ' '.join(create)
    assert '--network none' in joined
    assert '--read-only' in joined
    assert '--cap-drop ALL' in joined
    assert '--user 1000:1000' in joined
    assert f'source=sisyphus-sandbox-vol-{key.conversation_hash}' in joined
    assert key.user_hash in joined
    assert 'conversation-secret-1' not in joined
    assert 'user-secret-1' not in joined
    assert sum(call[:1] == ('create',) for call in fake.calls) == 1


def test_docker_workspace_restarts_stopped_container_and_reuses_volume() -> None:
    """Остановленный контейнер перезапускается без пересоздания volume."""
    fake = _FakeDocker(running=False)
    key = WorkspaceKey('conv-1', 'user-1')
    cname = f'sisyphus-sandbox-{key.conversation_hash}'
    vname = f'sisyphus-sandbox-vol-{key.conversation_hash}'
    fake.register_container(
        cname,
        _make_posture_payload(
            name=cname,
            volume=vname,
            user_hash=key.user_hash,
            conversation_hash=key.conversation_hash,
            running=False,
        ),
    )
    provider = _docker_provider(fake)

    backend = provider.ensure(key)

    assert backend.id.endswith(key.conversation_hash)
    assert not any(call[:1] == ('create',) for call in fake.calls)
    assert ('start', cname) in fake.calls


def test_docker_probe_degrades_when_daemon_or_image_missing() -> None:
    """Probe различает недоступный daemon и отсутствующий образ."""
    with pytest.raises(SandboxUnavailableError, match='daemon'):
        _docker_provider(_FakeDocker(info_rc=1)).probe()
    with pytest.raises(SandboxUnavailableError, match='образ'):
        _docker_provider(_FakeDocker(image_rc=1)).probe()
    _docker_provider(_FakeDocker()).probe()


def test_docker_backend_execute_upload_download() -> None:
    """Backend исполняет команды и передаёт файлы через docker exec stdin/stdout."""

    class _ExecFake(_FakeDocker):
        def run(
            self, args: Sequence[str], *, input_bytes: bytes | None = None, timeout: float | None = None
        ) -> DockerResult:
            args = _normalize_docker(args)
            self.calls.append(args)
            if args[:2] == ('exec', '-i') and args[-2:] == ('sh', '/workspace/a.txt'):
                return DockerResult(0) if input_bytes is not None else DockerResult(1, b'', b'No such file')
            if args[:1] == ('exec',) and args[-1] == '/workspace/a.txt':
                return DockerResult(0, b'content')
            if args[:1] == ('exec',) and args[-1] == '/workspace/missing.txt':
                return DockerResult(1, b'', b'cat: No such file')
            return DockerResult(0, b'exec-ok\n')

    fake = _ExecFake()
    backend = DockerSandboxBackend(
        docker=DockerCli(binary='docker', runner=fake.run),
        container_name='c1',
        command_timeout_sec=5,
        max_output_bytes=100,
    )

    executed = backend.execute('echo hi')
    uploaded = backend.upload_files([('/workspace/a.txt', b'hello')])
    downloaded = backend.download_files(['/workspace/a.txt'])
    bad = backend.download_files(['/workspace/missing.txt'])

    assert executed.exit_code == 0
    assert executed.output == 'exec-ok\n'
    assert uploaded[0].error is None
    assert downloaded[0].content == b'content'
    assert downloaded[0].error is None
    assert bad[0].error == 'file_not_found'


def test_docker_error_text_masks_secret_pii_and_limits_length() -> None:
    """Docker-ошибка маскирует DSN/email/ключ общим helper'ом и остаётся короткой."""
    result = DockerResult(
        1,
        b'',
        b'failed: ivan@example.com postgresql://u:topsecret@db/app sk-1234567890abcdef1234567890abcdef ' + b'x' * 500,
    )

    text = _error_text(result, 'fallback')

    assert len(text) <= 300
    assert 'ivan@example.com' not in text
    assert 'topsecret' not in text
    assert 'sk-1234567890abcdef' not in text
    assert '<EMAIL>' in text
    assert '<API_KEY>' in text
    assert _error_text(DockerResult(1), 'fallback') == 'fallback'


def test_docker_remove_user_uses_hashed_label() -> None:
    """Очистка по пользователю ищет контейнеры/volume по хешу, не по сырому id."""
    calls: list[tuple[str, ...]] = []

    def runner(args: Sequence[str], *, input_bytes: bytes | None = None, timeout: float | None = None) -> DockerResult:
        normalized = _normalize_docker(args)
        calls.append(normalized)
        if normalized[:2] == ('ps', '-aq'):
            return DockerResult(0, b'c1\n')
        if normalized[:3] == ('volume', 'ls', '-q'):
            return DockerResult(0, b'v1\n')
        return DockerResult(0)

    provider = DockerWorkspaceProvider(
        image='img',
        container_prefix='sisyphus-sandbox',
        workspace_dir='/workspace',
        command_timeout_sec=30,
        max_output_bytes=1000,
        memory_limit='256m',
        cpu_limit=0.5,
        pids_limit=64,
        docker=DockerCli(binary='docker', runner=runner),
    )
    user_hash = WorkspaceKey('', 'user-42').user_hash

    removed = provider.remove_user('user-42')

    assert removed == 2
    joined = '\n'.join(' '.join(call) for call in calls)
    assert f'label=sisyphus.sandbox.user_hash={user_hash}' in joined
    assert 'user-42' not in joined


def test_build_sandbox_runtime_degrades_to_vfs_with_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступный провайдер не валит сборку: backend None, скиллы живы."""

    class _BrokenProvider:
        name = 'docker'

        def probe(self) -> None:
            raise SandboxUnavailableError('docker daemon недоступен')

        def ensure(self, key: WorkspaceKey) -> Any:
            raise AssertionError('probe должен упасть раньше ensure')

        def remove(self, key: WorkspaceKey) -> bool:
            return False

        def remove_user(self, user_id: str) -> int:
            return 0

    config = SandboxConfig(enabled=True, provider=SandboxProviderKind.DOCKER)
    runtime = build_sandbox_workspace(config, provider=_BrokenProvider())

    assert runtime.backend is None
    assert runtime.degraded is True
    assert 'SandboxUnavailableError' in runtime.reason
    backend = build_agent_backend(workspace_backend=runtime.backend)
    assert isinstance(backend, CompositeBackend)
    assert isinstance(backend.default, StateBackend)
    entries = backend.ls('/skills/').entries or []
    assert {entry['path'] for entry in entries} >= {'/skills/assistant/'}


class _MemorySandbox(BaseSandbox):
    """Мини-песочница в памяти для проверки routing-контракта."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []

    @property
    def id(self) -> str:
        return 'mem-sandbox'

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        self.commands.append(command)
        return ExecuteResponse(output=f'ran:{command}', exit_code=0)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        for path, content in files:
            self.files[path] = content
        return [FileUploadResponse(path=path) for path, _ in files]

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return [FileDownloadResponse(path=path, content=self.files.get(path)) for path in paths]

    def ls(self, path: str) -> LsResult:
        return LsResult(entries=[{'path': '/workspace/note.txt', 'is_dir': False}])

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return ReadResult(error=None)

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return GrepResult(matches=[])

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        return GlobResult(matches=[])

    def write(self, file_path: str, content: str) -> WriteResult:
        self.files[file_path] = content.encode('utf-8')
        return WriteResult(path=file_path)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        return EditResult(path=file_path, occurrences=1)

    def delete(self, file_path: str) -> DeleteResult:
        self.files.pop(file_path, None)
        return DeleteResult(path=file_path)


class _ProviderStub:
    name = 'stub'

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.backend = _MemorySandbox()
        self.keys: list[WorkspaceKey] = []

    def probe(self) -> None:
        if self.fail:
            raise SandboxUnavailableError('down')

    def ensure(self, key: WorkspaceKey) -> _MemorySandbox:
        self.keys.append(key)
        if self.fail:
            raise SandboxUnavailableError('down')
        return self.backend

    def remove(self, key: WorkspaceKey) -> bool:
        return True

    def remove_user(self, user_id: str) -> int:
        return 0


def test_routing_backend_isolates_conversations_and_keeps_skills_route() -> None:
    """Один экземпляр routing-backend выбирает workspace по conversation_id."""
    provider = _ProviderStub()
    routing = SandboxWorkspaceBackend(provider)
    backend = build_agent_backend(workspace_backend=routing, artifacts_root='/workspace/.sisyphus')
    assert isinstance(backend.default, SandboxWorkspaceBackend)
    assert backend.artifacts_root == '/workspace/.sisyphus'

    with workspace_scope('conv-A', 'user-1'):
        write = backend.write('/workspace/note.txt', 'A')
        assert write.error is None
        assert backend.execute('pwd').output == 'ran:pwd'
    with workspace_scope('conv-B', 'user-2'):
        backend.write('/workspace/note.txt', 'B')
        backend.execute('ls')

    assert [key.conversation_id for key in provider.keys] == ['conv-A', 'conv-B']
    # /skills/ идёт в упакованный backend независимо от активной песочницы.
    assert backend.write('/skills/hack.md', 'x').error
    assert provider.backend.commands == ['pwd', 'ls']


def test_routing_backend_degrades_to_vfs_and_disables_execute() -> None:
    """Сбой ensure переводит разговор в VFS; execute возвращает честную ошибку."""
    provider = _ProviderStub(fail=True)
    routing = SandboxWorkspaceBackend(provider)
    with workspace_scope('conv-degraded', 'user-1'):
        target, is_sandbox = routing._resolve()
        response = routing.execute('whoami')

    assert isinstance(target, StateBackend)
    assert is_sandbox is False
    assert response.exit_code == 1
    assert 'VFS' in response.output
    # Повторный вызов не долбит провайдер: разговор уже помечен degraded.
    with workspace_scope('conv-degraded', 'user-1'):
        routing._resolve()
    assert len(provider.keys) == 1


def test_sandbox_workspace_backend_prompt_and_capabilities() -> None:
    """Sandbox включает root write/shell, но сохраняет ограничения ревьюера."""
    child = PreActionReviewerSpec(
        name='reviewer',
        description='review',
        system_prompt='reviewer prompt',
        capabilities=AgentCapabilities(filesystem_mode='read_only', allow_shell_execute=False),
    )
    spec = AgentSpec(
        name='assistant',
        system_prompt='root prompt',
        capabilities=AgentCapabilities(
            filesystem_mode='read_only',
            allow_shell_execute=False,
            pre_action_reviewers=(child,),
            skills=('/skills/shared/',),
        ),
    )
    backend = _MemorySandbox()

    updated = with_sandbox_workspace(spec, backend)

    assert updated.capabilities.filesystem_mode == 'all'
    assert updated.capabilities.allow_shell_execute is True
    assert updated.backend is backend
    assert updated.system_prompt.endswith(SANDBOX_WORKSPACE_PROMPT)
    assert updated.capabilities.pre_action_reviewers[0].backend is backend
    assert updated.capabilities.pre_action_reviewers[0].capabilities.filesystem_mode == 'read_only'
    assert updated.capabilities.pre_action_reviewers[0].capabilities.allow_shell_execute is False
    assert updated.capabilities.skills == ('/skills/shared/',)


def test_sandbox_config_rejects_production_enable(monkeypatch: pytest.MonkeyPatch) -> None:
    """В production sandbox запрещён, пока нет отдельного решения по изоляции."""
    monkeypatch.setenv('APP_ENV', 'prod')
    monkeypatch.setenv('SANDBOX_ENABLED', 'true')
    with pytest.raises((ValidationError, ValueError)):
        SandboxConfig.load()


@dataclass
class _FakeExecResult:
    stdout: str = 'ok'
    stderr: str = ''
    exit_code: int = 0


class _FakeCommands:
    def __init__(self, sandbox: _FakeSandbox) -> None:
        self._sandbox = sandbox

    def run(self, command: str, timeout: int | None = None) -> _FakeExecResult:
        self._sandbox.command_log.append(command)
        return _FakeExecResult()


class _FakeFiles:
    def __init__(self, sandbox: _FakeSandbox) -> None:
        self._sandbox = sandbox

    def write(self, path: str, content: bytes | str) -> None:
        self._sandbox._file_map[path] = content if isinstance(content, bytes) else content.encode('utf-8')

    def read(self, path: str) -> bytes:
        return self._sandbox._file_map[path]


class _FakeSandbox:
    next_id = 0

    def __init__(self) -> None:
        type(self).next_id += 1
        self.sandbox_id = f'sbx-{type(self).next_id}'
        self.command_log: list[str] = []
        self._file_map: dict[str, bytes] = {}
        self.commands = _FakeCommands(self)
        self.files = _FakeFiles(self)


class _FakeE2BSdk:
    created: ClassVar[list[_FakeSandbox]] = []
    connected: ClassVar[list[str]] = []
    killed: ClassVar[list[str]] = []
    connect_fails: ClassVar[bool] = False

    @classmethod
    def create(cls, **kwargs: Any) -> _FakeSandbox:
        sandbox = _FakeSandbox()
        cls.created.append(sandbox)
        return sandbox

    @classmethod
    def connect(cls, sandbox_id: str, timeout: int | None = None) -> _FakeSandbox:
        cls.connected.append(sandbox_id)
        if cls.connect_fails:
            raise RuntimeError('gone')
        for sandbox in cls.created:
            if sandbox.sandbox_id == sandbox_id:
                return sandbox
        raise RuntimeError('gone')

    @classmethod
    def kill(cls, sandbox_id: str) -> bool:
        cls.killed.append(sandbox_id)
        return True


def test_e2b_provider_persists_session_mapping_and_reconnects(tmp_path: Path) -> None:
    """E2B-провайдер хранит только хеши и переподключается по сохранённому id."""
    _FakeE2BSdk.created = []
    _FakeE2BSdk.connected = []
    _FakeE2BSdk.killed = []
    _FakeE2BSdk.connect_fails = False
    state = tmp_path / 'e2b.json'

    def make_provider() -> E2BWorkspaceProvider:
        return E2BWorkspaceProvider(
            api_key='secret-key',
            template='',
            timeout_sec=300,
            workspace_dir='/workspace',
            command_timeout_sec=10,
            max_output_bytes=1000,
            state_file=state,
            sdk_factory=lambda: _FakeE2BSdk,
        )

    provider = make_provider()
    key = WorkspaceKey('conv-1', 'user-1')
    first = provider.ensure(key)
    second = make_provider().ensure(key)

    assert first.id == second.id
    assert _FakeE2BSdk.connected == [first.id]
    raw_state = state.read_text(encoding='utf-8')
    assert 'conv-1' not in raw_state
    assert 'user-1' not in raw_state
    assert key.user_hash in raw_state
    assert first.execute('echo hi').exit_code == 0
    assert first.upload_files([('/workspace/f.txt', b'x')])[0].error is None
    assert first.download_files(['/workspace/f.txt'])[0].content == b'x'
    assert provider.remove_user('user-1') == 1
    assert _FakeE2BSdk.killed == [first.id]


def test_e2b_provider_recreates_expired_sandbox(tmp_path: Path) -> None:
    """Истёкшая E2B-песочница пересоздаётся, state обновляется."""
    _FakeE2BSdk.created = []
    _FakeE2BSdk.connected = []
    _FakeE2BSdk.killed = []
    _FakeE2BSdk.connect_fails = False
    state = tmp_path / 'e2b.json'
    provider = E2BWorkspaceProvider(
        api_key='secret-key',
        template='',
        timeout_sec=300,
        workspace_dir='/workspace',
        command_timeout_sec=10,
        max_output_bytes=1000,
        state_file=state,
        sdk_factory=lambda: _FakeE2BSdk,
    )
    key = WorkspaceKey('conv-expired', 'user-1')
    old_id = provider.ensure(key).id
    provider.remove(key)
    _FakeE2BSdk.connect_fails = True
    new_backend = provider.ensure(key)

    assert new_backend.id != old_id
    assert len(_FakeE2BSdk.created) == 2


async def test_sandbox_backend_works_inside_deepagents_graph_with_skills() -> None:
    """В графе backend выбирает workspace по thread_id, а /skills/ остаётся доступен."""
    provider = _ProviderStub()
    routing = SandboxWorkspaceBackend(provider)
    backend = build_agent_backend(workspace_backend=routing)
    model = ToolSupportingFakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[
                        {
                            'name': 'write_file',
                            'args': {'file_path': '/workspace/note.txt', 'content': 'hello sandbox'},
                            'id': 'call-write',
                            'type': 'tool_call',
                        }
                    ],
                ),
                AIMessage(content='готово'),
            ]
        )
    )
    spec = AgentSpec(
        name='sandbox_probe_agent',
        system_prompt='Тестовый агент с материализованным workspace.',
        provider='ollama',
        backend=backend,
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            summarization=False,
            filesystem_mode='all',
            allow_shell_execute=True,
            skills=('/skills/shared/',),
        ),
    )

    handle = await build_agent(spec, model=model, tracing=False)
    await handle.ainvoke('запиши файл', thread_id='conv-graph-1', user_id='user-graph')

    assert [key.conversation_id for key in provider.keys] == ['conv-graph-1']
    assert provider.backend.files['/workspace/note.txt'] == b'hello sandbox'


async def test_delete_account_cleans_sandbox_workspaces_best_effort() -> None:
    """Удаление аккаунта вызывает очистку sandbox-workspace-ов после данных."""

    class _Data:
        durable = True

        def __init__(self) -> None:
            self.deleted: list[str] = []

        async def delete_user_data(self, *, user_id: str) -> None:
            self.deleted.append(user_id)

        async def is_user_deleted(self, *, user_id: str) -> bool:
            return user_id in self.deleted

    class _Ledger:
        async def append(self, *, user_id: str, deleted_at: Any) -> None:
            return None

    class _Workspaces:
        def __init__(self, *, failure: Exception | None = None) -> None:
            self.failure = failure
            self.calls: list[str] = []

        async def delete_user_workspaces(self, user_id: str) -> int:
            self.calls.append(user_id)
            if self.failure is not None:
                raise self.failure
            return 2

    data = _Data()
    workspaces = _Workspaces()
    use_case = DeleteAccountUseCase(account_data=data, ledger=_Ledger(), workspaces=workspaces)
    await use_case.execute(user_id='user-1', actor_user_id='user-1')

    assert workspaces.calls == ['user-1']
    assert data.deleted == ['user-1']

    # Сбой очистки sandbox не отменяет уже выполненное удаление аккаунта.
    data2 = _Data()
    failing = _Workspaces(failure=RuntimeError('docker down'))
    use_case2 = DeleteAccountUseCase(account_data=data2, ledger=_Ledger(), workspaces=failing)
    await use_case2.execute(user_id='user-2', actor_user_id='user-2')
    assert data2.deleted == ['user-2']


def test_sandbox_allows_execute_even_for_reasoning_harness_profile() -> None:
    """При активном sandbox профиль семейства не скрывает execute."""
    previous = set_shell_execute_allowed(False)
    try:
        without = build_harness_profile('openai_reasoning', 'o3-mini')
        assert 'execute' in without.excluded_tools
        set_shell_execute_allowed(True)
        with_sandbox = build_harness_profile('openai_reasoning', 'o3-mini')
        assert 'execute' not in with_sandbox.excluded_tools
    finally:
        set_shell_execute_allowed(previous)


def test_docker_binary_comes_from_sandbox_config_not_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SANDBOX_DOCKER_BIN` из env не читается сырым `getenv`: путь задаёт SandboxConfig."""
    monkeypatch.setenv('SANDBOX_DOCKER_BIN', '/env/ignored-docker')
    monkeypatch.setattr(docker_cli_module.shutil, 'which', lambda _name: None)

    with pytest.raises(SandboxUnavailableError):
        docker_module._resolve_docker_binary()

    provider = make_workspace_provider(
        SandboxConfig(enabled=True, provider=SandboxProviderKind.DOCKER, docker_bin='/opt/custom/docker')
    )
    assert isinstance(provider, DockerWorkspaceProvider)
    assert provider._docker.binary == '/opt/custom/docker'
    assert SandboxConfig(docker_bin='  /usr/bin/docker  ').docker_bin == '/usr/bin/docker'


class _RecordingSdk:
    """E2B SDK-двойник: принимает ключ и network-off явно и не требует env."""

    calls: ClassVar[list[tuple[str, dict[str, Any]]]] = []

    @classmethod
    def create(
        cls,
        *,
        timeout: int,
        allow_internet_access: bool = False,
        template: str | None = None,
        lifecycle: dict[str, Any] | None = None,
        api_key: str | None = None,
    ) -> _FakeSandbox:
        cls.calls.append(
            (
                'create',
                {
                    'timeout': timeout,
                    'allow_internet_access': allow_internet_access,
                    'template': template,
                    'lifecycle': lifecycle,
                    'api_key': api_key,
                },
            )
        )
        return _FakeSandbox()

    @classmethod
    def connect(cls, sandbox_id: str, *, timeout: int | None = None, api_key: str | None = None) -> _FakeSandbox:
        cls.calls.append(('connect', {'sandbox_id': sandbox_id, 'timeout': timeout, 'api_key': api_key}))
        raise RuntimeError('expired')

    @classmethod
    def kill(cls, sandbox_id: str, *, api_key: str | None = None) -> bool:
        cls.calls.append(('kill', {'sandbox_id': sandbox_id, 'api_key': api_key}))
        return True


def test_e2b_passes_api_key_explicitly_without_mutating_process_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ключ уходит в SDK явно; глобальный `E2B_API_KEY` процесса не меняется."""
    _RecordingSdk.calls = []
    monkeypatch.setenv('E2B_API_KEY', 'env-key-must-stay')
    module = types.ModuleType('e2b')
    module.Sandbox = _RecordingSdk  # ty: ignore[missing-attribute]
    monkeypatch.setitem(sys.modules, 'e2b', module)
    provider = E2BWorkspaceProvider(
        api_key='secret-key',
        template='bench',
        timeout_sec=300,
        workspace_dir='/workspace',
        command_timeout_sec=10,
        max_output_bytes=1000,
        state_file=tmp_path / 'e2b.json',
    )

    provider.probe()
    provider.ensure(WorkspaceKey('conv-key', 'user-key'))
    provider.prune()

    assert os.environ['E2B_API_KEY'] == 'env-key-must-stay'
    create_call = next(payload for name, payload in _RecordingSdk.calls if name == 'create')
    assert create_call['api_key'] == 'secret-key'
    assert create_call['allow_internet_access'] is False
    assert create_call['lifecycle'] == {'on_timeout': 'pause', 'auto_resume': True}
    assert all(
        payload.get('api_key') == 'secret-key'
        for name, payload in _RecordingSdk.calls
        if name in {'create', 'connect', 'kill'}
    )


def test_e2b_legacy_sdk_without_lifecycle_or_key_is_called_once(tmp_path: Path) -> None:
    """SDK без `lifecycle`/`api_key`, но с `allow_internet_access`, получает только поддерживаемые аргументы."""

    class _LegacySdk:
        calls: ClassVar[list[dict[str, Any]]] = []

        @classmethod
        def create(cls, *, timeout: int, allow_internet_access: bool = False) -> _FakeSandbox:
            cls.calls.append({'timeout': timeout, 'allow_internet_access': allow_internet_access})
            return _FakeSandbox()

    provider = E2BWorkspaceProvider(
        api_key='secret-key',
        template='',
        timeout_sec=300,
        workspace_dir='/workspace',
        command_timeout_sec=10,
        max_output_bytes=1000,
        state_file=tmp_path / 'e2b.json',
        sdk_factory=lambda: _LegacySdk,
    )

    backend = provider.ensure(WorkspaceKey('conv-legacy', 'user-legacy'))

    assert backend.id
    assert _LegacySdk.calls == [{'timeout': 300, 'allow_internet_access': False}]


def test_e2b_type_error_on_create_is_not_retried(tmp_path: Path) -> None:
    """Произвольный `TypeError` внутри create не вызывает второй create."""

    class _TypeErrorSdk:
        create_calls: ClassVar[int] = 0

        @classmethod
        def create(
            cls,
            *,
            timeout: int,
            allow_internet_access: bool = False,
            lifecycle: dict[str, Any] | None = None,
        ) -> _FakeSandbox:
            cls.create_calls += 1
            del timeout, allow_internet_access, lifecycle
            raise TypeError('unexpected lifecycle handling')

    provider = E2BWorkspaceProvider(
        api_key='secret-key',
        template='',
        timeout_sec=300,
        workspace_dir='/workspace',
        command_timeout_sec=10,
        max_output_bytes=1000,
        state_file=tmp_path / 'e2b.json',
        sdk_factory=lambda: _TypeErrorSdk,
    )

    with pytest.raises(SandboxUnavailableError, match='TypeError'):
        provider.ensure(WorkspaceKey('conv-type-error', 'user-type-error'))

    assert _TypeErrorSdk.create_calls == 1


def test_routing_enforces_task_scope_paths_for_artifacts() -> None:
    """Artifacts-scope ограничивает запись task root, оставляя чтение workspace."""
    provider = _ProviderStub()
    routing = SandboxWorkspaceBackend(provider)

    with (
        workspace_scope('conv-task', 'user-1'),
        task_scope('task-1', workspace_access='artifacts', workspace_dir='/workspace', conversation_id='conv-task'),
    ):
        allowed_write = routing.write('/workspace/tasks/task-1/out.txt', 'ok')
        denied_write = routing.write('/workspace/shared.txt', 'nope')
        traversal_write = routing.write('/workspace/tasks/task-1/../shared.txt', 'nope')
        allowed_read = routing.read('/workspace/shared.csv')
        denied_read = routing.read('/etc/passwd')
        denied_ls = routing.ls('/etc')
        denied_grep = routing.grep('x', '/etc')
        denied_glob = routing.glob('*', '/etc')
        uploads = routing.upload_files([('/workspace/tasks/task-1/a.txt', b'a'), ('/workspace/b.txt', b'b')])
        downloads = routing.download_files(['/workspace/tasks/task-1/a.txt', '/etc/passwd'])
        denied_exec = routing.execute('pwd')
        allowed_exec = routing.execute('cd /workspace/tasks/task-1 && python3 -c print(1)')
        typed_exec = routing.execute(
            'mkdir -p /workspace/tasks/task-1 && cd /workspace/tasks/task-1 && python3 -c print(2)'
        )

    assert allowed_write.error is None
    assert denied_write.error is not None
    assert traversal_write.error is not None
    assert allowed_read.error is None
    assert denied_read.error is not None
    assert denied_ls.error is not None
    assert denied_grep.error is not None
    assert denied_glob.error is not None
    assert uploads[0].error is None
    assert uploads[1].error == 'permission_denied'
    assert set(provider.backend.files) == {'/workspace/tasks/task-1/out.txt', '/workspace/tasks/task-1/a.txt'}
    assert downloads[0].error is None
    assert downloads[1].error == 'permission_denied'
    assert denied_exec.exit_code == 1
    assert 'отклонена' in denied_exec.output
    assert allowed_exec.exit_code == 0
    assert typed_exec.exit_code == 0
    assert provider.backend.commands == [
        'cd /workspace/tasks/task-1 && python3 -c print(1)',
        'mkdir -p /workspace/tasks/task-1 && cd /workspace/tasks/task-1 && python3 -c print(2)',
    ]


def test_routing_exclusive_scope_allows_workspace_writes_and_shell() -> None:
    """Exclusive-scope пишет во весь workspace и не ограничивает shell-workdir."""
    provider = _ProviderStub()
    routing = SandboxWorkspaceBackend(provider)

    with (
        workspace_scope('conv-exclusive', 'user-1'),
        task_scope(
            'task-ex', workspace_access='exclusive', workspace_dir='/workspace', conversation_id='conv-exclusive'
        ),
    ):
        write = routing.write('/workspace/shared.txt', 'ok')
        executed = routing.execute('pwd')

    assert write.error is None
    assert executed.exit_code == 0
    assert provider.backend.files['/workspace/shared.txt'] == b'ok'
    assert provider.backend.commands == ['pwd']


def test_routing_forbids_vfs_fallback_and_workspace_mismatch_for_task_scope() -> None:
    """Subagent не деградирует в VFS, а чужой workspace и отсутствие контекста — отказ."""
    provider = _ProviderStub(fail=True)
    routing = SandboxWorkspaceBackend(provider, fallback_enabled=True)

    with (
        pytest.raises(SandboxUnavailableError),
        task_scope('task-1', workspace_access='artifacts', workspace_dir='/workspace'),
    ):
        routing._resolve()

    with (
        pytest.raises(SandboxUnavailableError),
        workspace_scope('conv-mismatch', 'user-1'),
        task_scope('task-1', workspace_access='artifacts', workspace_dir='/workspace', conversation_id='conv-other'),
    ):
        routing._resolve()

    with (
        pytest.raises(SandboxUnavailableError),
        workspace_scope('conv-down', 'user-1'),
        task_scope('task-1', workspace_access='artifacts', workspace_dir='/workspace', conversation_id='conv-down'),
    ):
        routing.execute('pwd')
    assert provider.keys
    assert routing._degraded == set()


def test_routing_degraded_conversation_cannot_fallback_for_task_scope() -> None:
    """Ранее деградировавший разговор под task-scope не отдаёт VFS даже с fallback."""
    provider = _ProviderStub(fail=True)
    routing = SandboxWorkspaceBackend(provider, fallback_enabled=True)
    with workspace_scope('conv-degraded-task', 'user-1'):
        target, is_sandbox = routing._resolve()
    assert isinstance(target, StateBackend)
    assert is_sandbox is False

    with (
        pytest.raises(SandboxUnavailableError),
        workspace_scope('conv-degraded-task', 'user-1'),
        task_scope(
            'task-1', workspace_access='artifacts', workspace_dir='/workspace', conversation_id='conv-degraded-task'
        ),
    ):
        routing._resolve()
