"""Docker-провайдер материализованного workspace для deepagents."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from src.infrastructure.logging import get_logger
from src.infrastructure.sandbox.contracts import (
    CleanupReport,
    SandboxOwnershipError,
    SandboxPolicyError,
    SandboxQuotaExceededError,
    SandboxUnavailableError,
    WorkspaceInventoryItem,
    WorkspaceKey,
    normalize_workspace_path,
)
from src.infrastructure.sandbox.docker_cli import (
    DockerCli,
    DockerResult,
    DockerRunner,
    _default_runner,
    _resolve_docker_binary,
    _run_bounded_subprocess,
    error_text as _error_text,
    is_not_found as _is_not_found,
    lines as _lines,
)
from src.infrastructure.sandbox.docker_posture import (
    CONTAINER_TMP_DIR as _CONTAINER_TMP_DIR,
    CONTAINER_USER as _CONTAINER_USER,
    CONVERSATION_LABEL as _CONVERSATION_LABEL,
    CREATED_AT_LABEL as _CREATED_AT_LABEL,
    EXPIRES_AT_LABEL as _EXPIRES_AT_LABEL,
    MANAGED_LABEL as _MANAGED_LABEL,
    USER_LABEL as _USER_LABEL,
    as_dict as _as_dict,
    parse_json_object as _parse_json_object,
    parse_optional_int as _parse_optional_int,
    verify_container_posture,
)
from src.infrastructure.sandbox.settings import parse_memory_limit_bytes

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_log = get_logger(__name__)

__all__ = [
    'DockerCli',
    'DockerResult',
    'DockerRunner',
    'DockerSandboxBackend',
    'DockerWorkspaceProvider',
    '_default_runner',
    '_resolve_docker_binary',
    '_run_bounded_subprocess',
    'verify_container_posture',
]

_DEFAULT_MAX_FILE_BYTES = 10_485_760
_DEFAULT_TTL_SEC = 3600
_EXIT_NOT_FOUND = 2
_EXIT_PERMISSION_DENIED = 13
_EXIT_IS_DIRECTORY = 21


class DockerSandboxBackend(BaseSandbox):
    """`BaseSandbox` поверх конкретного Docker-контейнера.

    Файловые операции deepagents наследуются от `BaseSandbox` и исполняются
    через `execute()`; upload/download идут потоком через `docker exec`,
    ограничены поддеревом `workspace_dir` (и `/tmp/.deepagents_edit_*` на upload)
    и лимитом `max_file_bytes`.
    """

    def __init__(
        self,
        *,
        docker: DockerCli,
        container_name: str,
        command_timeout_sec: int,
        max_output_bytes: int,
        workspace_dir: str = '/workspace',
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
        expires_at: int | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Привязать backend к контейнеру."""
        self._docker = docker
        self._container = container_name
        self._timeout = command_timeout_sec
        self._max_output = max_output_bytes
        self._workspace_dir = workspace_dir
        self._max_file_bytes = max_file_bytes
        self._expires_at = expires_at
        self._clock = clock or time.time

    @property
    def id(self) -> str:
        """Идентификатор песочницы (имя контейнера)."""
        return self._container

    @property
    def is_expired(self) -> bool:
        """Проверить, истёк ли TTL привязанной песочницы."""
        return self._expires_at is not None and self._clock() >= self._expires_at

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Выполнить shell-команду в контейнере с верхним ограничением времени и памяти."""
        if self.is_expired:
            return ExecuteResponse(
                output='Sandbox workspace истёк по TTL и недоступен для выполнения команд.',
                exit_code=1,
                truncated=False,
            )
        effective = min(timeout, self._timeout) if timeout is not None and timeout > 0 else self._timeout
        result = self._docker.run(
            ('exec', '-i', self._container, 'sh', '-lc', command),
            timeout=effective,
            max_capture_bytes=self._max_output + 1,
        )
        output = result.stdout
        if result.stderr:
            output = output + (b'\n' if output else b'') + result.stderr
        truncated = len(output) > self._max_output
        text = output[: self._max_output].decode('utf-8', errors='replace')
        if result.returncode is None:
            text = f'{text}\n[команда прервана по таймауту {effective}s]'.strip()
        return ExecuteResponse(output=text, exit_code=result.returncode, truncated=truncated)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:  # noqa: ASYNC109
        """Асинхронная версия execute без блокировки event loop."""
        return await asyncio.to_thread(self.execute, command, timeout=timeout)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Записать файлы строго внутрь `workspace_dir` (или `/tmp/.deepagents_edit_*`)."""
        responses: list[FileUploadResponse] = []
        for path, content in files:
            normalized = normalize_workspace_path(path, self._workspace_dir, allow_deepagents_tmp=True)
            if normalized is None:
                responses.append(FileUploadResponse(path=path, error='invalid_path'))
                continue
            if len(content) > self._max_file_bytes:
                responses.append(FileUploadResponse(path=path, error='file_too_large'))
                continue
            if self.is_expired:
                responses.append(FileUploadResponse(path=path, error='workspace_expired'))
                continue
            result = self._docker.run(
                (
                    'exec',
                    '-i',
                    self._container,
                    'sh',
                    '-c',
                    'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"',
                    'sh',
                    normalized,
                ),
                input_bytes=content,
                timeout=self._timeout,
            )
            if result.returncode == 0:
                responses.append(FileUploadResponse(path=path))
            else:
                responses.append(FileUploadResponse(path=path, error=_error_text(result, 'upload_failed')))
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Прочитать файлы строго из `workspace_dir` с ограничением размера на источнике."""
        responses: list[FileDownloadResponse] = []
        read_limit = self._max_file_bytes + 1
        script = (
            'if [ -d "$2" ]; then exit 21; fi; '
            'if [ ! -e "$2" ]; then exit 2; fi; '
            'if [ ! -r "$2" ]; then exit 13; fi; '
            'head -c "$1" -- "$2"'
        )
        for path in paths:
            normalized = normalize_workspace_path(path, self._workspace_dir)
            if normalized is None:
                responses.append(FileDownloadResponse(path=path, error='invalid_path'))
                continue
            if self.is_expired:
                responses.append(FileDownloadResponse(path=path, error='workspace_expired'))
                continue
            result = self._docker.run(
                ('exec', self._container, 'sh', '-c', script, 'sh', str(read_limit), normalized),
                timeout=self._timeout,
                max_capture_bytes=read_limit,
            )
            if result.returncode == 0:
                if len(result.stdout) > self._max_file_bytes:
                    responses.append(FileDownloadResponse(path=path, error='file_too_large'))
                else:
                    responses.append(FileDownloadResponse(path=path, content=result.stdout))
            else:
                responses.append(FileDownloadResponse(path=path, error=_download_error(result)))
        return responses


def _download_error(result: DockerResult) -> str:
    """Преобразовать код/stderr чтения файла внутри контейнера в стандартную ошибку."""
    stderr = result.stderr.decode('utf-8', errors='replace')
    if result.returncode == _EXIT_NOT_FOUND or 'No such file' in stderr:
        return 'file_not_found'
    if result.returncode == _EXIT_PERMISSION_DENIED:
        return 'permission_denied'
    if result.returncode == _EXIT_IS_DIRECTORY:
        return 'is_directory'
    return _error_text(result, 'read_failed')


@dataclass(frozen=True, slots=True)
class _DockerSession:
    """Кэшированная привязка контейнера к владельцу и TTL."""

    backend: DockerSandboxBackend
    user_hash: str
    expires_at: int


class DockerWorkspaceProvider:
    """Постоянные per-conversation workspace в Docker-контейнерах с TTL и квотами.

    Volume переживает пересоздание контейнера и рестарт worker до истечения TTL;
    все объекты помечаются хешами conversation/user и метками TTL. При повторном
    подключении проверяются владелец, TTL и posture изоляции контейнера/volume.
    """

    def __init__(  # noqa: PLR0913 - параметры конфигурации провайдера передаются явно
        self,
        *,
        image: str,
        container_prefix: str,
        workspace_dir: str,
        command_timeout_sec: int,
        max_output_bytes: int,
        memory_limit: str,
        cpu_limit: float,
        pids_limit: int,
        tmpfs_size_mb: int = 64,
        workspace_ttl_sec: int = _DEFAULT_TTL_SEC,
        max_workspaces_per_user: int = 5,
        max_total_workspaces: int = 50,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
        docker_runtime: str = '',
        docker: DockerCli | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Создать провайдер с параметрами из `SandboxConfig`."""
        self._image = image
        self._prefix = container_prefix
        self._workspace_dir = workspace_dir
        self._timeout = command_timeout_sec
        self._max_output = max_output_bytes
        self._memory_limit = memory_limit
        self._memory_limit_bytes = parse_memory_limit_bytes(memory_limit)
        self._cpu_limit = cpu_limit
        self._nano_cpus = round(cpu_limit * 1_000_000_000)
        self._pids_limit = pids_limit
        self._tmpfs_size_mb = tmpfs_size_mb
        self._workspace_ttl_sec = workspace_ttl_sec
        self._max_workspaces_per_user = max_workspaces_per_user
        self._max_total_workspaces = max_total_workspaces
        self._max_file_bytes = max_file_bytes
        self._docker_runtime = docker_runtime.strip()
        self._docker = docker or DockerCli()
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._sessions: dict[str, _DockerSession] = {}

    @property
    def name(self) -> str:
        """Имя провайдера."""
        return 'docker'

    def _container_name(self, key: WorkspaceKey) -> str:
        return f'{self._prefix}-{key.conversation_hash}'

    def _volume_name(self, key: WorkspaceKey) -> str:
        return f'{self._prefix}-vol-{key.conversation_hash}'

    def _labels(self, key: WorkspaceKey, *, created_at: int, expires_at: int) -> tuple[str, ...]:
        labels = [
            '--label',
            f'{_MANAGED_LABEL}=true',
            '--label',
            f'{_CONVERSATION_LABEL}={key.conversation_hash}',
            '--label',
            f'{_CREATED_AT_LABEL}={created_at}',
            '--label',
            f'{_EXPIRES_AT_LABEL}={expires_at}',
        ]
        if key.user_hash:
            labels.extend(('--label', f'{_USER_LABEL}={key.user_hash}'))
        return tuple(labels)

    def probe(self) -> None:
        """Проверить Docker daemon и наличие sandbox-образа."""
        daemon = self._docker.run(('info', '--format', '{{.ServerVersion}}'))
        if daemon.returncode != 0:
            raise SandboxUnavailableError(f'Docker daemon недоступен: {_error_text(daemon, "docker info failed")}')
        image = self._docker.run(('image', 'inspect', self._image))
        if image.returncode != 0:
            raise SandboxUnavailableError(f'образ {self._image!r} не найден; выполните make sandbox-up или make up')

    def build_image(self, *, context_dir: Path, dockerfile: Path) -> None:
        """Собрать образ песочницы; ошибка — `SandboxUnavailableError`."""
        result = self._docker.run(
            ('build', '-f', str(dockerfile), '-t', self._image, str(context_dir)),
            timeout=600,
        )
        if result.returncode != 0:
            raise SandboxUnavailableError(
                f'сборка sandbox-образа не удалась: {_error_text(result, "docker build failed")}'
            )

    def ensure(self, key: WorkspaceKey) -> DockerSandboxBackend:
        """Создать контейнер с volume или переподключиться к проверенному существующему."""
        if not key.conversation_id.strip():
            raise SandboxPolicyError('conversation_id не может быть пустым для sandbox workspace')
        with self._lock:
            now = self._clock()
            cached = self._sessions.get(key.conversation_hash)
            if cached is not None:
                if cached.user_hash != key.user_hash:
                    raise SandboxOwnershipError('sandbox workspace принадлежит другому владельцу')
                if now < cached.expires_at:
                    return cached.backend
                self._remove_unlocked(key)

            container = self._container_name(key)
            volume = self._volume_name(key)
            expires_at = self._attach_or_create(key, container, volume, now)
            backend = DockerSandboxBackend(
                docker=self._docker,
                container_name=container,
                command_timeout_sec=self._timeout,
                max_output_bytes=self._max_output,
                workspace_dir=self._workspace_dir,
                max_file_bytes=self._max_file_bytes,
                expires_at=expires_at,
                clock=self._clock,
            )
            self._sessions[key.conversation_hash] = _DockerSession(
                backend=backend,
                user_hash=key.user_hash,
                expires_at=expires_at,
            )
            _log.info(
                'sandbox-workspace готов',
                extra={'provider': 'docker', 'conversation_hash': key.conversation_hash},
            )
            return backend

    def _attach_or_create(self, key: WorkspaceKey, container: str, volume: str, now: float) -> int:
        """Проверить существующий контейнер или создать новый с соблюдением TTL и квот."""
        inspect = self._docker.run(('container', 'inspect', '--format', '{{json .}}', container))
        if inspect.returncode == 0:
            payload = _parse_json_object(inspect.stdout, 'container inspect')
            running, existing_expires = verify_container_posture(
                payload,
                expected_user_hash=key.user_hash,
                expected_runtime=self._docker_runtime,
                expected_image=self._image,
                expected_volume=volume,
                expected_workspace_dir=self._workspace_dir,
                max_memory_bytes=self._memory_limit_bytes,
                max_nano_cpus=self._nano_cpus,
                max_pids_limit=self._pids_limit,
            )
            if now >= existing_expires:
                self._remove_unlocked(key)
            else:
                if not running:
                    started = self._docker.run(('start', container))
                    if started.returncode != 0:
                        raise SandboxUnavailableError(
                            f'не удалось запустить sandbox-контейнер: {_error_text(started, "start failed")}'
                        )
                return existing_expires

        self._reap_expired_unlocked(now)
        self._check_quotas(key)
        return self._create_container(key, container, volume, now)

    def _check_quotas(self, key: WorkspaceKey) -> None:
        """Проверить глобальную и per-user квоту активных workspace перед созданием."""
        total = self._docker.run(('ps', '-aq', '--filter', f'label={_MANAGED_LABEL}=true'))
        if total.returncode != 0:
            raise SandboxUnavailableError(
                f'не удалось проверить глобальную квоту sandbox: {_error_text(total, "docker ps failed")}'
            )
        if len(_lines(total.stdout)) >= self._max_total_workspaces:
            raise SandboxQuotaExceededError(
                f'превышена глобальная квота sandbox workspace ({self._max_total_workspaces})'
            )
        if not key.user_hash:
            return
        per_user = self._docker.run(
            (
                'ps',
                '-aq',
                '--filter',
                f'label={_MANAGED_LABEL}=true',
                '--filter',
                f'label={_USER_LABEL}={key.user_hash}',
            )
        )
        if per_user.returncode != 0:
            raise SandboxUnavailableError(
                f'не удалось проверить пользовательскую квоту sandbox: {_error_text(per_user, "docker ps failed")}'
            )
        if len(_lines(per_user.stdout)) >= self._max_workspaces_per_user:
            raise SandboxQuotaExceededError(
                f'превышена квота sandbox workspace пользователя ({self._max_workspaces_per_user})'
            )

    def _prepare_volume(self, key: WorkspaceKey, volume: str, now: float) -> tuple[bool, int, tuple[str, ...]]:
        """Проверить существующий volume (владелец + TTL) или создать новый с метками."""
        created_at = int(now)
        expires_at = created_at + self._workspace_ttl_sec
        labels = self._labels(key, created_at=created_at, expires_at=expires_at)

        vol_inspect = self._docker.run(('volume', 'inspect', '--format', '{{json .}}', volume))
        if vol_inspect.returncode == 0:
            payload = _parse_json_object(vol_inspect.stdout, 'volume inspect')
            vol_labels = payload.get('Labels')
            if not isinstance(vol_labels, dict) or str(vol_labels.get(_MANAGED_LABEL) or '') != 'true':
                raise SandboxPolicyError('существующий Docker volume не помечен как управляемый sandbox')
            actual_owner = str(vol_labels.get(_USER_LABEL) or '')
            if actual_owner != key.user_hash:
                raise SandboxOwnershipError('существующий sandbox volume принадлежит другому владельцу')
            existing_expires = _parse_optional_int(vol_labels.get(_EXPIRES_AT_LABEL))
            if existing_expires is not None and now < existing_expires:
                effective_expires = min(existing_expires, expires_at)
                return True, effective_expires, self._labels(key, created_at=created_at, expires_at=effective_expires)
            rm_res = self._docker.run(('volume', 'rm', volume))
            if rm_res.returncode != 0 and not _is_not_found(rm_res):
                raise SandboxUnavailableError(
                    f'не удалось удалить просроченный volume песочницы: {_error_text(rm_res, "volume rm failed")}'
                )
            recheck = self._docker.run(('volume', 'inspect', '--format', '{{json .}}', volume))
            if recheck.returncode == 0:
                raise SandboxUnavailableError('просроченный volume песочницы остался после удаления')
            if not _is_not_found(recheck):
                raise SandboxUnavailableError(
                    f'не удалось подтвердить удаление просроченного volume: '
                    f'{_error_text(recheck, "volume inspect failed")}'
                )
        elif not _is_not_found(vol_inspect):
            raise SandboxUnavailableError(
                f'не удалось проверить volume песочницы: {_error_text(vol_inspect, "volume inspect failed")}'
            )

        volume_result = self._docker.run(('volume', 'create', *labels, volume))
        if volume_result.returncode != 0:
            raise SandboxUnavailableError(
                f'не удалось создать volume песочницы: {_error_text(volume_result, "volume create failed")}'
            )
        return False, expires_at, labels

    def _create_container(self, key: WorkspaceKey, container: str, volume: str, now: float) -> int:
        """Создать проверенный volume и изолированный контейнер без сети, root-прав и swap."""
        volume_existed, expires_at, labels = self._prepare_volume(key, volume, now)
        runtime_args = ('--runtime', self._docker_runtime) if self._docker_runtime else ()
        tmpfs_spec = f'{_CONTAINER_TMP_DIR}:rw,noexec,nosuid,nodev,size={self._tmpfs_size_mb}m'
        args = (
            'create',
            '--name',
            container,
            *labels,
            *runtime_args,
            '--network',
            'none',
            '--read-only',
            '--tmpfs',
            tmpfs_spec,
            '--cap-drop',
            'ALL',
            '--security-opt',
            'no-new-privileges:true',
            '--ipc',
            'private',
            '--pids-limit',
            str(self._pids_limit),
            '--memory',
            self._memory_limit,
            '--memory-swap',
            self._memory_limit,
            '--cpus',
            str(self._cpu_limit),
            '--user',
            _CONTAINER_USER,
            '--workdir',
            self._workspace_dir,
            '--mount',
            f'type=volume,source={volume},target={self._workspace_dir}',
            self._image,
            'sleep',
            'infinity',
        )
        created = self._docker.run(args)
        if created.returncode != 0:
            if not volume_existed:
                self._docker.run(('volume', 'rm', volume))
            raise SandboxUnavailableError(
                f'не удалось создать sandbox-контейнер: {_error_text(created, "create failed")}'
            )
        started = self._docker.run(('start', container))
        if started.returncode != 0:
            self._docker.run(('rm', '-f', container))
            if not volume_existed:
                self._docker.run(('volume', 'rm', volume))
            raise SandboxUnavailableError(
                f'не удалось запустить sandbox-контейнер: {_error_text(started, "start failed")}'
            )
        return expires_at

    def _remove_unlocked(self, key: WorkspaceKey) -> bool:
        """Удалить контейнер и volume разговора; при сбое не скрывать ошибку и не терять учёт."""
        container = self._container_name(key)
        volume = self._volume_name(key)
        rm_container = self._docker.run(('rm', '-f', container))
        rm_volume = self._docker.run(('volume', 'rm', volume))

        errors: list[str] = []
        if rm_container.returncode != 0 and not _is_not_found(rm_container):
            errors.append(f'container: {_error_text(rm_container, "rm failed")}')
        if rm_volume.returncode != 0 and not _is_not_found(rm_volume):
            errors.append(f'volume: {_error_text(rm_volume, "volume rm failed")}')
        if errors:
            raise SandboxUnavailableError(f'не удалось удалить sandbox workspace: {"; ".join(errors)}')

        self._sessions.pop(key.conversation_hash, None)
        return rm_container.returncode == 0 or rm_volume.returncode == 0

    def remove(self, key: WorkspaceKey) -> bool:
        """Удалить контейнер и volume разговора."""
        with self._lock:
            return self._remove_unlocked(key)

    def _remove_resources(
        self, names: tuple[str, ...], *, cmd_prefix: tuple[str, ...], fallback_error: str
    ) -> tuple[set[str], list[str]]:
        """Удалить список контейнеров/volume и вернуть `(удалённые, ошибки)`."""
        removed: set[str] = set()
        failures: list[str] = []
        for name in names:
            res = self._docker.run((*cmd_prefix, name))
            if res.returncode == 0:
                removed.add(name)
            elif not _is_not_found(res):
                failures.append(f'{name}: {_error_text(res, fallback_error)}')
        return removed, failures

    def remove_user(self, user_id: str) -> int:
        """Удалить все контейнеры и volume-ы владельца; ошибки Docker не глотаются."""
        user_hash = WorkspaceKey('', user_id).user_hash
        if not user_hash:
            return 0
        with self._lock:
            containers = self._docker.run(
                (
                    'ps',
                    '-aq',
                    '--filter',
                    f'label={_MANAGED_LABEL}=true',
                    '--filter',
                    f'label={_USER_LABEL}={user_hash}',
                )
            )
            if containers.returncode != 0:
                raise SandboxUnavailableError(
                    f'не удалось получить контейнеры пользователя: {_error_text(containers, "docker ps failed")}'
                )
            volumes = self._docker.run(
                (
                    'volume',
                    'ls',
                    '-q',
                    '--filter',
                    f'label={_MANAGED_LABEL}=true',
                    '--filter',
                    f'label={_USER_LABEL}={user_hash}',
                )
            )
            if volumes.returncode != 0:
                raise SandboxUnavailableError(
                    f'не удалось получить volume пользователя: {_error_text(volumes, "volume ls failed")}'
                )

            removed_containers, c_failures = self._remove_resources(
                _lines(containers.stdout), cmd_prefix=('rm', '-f'), fallback_error='rm failed'
            )
            removed_volumes, v_failures = self._remove_resources(
                _lines(volumes.stdout), cmd_prefix=('volume', 'rm'), fallback_error='volume rm failed'
            )
            failures = c_failures + v_failures
            removed = len(removed_containers) + len(removed_volumes)

            for conv_hash, sess in list(self._sessions.items()):
                if sess.user_hash == user_hash and (not failures or sess.backend.id in removed_containers):
                    self._sessions.pop(conv_hash, None)

            if failures:
                raise SandboxUnavailableError(f'неполная очистка sandbox пользователя: {"; ".join(failures[:5])}')
            if removed:
                _log.info('sandbox-workspace пользователя удалены', extra={'provider': 'docker', 'count': removed})
            return removed

    def list_workspaces(self, *, now: float | None = None) -> tuple[WorkspaceInventoryItem, ...]:
        """Вернуть read-only инвентаризацию управляемых Docker workspace без сырых ID."""
        effective_now = self._clock() if now is None else now
        with self._lock:
            return self._list_workspaces_unlocked(effective_now)

    def _list_workspaces_unlocked(self, now: float) -> tuple[WorkspaceInventoryItem, ...]:
        listed = self._docker.run(('ps', '-aq', '--filter', f'label={_MANAGED_LABEL}=true'))
        if listed.returncode != 0:
            raise SandboxUnavailableError(
                f'не удалось получить список sandbox-контейнеров: {_error_text(listed, "docker ps failed")}'
            )
        items: list[WorkspaceInventoryItem] = []
        for container_id in _lines(listed.stdout):
            inspect = self._docker.run(('container', 'inspect', '--format', '{{json .}}', container_id))
            if inspect.returncode != 0:
                continue
            try:
                payload = _parse_json_object(inspect.stdout, 'container inspect')
            except SandboxPolicyError:
                continue
            config = _as_dict(payload.get('Config'))
            state = _as_dict(payload.get('State'))
            labels = _as_dict(config.get('Labels'))
            created_at = _parse_optional_int(labels.get(_CREATED_AT_LABEL))
            expires_at = _parse_optional_int(labels.get(_EXPIRES_AT_LABEL))
            raw_name = str(payload.get('Name') or container_id).lstrip('/')
            items.append(
                WorkspaceInventoryItem(
                    name=raw_name,
                    provider='docker',
                    conversation_hash=str(labels.get(_CONVERSATION_LABEL) or ''),
                    user_hash=str(labels.get(_USER_LABEL) or ''),
                    running=bool(state.get('Running')),
                    created_at=created_at,
                    expires_at=expires_at,
                    expired=expires_at is None or now >= expires_at,
                )
            )
        return tuple(items)

    def reap_expired(self, *, now: float | None = None) -> CleanupReport:
        """Удалить истёкшие (и legacy без TTL) контейнеры и volume-ы, не затрагивая активные."""
        effective_now = self._clock() if now is None else now
        with self._lock:
            return self._reap_expired_unlocked(effective_now)

    def _reap_single_container(
        self,
        container_id: str,
        now: float,
        removed_volume_names: set[str],
    ) -> tuple[int, int, int, list[str]]:
        """Обработать один контейнер в рамках TTL-очистки: `(rm_c, rm_v, active, errors)`."""
        inspect = self._docker.run(('container', 'inspect', '--format', '{{json .}}', container_id))
        if inspect.returncode != 0:
            err = (
                []
                if _is_not_found(inspect)
                else [f'{container_id}: {_error_text(inspect, "container inspect failed")}']
            )
            return 0, 0, 0, err
        try:
            payload = _parse_json_object(inspect.stdout, 'container inspect')
        except SandboxPolicyError as exc:
            return 0, 0, 0, [f'{container_id}: {exc}']

        labels = _as_dict(_as_dict(payload.get('Config')).get('Labels'))
        expires_at = _parse_optional_int(labels.get(_EXPIRES_AT_LABEL))
        if expires_at is not None and now < expires_at:
            return 0, 0, 1, []

        conv_hash = str(labels.get(_CONVERSATION_LABEL) or '')
        rm_res = self._docker.run(('rm', '-f', container_id))
        if rm_res.returncode != 0 and not _is_not_found(rm_res):
            return 0, 0, 0, [f'{container_id}: {_error_text(rm_res, "container rm failed")}']

        removed_c = 1 if rm_res.returncode == 0 else 0
        if removed_c and conv_hash:
            self._sessions.pop(conv_hash, None)
        removed_v = 0
        vol_errors: list[str] = []
        if conv_hash:
            vol_name = f'{self._prefix}-vol-{conv_hash}'
            vol_rm = self._docker.run(('volume', 'rm', vol_name))
            if vol_rm.returncode == 0:
                removed_volume_names.add(vol_name)
                removed_v = 1
            elif not _is_not_found(vol_rm):
                vol_errors.append(f'{vol_name}: {_error_text(vol_rm, "volume rm failed")}')
        return removed_c, removed_v, 0, vol_errors

    def _reap_expired_unlocked(self, now: float) -> CleanupReport:
        removed_containers = 0
        removed_volumes = 0
        active_remaining = 0
        errors: list[str] = []
        removed_volume_names: set[str] = set()

        listed = self._docker.run(('ps', '-aq', '--filter', f'label={_MANAGED_LABEL}=true'))
        if listed.returncode != 0:
            errors.append(_error_text(listed, 'docker ps failed'))
            return CleanupReport(provider='docker', errors=tuple(errors))

        for container_id in _lines(listed.stdout):
            rm_c, rm_v, active, item_errors = self._reap_single_container(container_id, now, removed_volume_names)
            removed_containers += rm_c
            removed_volumes += rm_v
            active_remaining += active
            errors.extend(item_errors)

        orphan_removed, orphan_errors = self._reap_orphan_volumes(now, removed_volume_names)
        removed_volumes += orphan_removed
        errors.extend(orphan_errors)

        if removed_containers or removed_volumes:
            _log.info(
                'просроченные sandbox-workspace очищены',
                extra={
                    'provider': 'docker',
                    'removed_containers': removed_containers,
                    'removed_volumes': removed_volumes,
                    'active_remaining': active_remaining,
                },
            )
        return CleanupReport(
            provider='docker',
            removed_containers=removed_containers,
            removed_volumes=removed_volumes,
            active_remaining=active_remaining,
            errors=tuple(errors),
        )

    def _reap_orphan_volumes(self, now: float, already_removed: set[str]) -> tuple[int, list[str]]:
        """Удалить управляемые volume-ы с истёкшим или отсутствующим TTL, оставшиеся без контейнера."""
        listed = self._docker.run(('volume', 'ls', '-q', '--filter', f'label={_MANAGED_LABEL}=true'))
        if listed.returncode != 0:
            return 0, [_error_text(listed, 'volume ls failed')]
        removed = 0
        errors: list[str] = []
        for vol_name in _lines(listed.stdout):
            if vol_name in already_removed:
                continue
            inspect = self._docker.run(('volume', 'inspect', '--format', '{{json .}}', vol_name))
            if inspect.returncode != 0:
                if not _is_not_found(inspect):
                    errors.append(f'{vol_name}: {_error_text(inspect, "volume inspect failed")}')
                continue
            try:
                payload = _parse_json_object(inspect.stdout, 'volume inspect')
            except SandboxPolicyError as exc:
                errors.append(f'{vol_name}: {exc}')
                continue
            labels = _as_dict(payload.get('Labels'))
            expires_at = _parse_optional_int(labels.get(_EXPIRES_AT_LABEL))
            if expires_at is not None and now < expires_at:
                continue
            rm_res = self._docker.run(('volume', 'rm', vol_name))
            if rm_res.returncode == 0:
                removed += 1
            elif not _is_not_found(rm_res):
                errors.append(f'{vol_name}: {_error_text(rm_res, "volume rm failed")}')
        return removed, errors

    def prune(self) -> int:
        """Удалить все управляемые контейнеры и volume-ы (явная очистка)."""
        with self._lock:
            containers = self._docker.run(('ps', '-aq', '--filter', f'label={_MANAGED_LABEL}=true'))
            if containers.returncode != 0:
                raise SandboxUnavailableError(
                    f'не удалось получить контейнеры для prune: {_error_text(containers, "docker ps failed")}'
                )
            volumes = self._docker.run(('volume', 'ls', '-q', '--filter', f'label={_MANAGED_LABEL}=true'))
            if volumes.returncode != 0:
                raise SandboxUnavailableError(
                    f'не удалось получить volume для prune: {_error_text(volumes, "volume ls failed")}'
                )
            removed = 0
            failures: list[str] = []
            for container in _lines(containers.stdout):
                res = self._docker.run(('rm', '-f', container))
                if res.returncode == 0:
                    removed += 1
                elif not _is_not_found(res):
                    failures.append(f'{container}: {_error_text(res, "rm failed")}')
            for volume in _lines(volumes.stdout):
                res = self._docker.run(('volume', 'rm', volume))
                if res.returncode == 0:
                    removed += 1
                elif not _is_not_found(res):
                    failures.append(f'{volume}: {_error_text(res, "volume rm failed")}')
            if failures:
                raise SandboxUnavailableError(f'ошибки prune sandbox: {"; ".join(failures[:5])}')
            self._sessions.clear()
            return removed
