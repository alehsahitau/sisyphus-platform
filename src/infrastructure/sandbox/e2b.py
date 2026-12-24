"""Опциональный E2B-провайдер материализованного workspace.

Пакет `e2b` не входит в runtime-зависимости: адаптер импортирует его лениво и
проваливается в graceful degradation, если SDK/ключ недоступны. Сессии
разговоров хранятся в небольшом локальном JSON-файле по хешам id; сырые
идентификаторы в состояние и логи не попадают.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import posixpath
import shlex
import threading
from typing import TYPE_CHECKING, Any

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from src.infrastructure.logging import get_logger
from src.infrastructure.sandbox.contracts import (
    SandboxUnavailableError,
    WorkspaceKey,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_log = get_logger(__name__)

__all__ = ['E2BSandboxBackend', 'E2BWorkspaceProvider']


def _accepts_keyword(func: Any, name: str) -> bool:
    """Проверить, принимает ли метод SDK именованный аргумент (или `**kwargs`)."""
    try:
        parameters = inspect.signature(func).parameters.values()
    except (TypeError, ValueError) as exc:
        _log.debug('e2b: сигнатура метода недоступна', extra={'error_type': type(exc).__name__})
        return False
    return any(parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters)


def _supports_lifecycle(create: Any) -> bool:
    """Проверить, принимает ли `create(...)` аргумент `lifecycle` по сигнатуре."""
    return _accepts_keyword(create, 'lifecycle')


class E2BSandboxBackend(BaseSandbox):
    """`BaseSandbox` поверх sync-клиента E2B `Sandbox`."""

    def __init__(
        self,
        *,
        sandbox: Any,
        workspace_dir: str,
        command_timeout_sec: int,
        max_output_bytes: int,
    ) -> None:
        """Обернуть готовый E2B sandbox-объект."""
        self._sandbox = sandbox
        self._workspace_dir = workspace_dir
        self._timeout = command_timeout_sec
        self._max_output = max_output_bytes

    @property
    def id(self) -> str:
        """Идентификатор E2B-песочницы."""
        return str(getattr(self._sandbox, 'sandbox_id', '') or 'e2b')

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Выполнить команду в workspace-каталоге песочницы."""
        effective = timeout if timeout is not None and timeout > 0 else self._timeout
        wrapped = f'cd {shlex.quote(self._workspace_dir)} && {{ {command}\n}}'
        try:
            result = self._sandbox.commands.run(wrapped, timeout=effective)
        except Exception as exc:  # noqa: BLE001 - ошибка провайдера должна вернуться модели
            return ExecuteResponse(output=f' E2B execute failed: {type(exc).__name__}: {exc}', exit_code=1)
        stdout = str(getattr(result, 'stdout', '') or '')
        stderr = str(getattr(result, 'stderr', '') or '')
        output = '\n'.join(part for part in (stdout, stderr) if part)
        truncated = len(output) > self._max_output
        exit_code = getattr(result, 'exit_code', None)
        return ExecuteResponse(output=output[: self._max_output], exit_code=exit_code, truncated=truncated)

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:  # noqa: ASYNC109
        """Асинхронная версия execute."""
        return await asyncio.to_thread(self.execute, command, timeout=timeout)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Записать файлы в E2B-песочницу."""
        responses: list[FileUploadResponse] = []
        for path, content in files:
            try:
                parent = posixpath.dirname(path) or '/'
                self._sandbox.commands.run(f'mkdir -p -- {shlex.quote(parent)}', timeout=self._timeout)
                self._sandbox.files.write(path, content)
                responses.append(FileUploadResponse(path=path))
            except Exception as exc:  # noqa: BLE001 - частичный успех батча
                responses.append(FileUploadResponse(path=path, error=f'{type(exc).__name__}: {exc}'))
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Прочитать файлы из E2B-песочницы."""
        responses: list[FileDownloadResponse] = []
        for path in paths:
            try:
                raw = self._sandbox.files.read(path)
                content = raw if isinstance(raw, bytes) else str(raw).encode('utf-8')
                responses.append(FileDownloadResponse(path=path, content=content))
            except Exception as exc:  # noqa: BLE001 - частичный успех батча
                responses.append(FileDownloadResponse(path=path, error=f'{type(exc).__name__}: {exc}'))
        return responses


class E2BWorkspaceProvider:
    """Постоянные E2B-песочницы, привязанные к разговору через state-файл."""

    def __init__(
        self,
        *,
        api_key: str,
        template: str,
        timeout_sec: int,
        workspace_dir: str,
        command_timeout_sec: int,
        max_output_bytes: int,
        state_file: Path,
        sdk_factory: Callable[[], Any] | None = None,
    ) -> None:
        """Создать провайдер.

        Args:
            api_key: E2B API key; пустой означает недоступность провайдера.
            template: Шаблон песочницы; пустой — дефолтный.
            timeout_sec: Время жизни песочницы до pause/kill.
            workspace_dir: Корневой workspace внутри песочницы.
            command_timeout_sec: Таймаут одной команды.
            max_output_bytes: Предел вывода.
            state_file: JSON-файл соответствия `conversation_hash → sandbox_id`.
            sdk_factory: Тестовая подмена импорта `e2b.Sandbox`.
        """
        self._api_key = api_key
        self._template = template
        self._timeout_sec = timeout_sec
        self._workspace_dir = workspace_dir
        self._command_timeout = command_timeout_sec
        self._max_output = max_output_bytes
        self._state_file = state_file
        self._sdk_factory = sdk_factory
        self._lock = threading.Lock()
        self._sessions: dict[str, E2BSandboxBackend] = {}

    @property
    def name(self) -> str:
        """Имя провайдера."""
        return 'e2b'

    def _sdk(self) -> Any:
        """Лениво импортировать E2B SDK или использовать тестовую фабрику.

        Ключ передаётся явно в методы SDK: глобальный `E2B_API_KEY` процесса не
        меняется, чтобы не смешивать ключи разных провайдеров/тестов.
        """
        if self._sdk_factory is not None:
            return self._sdk_factory()
        try:
            from e2b import Sandbox  # ty: ignore[import-not-found]  # noqa: PLC0415 - опциональная зависимость
        except ImportError as exc:
            raise SandboxUnavailableError(
                'E2B SDK не установлен; установите пакет e2b или выберите SANDBOX_PROVIDER=docker'
            ) from exc
        return Sandbox

    def probe(self) -> None:
        """Проверить наличие ключа и импортируемость SDK без сетевого вызова."""
        if not self._api_key:
            raise SandboxUnavailableError('SANDBOX_E2B_API_KEY не задан')
        self._sdk()

    def _read_state(self) -> dict[str, dict[str, str]]:
        """Прочитать state-файл; битый/отсутствующий файл — пустая карта."""
        try:
            raw = json.loads(self._state_file.read_text(encoding='utf-8'))
        except OSError, ValueError:
            _log.debug('state E2B-сессий отсутствует или повреждён; берётся пустая карта')
            return {}
        sessions = raw.get('sessions') if isinstance(raw, dict) else None
        if not isinstance(sessions, dict):
            return {}
        return {str(key): value for key, value in sessions.items() if isinstance(value, dict)}

    def _write_state(self, state: dict[str, dict[str, str]]) -> None:
        """Атомарно записать state-файл."""
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self._state_file.with_name(f'{self._state_file.name}.tmp')
        temp.write_text(json.dumps({'sessions': state}, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        temp.replace(self._state_file)

    def ensure(self, key: WorkspaceKey) -> E2BSandboxBackend:
        """Переподключиться к сохранённой песочнице или создать новую."""
        with self._lock:
            cached = self._sessions.get(key.conversation_hash)
            if cached is not None:
                return cached
            sdk = self._sdk()
            state = self._read_state()
            existing = state.get(key.conversation_hash, {}).get('sandbox_id')
            sandbox = None if not existing else self._connect(sdk, existing)
            if sandbox is None:
                sandbox = self._create(sdk)
                state[key.conversation_hash] = {
                    'sandbox_id': str(sandbox.sandbox_id),
                    'user_hash': key.user_hash,
                }
                self._write_state(state)
            try:
                sandbox.commands.run(f'mkdir -p -- {shlex.quote(self._workspace_dir)}', timeout=self._command_timeout)
            except Exception as exc:
                raise SandboxUnavailableError(f'E2B workspace init failed: {type(exc).__name__}') from exc
            backend = E2BSandboxBackend(
                sandbox=sandbox,
                workspace_dir=self._workspace_dir,
                command_timeout_sec=self._command_timeout,
                max_output_bytes=self._max_output,
            )
            self._sessions[key.conversation_hash] = backend
            _log.info('sandbox-workspace готов', extra={'provider': 'e2b', 'conversation_hash': key.conversation_hash})
            return backend

    def _connect(self, sdk: Any, sandbox_id: str) -> Any | None:
        """Переподключиться к сохранённой песочнице либо вернуть `None`."""
        kwargs: dict[str, Any] = {'timeout': self._timeout_sec}
        if _accepts_keyword(sdk.connect, 'api_key'):
            kwargs['api_key'] = self._api_key
        try:
            return sdk.connect(sandbox_id, **kwargs)
        except Exception as exc:  # noqa: BLE001 - истёкшая/удалённая песочница пересоздаётся
            _log.debug(
                'e2b: переподключение не удалось, песочница пересоздаётся',
                extra={'provider': 'e2b', 'error_type': type(exc).__name__},
            )
            return None

    def _create(self, sdk: Any) -> Any:
        """Создать песочницу с ключом явно и `lifecycle`, если сигнатура SDK его знает."""
        kwargs: dict[str, Any] = {'timeout': self._timeout_sec}
        if self._template:
            kwargs['template'] = self._template
        if _supports_lifecycle(sdk.create):
            kwargs['lifecycle'] = {'on_timeout': 'pause', 'auto_resume': True}
        if _accepts_keyword(sdk.create, 'api_key'):
            kwargs['api_key'] = self._api_key
        try:
            return sdk.create(**kwargs)
        except Exception as exc:
            raise SandboxUnavailableError(f'E2B sandbox create failed: {type(exc).__name__}') from exc

    def remove(self, key: WorkspaceKey) -> bool:
        """Удалить песочницу разговора и запись о ней."""
        with self._lock:
            self._sessions.pop(key.conversation_hash, None)
            state = self._read_state()
            entry = state.pop(key.conversation_hash, None)
            if entry is None:
                return False
            self._kill(entry.get('sandbox_id', ''))
            self._write_state(state)
            return True

    def remove_user(self, user_id: str) -> int:
        """Удалить песочницы владельца."""
        user_hash = WorkspaceKey('', user_id).user_hash
        if not user_hash:
            return 0
        with self._lock:
            state = self._read_state()
            targets = [hash_key for hash_key, entry in state.items() if entry.get('user_hash') == user_hash]
            for hash_key in targets:
                self._kill(str(state[hash_key].get('sandbox_id', '')))
                state.pop(hash_key, None)
                self._sessions.pop(hash_key, None)
            if targets:
                self._write_state(state)
            return len(targets)

    def prune(self) -> int:
        """Удалить все известные песочницы из state-файла."""
        with self._lock:
            state = self._read_state()
            for entry in state.values():
                self._kill(str(entry.get('sandbox_id', '')))
            self._sessions.clear()
            if state:
                self._write_state({})
            return len(state)

    def _kill(self, sandbox_id: str) -> None:
        """Best-effort kill песочницы."""
        if not sandbox_id:
            return
        try:
            sdk = self._sdk()
            kill_kwargs = {'api_key': self._api_key} if _accepts_keyword(sdk.kill, 'api_key') else {}
            sdk.kill(sandbox_id, **kill_kwargs)
        except Exception as exc:  # noqa: BLE001 - cleanup идемпотентен
            _log.warning(
                'не удалось удалить E2B песочницу', extra={'provider': 'e2b', 'error_type': type(exc).__name__}
            )
