"""Обёртка Docker CLI с ограниченным захватом вывода в памяти хоста и таймаутами."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Protocol

from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text
from src.infrastructure.sandbox.contracts import SandboxUnavailableError

if TYPE_CHECKING:
    from collections.abc import Sequence

_log = get_logger(__name__)

__all__ = [
    'DockerCli',
    'DockerResult',
    'DockerRunner',
    'error_text',
    'is_not_found',
    'lines',
]

_DEFAULT_LIFECYCLE_TIMEOUT_SEC = 30.0
_READ_CHUNK_BYTES = 8192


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
    ) -> DockerResult:
        """Запустить Docker CLI с заданным argv и опциональными stdin/timeout."""
        ...


def _read_stream_bounded(stream: IO[bytes] | None, limit: int, out: bytearray) -> None:
    """Считать поток процесса в `out` с жёстким потолком памяти `limit` байт."""
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                break
            remaining = limit - len(out)
            if remaining > 0:
                out.extend(chunk[:remaining])
    finally:
        stream.close()


def _run_bounded_subprocess(
    args: Sequence[str],
    *,
    input_bytes: bytes | None,
    timeout: float | None,
    max_capture_bytes: int,
) -> DockerResult:
    """Запустить subprocess без shell и ограничить объём stdout/stderr в памяти хоста."""
    try:
        proc = subprocess.Popen(  # noqa: S603 - фиксированный argv, без shell
            list(args),
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        _log.debug('Docker CLI не найден', extra={'error_type': type(exc).__name__})
        return DockerResult(127, b'', str(exc).encode('utf-8', errors='replace'))

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    t_out = threading.Thread(
        target=_read_stream_bounded, args=(proc.stdout, max_capture_bytes, stdout_buf), daemon=True
    )
    t_err = threading.Thread(
        target=_read_stream_bounded, args=(proc.stderr, max_capture_bytes, stderr_buf), daemon=True
    )
    t_out.start()
    t_err.start()

    if proc.stdin is not None:
        try:
            if input_bytes is not None:
                proc.stdin.write(input_bytes)
        except BrokenPipeError:
            pass
        finally:
            proc.stdin.close()

    returncode: int | None
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _log.debug('Docker CLI не ответил за отведённое время', extra={'timeout': timeout})
        proc.kill()
        proc.wait()
        returncode = None
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    return DockerResult(returncode, bytes(stdout_buf), bytes(stderr_buf))


def _default_runner(
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    timeout: float | None = None,
    max_capture_bytes: int | None = None,
) -> DockerResult:
    """Запустить Docker CLI без shell и вернуть байтовый результат."""
    if max_capture_bytes is not None:
        return _run_bounded_subprocess(
            args,
            input_bytes=input_bytes,
            timeout=timeout,
            max_capture_bytes=max_capture_bytes,
        )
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

    def __init__(
        self,
        binary: str | None = None,
        *,
        runner: DockerRunner | None = None,
        default_timeout_sec: float = _DEFAULT_LIFECYCLE_TIMEOUT_SEC,
    ) -> None:
        """Создать обёртку.

        Args:
            binary: Путь к Docker CLI; по умолчанию ищется в PATH.
            runner: Тестовый исполнитель argv; по умолчанию `_default_runner`.
            default_timeout_sec: Верхний таймаут для lifecycle-команд Docker CLI.
        """
        normalized = (binary or '').strip()
        self._binary: str | None = normalized or None
        self._runner = runner
        self._default_timeout_sec = default_timeout_sec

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
        max_capture_bytes: int | None = None,
    ) -> DockerResult:
        """Выполнить `docker <args>`; не бросает на ненулевом коде."""
        effective_timeout = self._default_timeout_sec if timeout is None else timeout
        argv = [self.binary, *args]
        if self._runner is None:
            return _default_runner(
                argv,
                input_bytes=input_bytes,
                timeout=effective_timeout,
                max_capture_bytes=max_capture_bytes,
            )
        return self._runner(argv, input_bytes=input_bytes, timeout=effective_timeout)


def error_text(result: DockerResult, fallback: str) -> str:
    """Сжать ошибку Docker CLI до короткой замаскированной строки без секретов/шума."""
    detail = mask_text(result.text)[:300]
    return detail or fallback


def is_not_found(result: DockerResult) -> bool:
    """Определить, что целевой контейнер или volume Docker уже отсутствует."""
    lowered = result.text.lower()
    return 'no such container' in lowered or 'no such volume' in lowered


def lines(payload: bytes) -> tuple[str, ...]:
    """Разобрать построчный stdout Docker CLI."""
    return tuple(line.strip() for line in payload.decode('utf-8', errors='replace').splitlines() if line.strip())
