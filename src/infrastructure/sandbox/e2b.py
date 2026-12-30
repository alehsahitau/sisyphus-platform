"""Опциональный E2B-провайдер материализованного workspace.

Пакет `e2b` не входит в runtime-зависимости: адаптер импортирует его лениво и
проваливается в graceful degradation вне production, если SDK/ключ недоступны.
Сессии разговоров хранятся в локальном JSON-файле по хешам id с TTL и флагом
`network_off`; сырые идентификаторы в состояние и логи не попадают.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import posixpath
import shlex
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text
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

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_log = get_logger(__name__)

__all__ = ['E2BSandboxBackend', 'E2BWorkspaceProvider']

_DEFAULT_MAX_FILE_BYTES = 10_485_760
_DEFAULT_TTL_SEC = 3600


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


def _parse_optional_int(value: Any) -> int | None:
    """Разобрать опциональную положительную целую метку времени из JSON-состояния."""
    if value is None or value == '' or isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except ValueError:
        return None
    return parsed if parsed > 0 else None


class E2BSandboxBackend(BaseSandbox):
    """`BaseSandbox` поверх sync-клиента E2B `Sandbox`."""

    def __init__(
        self,
        *,
        sandbox: Any,
        workspace_dir: str,
        command_timeout_sec: int,
        max_output_bytes: int,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
        expires_at: int | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Обернуть готовый E2B sandbox-объект."""
        self._sandbox = sandbox
        self._workspace_dir = workspace_dir
        self._timeout = command_timeout_sec
        self._max_output = max_output_bytes
        self._max_file_bytes = max_file_bytes
        self._expires_at = expires_at
        self._clock = clock or time.time

    @property
    def id(self) -> str:
        """Идентификатор E2B-песочницы."""
        return str(getattr(self._sandbox, 'sandbox_id', '') or 'e2b')

    @property
    def is_expired(self) -> bool:
        """Проверить, истёк ли TTL привязанной песочницы."""
        return self._expires_at is not None and self._clock() >= self._expires_at

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """Выполнить команду в workspace-каталоге песочницы с ограничением времени."""
        if self.is_expired:
            return ExecuteResponse(
                output='Sandbox workspace истёк по TTL и недоступен для выполнения команд.',
                exit_code=1,
                truncated=False,
            )
        effective = min(timeout, self._timeout) if timeout is not None and timeout > 0 else self._timeout
        wrapped = f'cd {shlex.quote(self._workspace_dir)} && {{ {command}\n}}'
        try:
            result = self._sandbox.commands.run(wrapped, timeout=effective)
        except Exception as exc:  # noqa: BLE001 - ошибка провайдера должна вернуться модели без секретов
            detail = mask_text(f'{type(exc).__name__}: {exc}')[:300]
            return ExecuteResponse(output=f'E2B execute failed: {detail}', exit_code=1)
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
        """Записать файлы строго в `workspace_dir` (или `/tmp/.deepagents_edit_*`) с проверкой размера."""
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
            try:
                parent = posixpath.dirname(normalized) or self._workspace_dir
                self._sandbox.commands.run(f'mkdir -p -- {shlex.quote(parent)}', timeout=self._timeout)
                self._sandbox.files.write(normalized, content)
                responses.append(FileUploadResponse(path=path))
            except Exception as exc:  # noqa: BLE001 - частичный успех батча
                detail = mask_text(f'{type(exc).__name__}: {exc}')[:300]
                responses.append(FileUploadResponse(path=path, error=detail))
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Прочитать файлы строго из `workspace_dir` E2B-песочницы с проверкой размера."""
        responses: list[FileDownloadResponse] = []
        for path in paths:
            normalized = normalize_workspace_path(path, self._workspace_dir)
            if normalized is None:
                responses.append(FileDownloadResponse(path=path, error='invalid_path'))
                continue
            if self.is_expired:
                responses.append(FileDownloadResponse(path=path, error='workspace_expired'))
                continue
            try:
                raw = self._sandbox.files.read(normalized)
                content = raw if isinstance(raw, bytes) else str(raw).encode('utf-8')
                if len(content) > self._max_file_bytes:
                    responses.append(FileDownloadResponse(path=path, error='file_too_large'))
                else:
                    responses.append(FileDownloadResponse(path=path, content=content))
            except Exception as exc:  # noqa: BLE001 - частичный успех батча
                detail = mask_text(f'{type(exc).__name__}: {exc}')[:300]
                responses.append(FileDownloadResponse(path=path, error=detail))
        return responses


@dataclass(frozen=True, slots=True)
class _E2BSession:
    """Кэшированная E2B-сессия с привязкой к владельцу и TTL."""

    backend: E2BSandboxBackend
    user_hash: str
    expires_at: int


class E2BWorkspaceProvider:
    """Постоянные E2B-песочницы, привязанные к разговору через state-файл с TTL и квотами."""

    def __init__(  # noqa: PLR0913 - явные параметры конфигурации провайдера
        self,
        *,
        api_key: str,
        template: str,
        timeout_sec: int,
        workspace_dir: str,
        command_timeout_sec: int,
        max_output_bytes: int,
        state_file: Path,
        workspace_ttl_sec: int = _DEFAULT_TTL_SEC,
        max_workspaces_per_user: int = 5,
        max_total_workspaces: int = 50,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
        sdk_factory: Callable[[], Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """Создать провайдер."""
        self._api_key = api_key
        self._template = template
        self._timeout_sec = timeout_sec
        self._workspace_dir = workspace_dir
        self._command_timeout = command_timeout_sec
        self._max_output = max_output_bytes
        self._state_file = state_file
        self._workspace_ttl_sec = workspace_ttl_sec
        self._max_workspaces_per_user = max_workspaces_per_user
        self._max_total_workspaces = max_total_workspaces
        self._max_file_bytes = max_file_bytes
        self._sdk_factory = sdk_factory
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._sessions: dict[str, _E2BSession] = {}

    @property
    def name(self) -> str:
        """Имя провайдера."""
        return 'e2b'

    def _sdk(self) -> Any:
        """Лениво импортировать E2B SDK или использовать тестовую фабрику."""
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

    def _read_state(self) -> dict[str, dict[str, Any]]:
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

    def _write_state(self, state: dict[str, dict[str, Any]]) -> None:
        """Атомарно записать state-файл."""
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self._state_file.with_name(f'{self._state_file.name}.tmp')
        temp.write_text(json.dumps({'sessions': state}, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        temp.replace(self._state_file)

    def _attach_from_state(
        self,
        sdk: Any,
        state: dict[str, dict[str, Any]],
        key: WorkspaceKey,
        now: float,
    ) -> tuple[Any | None, int | None]:
        """Проверить владельца, network-off и TTL сохранённой E2B-записи и переподключиться."""
        entry = state.get(key.conversation_hash)
        if entry is None:
            return None, None
        entry_user_hash = str(entry.get('user_hash') or '')
        if entry_user_hash != key.user_hash:
            raise SandboxOwnershipError('sandbox workspace принадлежит другому владельцу')
        if entry.get('network_off') is not True:
            raise SandboxPolicyError('сохранённая E2B-сессия не подтверждает network-off')
        existing_expires = _parse_optional_int(entry.get('expires_at'))
        if existing_expires is None:
            raise SandboxPolicyError('сохранённая E2B-сессия не содержит валидного TTL (expires_at)')
        if now >= existing_expires:
            self._kill(str(entry.get('sandbox_id') or ''))
            state.pop(key.conversation_hash, None)
            self._write_state(state)
            return None, None
        existing_id = str(entry.get('sandbox_id') or '')
        if not existing_id:
            return None, None
        sandbox = self._connect(sdk, existing_id)
        if sandbox is None:
            raise SandboxUnavailableError(
                'не удалось переподключиться к активной E2B-песочнице; запись сохранена для повторной попытки или очистки'
            )
        return sandbox, existing_expires

    def ensure(self, key: WorkspaceKey) -> E2BSandboxBackend:
        """Переподключиться к проверенной песочнице или создать новую с TTL, network-off и квотами."""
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

            sdk = self._sdk()
            state = self._read_state()
            sandbox, existing_expires = self._attach_from_state(sdk, state, key, now)
            expires_at = existing_expires if existing_expires is not None else int(now) + self._workspace_ttl_sec

            if sandbox is None:
                state, _reaped, _reap_errors = self._reap_expired_state(state, now)
                self._check_quotas(state, key)
                sandbox = self._create(sdk)
                created_at = int(now)
                expires_at = created_at + self._workspace_ttl_sec
                state[key.conversation_hash] = {
                    'sandbox_id': str(sandbox.sandbox_id),
                    'user_hash': key.user_hash,
                    'created_at': created_at,
                    'expires_at': expires_at,
                    'network_off': True,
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
                max_file_bytes=self._max_file_bytes,
                expires_at=expires_at,
                clock=self._clock,
            )
            self._sessions[key.conversation_hash] = _E2BSession(
                backend=backend,
                user_hash=key.user_hash,
                expires_at=expires_at,
            )
            _log.info('sandbox-workspace готов', extra={'provider': 'e2b', 'conversation_hash': key.conversation_hash})
            return backend

    def _check_quotas(self, state: dict[str, dict[str, Any]], key: WorkspaceKey) -> None:
        """Проверить глобальную и пользовательскую квоты перед созданием новой E2B-песочницы."""
        active_other = [h for h in state if h != key.conversation_hash]
        if len(active_other) >= self._max_total_workspaces:
            raise SandboxQuotaExceededError(
                f'превышена глобальная квота sandbox workspace ({self._max_total_workspaces})'
            )
        if not key.user_hash:
            return
        user_count = sum(1 for h in active_other if str(state[h].get('user_hash') or '') == key.user_hash)
        if user_count >= self._max_workspaces_per_user:
            raise SandboxQuotaExceededError(
                f'превышена квота sandbox workspace пользователя ({self._max_workspaces_per_user})'
            )

    def _reap_expired_state(
        self, state: dict[str, dict[str, Any]], now: float
    ) -> tuple[dict[str, dict[str, Any]], int, list[str]]:
        """Удалить просроченные и legacy-без-TTL записи; при ошибке kill запись сохраняется."""
        expired_keys = [
            conv_hash
            for conv_hash, entry in state.items()
            if (exp := _parse_optional_int(entry.get('expires_at'))) is None or now >= exp
        ]
        removed = 0
        errors: list[str] = []
        for conv_hash in expired_keys:
            sid = str(state[conv_hash].get('sandbox_id') or '')
            try:
                self._kill(sid)
            except SandboxUnavailableError as exc:
                errors.append(f'{conv_hash}: {exc}')
                continue
            state.pop(conv_hash, None)
            self._sessions.pop(conv_hash, None)
            removed += 1
        if removed:
            self._write_state(state)
        return state, removed, errors

    def _connect(self, sdk: Any, sandbox_id: str) -> Any | None:
        """Переподключиться к сохранённой песочнице либо вернуть `None`; проверить network-off."""
        kwargs: dict[str, Any] = {'timeout': self._timeout_sec}
        if _accepts_keyword(sdk.connect, 'api_key'):
            kwargs['api_key'] = self._api_key
        try:
            sandbox = sdk.connect(sandbox_id, **kwargs)
        except Exception as exc:  # noqa: BLE001 - граница SDK, ошибка не доказывает удаление песочницы
            _log.debug(
                'e2b: переподключение не удалось, идентификатор сохранён',
                extra={'provider': 'e2b', 'error_type': type(exc).__name__},
            )
            return None
        if getattr(sandbox, 'allow_internet_access', False) is True:
            raise SandboxPolicyError('подключённая E2B-песочница имеет включённый доступ в сеть')
        return sandbox

    def _create(self, sdk: Any) -> Any:
        """Создать песочницу с обязательным `allow_internet_access=False` (fail-closed)."""
        if not _accepts_keyword(sdk.create, 'allow_internet_access'):
            raise SandboxPolicyError(
                'E2B SDK не поддерживает детерминированное отключение сети (allow_internet_access=False)'
            )
        kwargs: dict[str, Any] = {'timeout': self._timeout_sec, 'allow_internet_access': False}
        if self._template:
            kwargs['template'] = self._template
        if _supports_lifecycle(sdk.create):
            kwargs['lifecycle'] = {'on_timeout': 'pause', 'auto_resume': True}
        if _accepts_keyword(sdk.create, 'api_key'):
            kwargs['api_key'] = self._api_key
        try:
            return sdk.create(**kwargs)
        except SandboxUnavailableError:
            raise
        except Exception as exc:
            raise SandboxUnavailableError(f'E2B sandbox create failed: {type(exc).__name__}') from exc

    def _remove_unlocked(self, key: WorkspaceKey) -> bool:
        state = self._read_state()
        entry = state.get(key.conversation_hash)
        if entry is None:
            self._sessions.pop(key.conversation_hash, None)
            return False
        self._kill(str(entry.get('sandbox_id') or ''))
        state.pop(key.conversation_hash, None)
        self._sessions.pop(key.conversation_hash, None)
        self._write_state(state)
        return True

    def remove(self, key: WorkspaceKey) -> bool:
        """Удалить песочницу разговора и запись о ней (при сбое kill запись сохраняется)."""
        with self._lock:
            return self._remove_unlocked(key)

    def remove_user(self, user_id: str) -> int:
        """Удалить песочницы владельца; при сбое kill запись сохраняется и бросается ошибка."""
        user_hash = WorkspaceKey('', user_id).user_hash
        if not user_hash:
            return 0
        with self._lock:
            state = self._read_state()
            targets = [hash_key for hash_key, entry in state.items() if entry.get('user_hash') == user_hash]
            removed = 0
            failures: list[str] = []
            for hash_key in targets:
                sid = str(state[hash_key].get('sandbox_id') or '')
                try:
                    self._kill(sid)
                except SandboxUnavailableError as exc:
                    failures.append(f'{hash_key}: {exc}')
                    continue
                state.pop(hash_key, None)
                self._sessions.pop(hash_key, None)
                removed += 1
            if removed:
                self._write_state(state)
            if failures:
                raise SandboxUnavailableError(f'неполная очистка E2B workspace пользователя: {"; ".join(failures[:5])}')
            return removed

    def list_workspaces(self, *, now: float | None = None) -> tuple[WorkspaceInventoryItem, ...]:
        """Вернуть read-only список сохранённых E2B workspace без сырых ID."""
        effective_now = self._clock() if now is None else now
        with self._lock:
            state = self._read_state()
            items: list[WorkspaceInventoryItem] = []
            for conv_hash, entry in sorted(state.items()):
                created_at = _parse_optional_int(entry.get('created_at'))
                expires_at = _parse_optional_int(entry.get('expires_at'))
                items.append(
                    WorkspaceInventoryItem(
                        name=str(entry.get('sandbox_id') or conv_hash),
                        provider='e2b',
                        conversation_hash=conv_hash,
                        user_hash=str(entry.get('user_hash') or ''),
                        running=conv_hash in self._sessions,
                        created_at=created_at,
                        expires_at=expires_at,
                        expired=expires_at is None or effective_now >= expires_at,
                    )
                )
            return tuple(items)

    def reap_expired(self, *, now: float | None = None) -> CleanupReport:
        """Удалить истёкшие (и legacy без TTL) записи E2B без затрагивания активных."""
        effective_now = self._clock() if now is None else now
        with self._lock:
            state = self._read_state()
            remaining, removed, errors = self._reap_expired_state(state, effective_now)
            return CleanupReport(
                provider='e2b',
                removed_containers=removed,
                removed_volumes=0,
                active_remaining=len(remaining),
                errors=tuple(errors),
            )

    def prune(self) -> int:
        """Удалить все известные песочницы из state-файла; при сбое kill запись сохраняется."""
        with self._lock:
            state = self._read_state()
            removed = 0
            failures: list[str] = []
            for conv_hash in list(state):
                sid = str(state[conv_hash].get('sandbox_id') or '')
                try:
                    self._kill(sid)
                except SandboxUnavailableError as exc:
                    failures.append(f'{conv_hash}: {exc}')
                    continue
                state.pop(conv_hash, None)
                self._sessions.pop(conv_hash, None)
                removed += 1
            if removed:
                self._write_state(state)
            if failures:
                raise SandboxUnavailableError(f'ошибки prune E2B sandbox: {"; ".join(failures[:5])}')
            return removed

    def _kill(self, sandbox_id: str) -> None:
        """Завершить E2B-песочницу; при ошибке бросить `SandboxUnavailableError` (fail-closed)."""
        if not sandbox_id:
            return
        try:
            sdk = self._sdk()
            kill_kwargs = {'api_key': self._api_key} if _accepts_keyword(sdk.kill, 'api_key') else {}
            sdk.kill(sandbox_id, **kill_kwargs)
        except SandboxUnavailableError:
            raise
        except Exception as exc:
            _log.warning(
                'не удалось удалить E2B песочницу', extra={'provider': 'e2b', 'error_type': type(exc).__name__}
            )
            raise SandboxUnavailableError(f'E2B kill failed: {type(exc).__name__}') from exc
