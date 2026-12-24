"""Docker-провайдер материализованного workspace для deepagents."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text
from src.infrastructure.sandbox.contracts import (
    SandboxUnavailableError,
    WorkspaceKey,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

_log = get_logger(__name__)

__all__ = ['DockerCli', 'DockerResult', 'DockerSandboxBackend', 'DockerWorkspaceProvider']

_MANAGED_LABEL = 'sisyphus.sandbox.managed'
_CONVERSATION_LABEL = 'sisyphus.sandbox.conversation_hash'
_USER_LABEL = 'sisyphus.sandbox.user_hash'
_CONTAINER_USER = '1000:1000'


@dataclass(frozen=True, slots=True)
class DockerResult:
    """Результат вызова Docker CLI."""

    returncode: int | None
    stdout: bytes = b''
    stderr: bytes = b''

    @property
    def text(self) -> str:
        """Сжатый stdout/stderr для диагностических сообщений."""
        out = self.stdout.decode('utf-8', errors='replace').strip()
        err = self.stderr.decode('utf-8', errors='replace').strip()
        return '\n'.join(item for item in (out, err) if item)


class DockerRunner(Protocol):
    """Исполнитель argv Docker CLI (подменяется в тестах)."""

    def __call__(
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> DockerResult: ...


def _default_runner(
    args: Sequence[str], *, input_bytes: bytes | None = None, timeout: float | None = None
) -> DockerResult:
    """Запустить Docker CLI без shell и вернуть байтовый результат."""
    try:
        completed = subprocess.run(  # noqa: S603 - фиксированный argv, без shell
            list(args),
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        _log.debug('Docker CLI не найден', extra={'error_type': type(exc).__name__})
        return DockerResult(127, b'', str(exc).encode('utf-8', errors='replace'))
    except subprocess.TimeoutExpired as exc:
        _log.debug('Docker CLI не ответил за отведённое время', extra={'error_type': type(exc).__name__})
        stdout = exc.stdout if isinstance(exc.stdout, bytes) else (exc.stdout or '').encode('utf-8', errors='replace')
        stderr = exc.stderr if isinstance(exc.stderr, bytes) else (exc.stderr or '').encode('utf-8', errors='replace')
        return DockerResult(None, stdout, stderr)
    return DockerResult(completed.returncode, completed.stdout or b'', completed.stderr or b'')


def _resolve_docker_binary(override: str = '') -> str:
    """Найти Docker CLI по явному пути из `SandboxConfig` или в PATH."""
    explicit = override.strip()
    if explicit:
        return explicit
    candidates = ('docker.exe', 'docker') if os.name == 'nt' else ('docker', 'docker.exe')
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    msg = 'Docker CLI не найден в PATH (нужен docker или docker.exe)'
    raise SandboxUnavailableError(msg)


class DockerCli:
    """Тонкая синхронная обёртка над Docker CLI с инъекцией для тестов."""

    def __init__(self, binary: str | None = None, *, runner: DockerRunner | None = None) -> None:
        """Создать обёртку.

        Args:
            binary: Путь к Docker CLI; по умолчанию ищется в PATH.
            runner: Тестовый исполнитель argv; по умолчанию `subprocess.run`.
        """
        normalized = (binary or '').strip()
        self._binary: str | None = normalized or None
        self._runner = runner or _default_runner

    @property
    def binary(self) -> str:
        """Разрешённый путь к Docker CLI из конфига или PATH."""
        if self._binary is None:
            self._binary = _resolve_docker_binary()
        return self._binary

    def run(
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> DockerResult:
        """Выполнить `docker <args>`; не бросает на ненулевом коде."""
        return self._runner([self.binary, *args], input_bytes=input_bytes, timeout=timeout)


class DockerSandboxBackend(BaseSandbox):
    """`BaseSandbox` поверх конкретного Docker-контейнера.

    Файловые операции deepagents наследуются от `BaseSandbox` и исполняются
    через `execute()`; upload/download идут потоком через `docker exec`, чтобы
    не упираться в `ARG_MAX` и не зависеть от shell-кавычек.
    """

    def __init__(
        self,
        *,
        docker: DockerCli,
        container_name: str,
        command_timeout_sec: int,
        max_output_bytes: int,
    ) -> None:
        """Привязать backend к контейнеру."""
        self._docker = docker
        self._container = container_name
        self._timeout = command_timeout_sec
        self._max_output = max_output_bytes

    @property
    def id(self) -> str:
        """Идентификатор песочницы (имя контейнера)."""
        return self._container

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Выполнить shell-команду в контейнере с ограничением времени."""
        effective = timeout if timeout is not None and timeout > 0 else self._timeout
        result = self._docker.run(
            ('exec', '-i', self._container, 'sh', '-lc', command),
            timeout=effective,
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
        """Записать файлы в контейнер через stdin `docker exec`."""
        responses: list[FileUploadResponse] = []
        for path, content in files:
            if not path.startswith('/'):
                responses.append(FileUploadResponse(path=path, error='invalid_path'))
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
                    path,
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
        """Прочитать файлы из контейнера через stdout `docker exec`."""
        responses: list[FileDownloadResponse] = []
        for path in paths:
            if not path.startswith('/'):
                responses.append(FileDownloadResponse(path=path, error='invalid_path'))
                continue
            result = self._docker.run(
                ('exec', self._container, 'sh', '-c', 'cat -- "$1"', 'sh', path),
                timeout=self._timeout,
            )
            if result.returncode == 0:
                responses.append(FileDownloadResponse(path=path, content=result.stdout))
            else:
                stderr = result.stderr.decode('utf-8', errors='replace')
                error = 'file_not_found' if 'No such file' in stderr else _error_text(result, 'read_failed')
                responses.append(FileDownloadResponse(path=path, error=error))
        return responses


def _error_text(result: DockerResult, fallback: str) -> str:
    """Сжать ошибку Docker CLI до короткой замаскированной строки без секретов/шума."""
    detail = mask_text(result.text)[:300]
    return detail or fallback


class DockerWorkspaceProvider:
    """Постоянные per-conversation workspace в Docker-контейнерах.

    Volume переживает пересоздание контейнера и рестарт worker; контейнер
    можно потерять без потери файлов. Все объекты помечаются хешами
    conversation/user, поэтому cleanup по пользователю не требует сырых id.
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
        docker: DockerCli | None = None,
    ) -> None:
        """Создать провайдер с параметрами из `SandboxConfig`."""
        self._image = image
        self._prefix = container_prefix
        self._workspace_dir = workspace_dir
        self._timeout = command_timeout_sec
        self._max_output = max_output_bytes
        self._memory_limit = memory_limit
        self._cpu_limit = cpu_limit
        self._pids_limit = pids_limit
        self._docker = docker or DockerCli()
        self._lock = threading.Lock()
        self._sessions: dict[str, DockerSandboxBackend] = {}

    @property
    def name(self) -> str:
        """Имя провайдера."""
        return 'docker'

    def _container_name(self, key: WorkspaceKey) -> str:
        return f'{self._prefix}-{key.conversation_hash}'

    def _volume_name(self, key: WorkspaceKey) -> str:
        return f'{self._prefix}-vol-{key.conversation_hash}'

    def _labels(self, key: WorkspaceKey) -> tuple[str, ...]:
        labels = [
            '--label',
            f'{_MANAGED_LABEL}=true',
            '--label',
            f'{_CONVERSATION_LABEL}={key.conversation_hash}',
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
        """Создать контейнер с volume или переподключиться к существующему."""
        with self._lock:
            cached = self._sessions.get(key.conversation_hash)
            if cached is not None:
                return cached
            container = self._container_name(key)
            volume = self._volume_name(key)
            inspect = self._docker.run(('container', 'inspect', '--format', '{{.State.Running}}', container))
            if inspect.returncode == 0:
                if inspect.stdout.decode('utf-8', errors='replace').strip().lower() != 'true':
                    started = self._docker.run(('start', container))
                    if started.returncode != 0:
                        raise SandboxUnavailableError(
                            f'не удалось запустить sandbox-контейнер: {_error_text(started, "start failed")}'
                        )
            else:
                self._create_container(key, container, volume)
            backend = DockerSandboxBackend(
                docker=self._docker,
                container_name=container,
                command_timeout_sec=self._timeout,
                max_output_bytes=self._max_output,
            )
            self._sessions[key.conversation_hash] = backend
            _log.info(
                'sandbox-workspace готов',
                extra={'provider': 'docker', 'conversation_hash': key.conversation_hash},
            )
            return backend

    def _create_container(self, key: WorkspaceKey, container: str, volume: str) -> None:
        """Создать volume и контейнер; контейнер работает без сети и root-прав."""
        volume_result = self._docker.run(('volume', 'create', *self._labels(key), volume))
        if volume_result.returncode != 0:
            raise SandboxUnavailableError(
                f'не удалось создать volume песочницы: {_error_text(volume_result, "volume create failed")}'
            )
        args = (
            'create',
            '--name',
            container,
            *self._labels(key),
            '--network',
            'none',
            '--read-only',
            '--tmpfs',
            '/tmp:rw,noexec,nosuid,size=64m',  # noqa: S108 - tmpfs внутри контейнера, не путь хоста
            '--cap-drop',
            'ALL',
            '--security-opt',
            'no-new-privileges',
            '--pids-limit',
            str(self._pids_limit),
            '--memory',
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
            raise SandboxUnavailableError(
                f'не удалось создать sandbox-контейнер: {_error_text(created, "create failed")}'
            )
        started = self._docker.run(('start', container))
        if started.returncode != 0:
            self._docker.run(('rm', '-f', container))
            raise SandboxUnavailableError(
                f'не удалось запустить sandbox-контейнер: {_error_text(started, "start failed")}'
            )

    def remove(self, key: WorkspaceKey) -> bool:
        """Удалить контейнер и volume разговора."""
        with self._lock:
            container = self._container_name(key)
            volume = self._volume_name(key)
            self._sessions.pop(key.conversation_hash, None)
            removed_container = self._docker.run(('rm', '-f', container)).returncode == 0
            removed_volume = self._docker.run(('volume', 'rm', volume)).returncode == 0
            return removed_container or removed_volume

    def remove_user(self, user_id: str) -> int:
        """Удалить все контейнеры и volume-ы пользователя по хешу владельца."""
        user_hash = WorkspaceKey('', user_id).user_hash
        if not user_hash:
            return 0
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
        removed = 0
        for container in _lines(containers.stdout):
            if self._docker.run(('rm', '-f', container)).returncode == 0:
                removed += 1
        for volume in _lines(volumes.stdout):
            if self._docker.run(('volume', 'rm', volume)).returncode == 0:
                removed += 1
        if removed:
            self._sessions.clear()
            _log.info('sandbox-workspace пользователя удалены', extra={'provider': 'docker', 'count': removed})
        return removed

    def prune(self) -> int:
        """Удалить все управляемые контейнеры и volume-ы (явная очистка)."""
        containers = self._docker.run(('ps', '-aq', '--filter', f'label={_MANAGED_LABEL}=true'))
        volumes = self._docker.run(('volume', 'ls', '-q', '--filter', f'label={_MANAGED_LABEL}=true'))
        removed = 0
        for container in _lines(containers.stdout):
            if self._docker.run(('rm', '-f', container)).returncode == 0:
                removed += 1
        for volume in _lines(volumes.stdout):
            if self._docker.run(('volume', 'rm', volume)).returncode == 0:
                removed += 1
        self._sessions.clear()
        return removed


def _lines(payload: bytes) -> tuple[str, ...]:
    """Разобрать построчный stdout Docker CLI."""
    return tuple(line.strip() for line in payload.decode('utf-8', errors='replace').splitlines() if line.strip())
