"""Общий ASGI-лимит тела запроса с таблицей политик по пути и методу.

Граница проверяет заявленный `Content-Length` до вызова приложения, а фактический
поток — на каждом `http.request`. Для маленьких JSON-границ (`/auth/*`) тело
читается заранее, чтобы широкий `except` обработчика не превратил превышение в
пустой ввод; потоки загрузки и записи читаются транзитом. Превышение до начала
ответа даёт `413 payload_too_large`, после начала ответа ошибка
пробрасывается серверу, чтобы он оборвал соединение.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = [
    'BodyLimitMiddleware',
    'BodyLimitPolicy',
    'PayloadTooLargeError',
    'content_length',
    'read_request_body_limited',
]

_log = get_logger(__name__)

type BodyLimitMode = Literal['pre_read', 'stream']


class PayloadTooLargeError(Exception):
    """Внутренний сигнал: поток превысил лимит."""

    def __init__(self, *, stage: str = 'stream', size: int = 0) -> None:
        """Запомнить стадию и фактический размер для лога границы."""
        super().__init__('payload_too_large')
        self.stage = stage
        self.size = size


def content_length(scope: Scope, *, log: Any, event: str) -> int | None:
    """Прочитать числовой `Content-Length`; нечисловой не инцидент."""
    for name, value in scope.get('headers', []):
        if name.lower() == b'content-length':
            try:
                return int(value)
            except ValueError:
                log.debug(
                    event,
                    extra={'stage': 'content_length', 'error_type': 'ValueError'},
                )
                return None
    return None


def _module_log() -> Any:
    """Вернуть модульный логгер на момент запроса (подменяется тестами)."""
    return _log


def _matches_prefix(path: str, prefix: str) -> bool:
    """Совпасть с путём-границей без захвата соседних префиксов (`/auth` ≠ `/author`)."""
    normalized = prefix.rstrip('/')
    if not normalized:
        return path.startswith('/')
    return path == normalized or path.startswith(f'{normalized}/')


def _matches_suffix(path: str, suffix: str) -> bool:
    """Совпасть с хвостом пути (например, смонтированный `/_upload`)."""
    normalized = suffix.rstrip('/')
    return bool(normalized) and path.rstrip('/').endswith(normalized)


@dataclass(frozen=True, slots=True)
class BodyLimitPolicy:
    """Политика одной границы: путь/метод, режим, лимит и формат логов."""

    max_bytes: int
    warning_event: str
    invalid_length_event: str
    methods: frozenset[str] | None = None
    path_prefixes: tuple[str, ...] = ()
    path_suffixes: tuple[str, ...] = ()
    mode: BodyLimitMode = 'stream'
    code: str = 'payload_too_large'
    include_max_bytes: bool = False
    log: Callable[[], Any] = _module_log

    def matches(self, scope: Scope) -> bool:
        """Применима ли политика к scope: HTTP, метод и путь."""
        if scope.get('type') != 'http':
            return False
        if self.methods is not None:
            method = str(scope.get('method', '') or '').upper()
            if method not in self.methods:
                return False
        path = str(scope.get('path', '') or '')
        if self.path_prefixes and not any(_matches_prefix(path, prefix) for prefix in self.path_prefixes):
            return False
        return not self.path_suffixes or any(_matches_suffix(path, suffix) for suffix in self.path_suffixes)


class BodyLimitMiddleware:
    """Отклонять HTTP-тело больше лимита выбранной политики до чтения обработчиком."""

    def __init__(self, app: ASGIApp, *, policies: Sequence[BodyLimitPolicy]) -> None:
        """Сохранить приложение и упорядоченную таблицу политик."""
        self._app = app
        self._policies = tuple(policies)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Выбрать политику по scope и ограничить тело выбранным режимом."""
        if scope['type'] != 'http':
            await self._app(scope, receive, send)
            return
        policy = next((item for item in self._policies if item.matches(scope)), None)
        if policy is None:
            await self._app(scope, receive, send)
            return
        max_bytes = max(1, policy.max_bytes)
        log = policy.log()
        declared = content_length(scope, log=log, event=policy.invalid_length_event)
        if declared is not None and declared > max_bytes:
            log.warning(policy.warning_event, extra=self._log_extra(policy, stage='content_length', size=declared))
            await self._reject(scope, receive, send, policy, max_bytes)
            return
        if policy.mode == 'pre_read':
            await self._pre_read(scope, receive, send, policy, max_bytes, log)
            return
        await self._stream(scope, receive, send, policy, max_bytes, log)

    async def _pre_read(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        policy: BodyLimitPolicy,
        max_bytes: int,
        log: Any,
    ) -> None:
        """Прочитать тело до приложения и отдать его одним сообщением."""
        body = bytearray()
        while True:
            message = await receive()
            if message['type'] != 'http.request':
                await self._app(scope, _single_message(message), send)
                return
            body.extend(message.get('body', b''))
            if len(body) > max_bytes:
                log.warning(
                    policy.warning_event,
                    extra=self._log_extra(policy, stage='stream', size=len(body), response_started=False),
                )
                await self._reject(scope, receive, send, policy, max_bytes)
                return
            if not message.get('more_body', False):
                break
        body_bytes = bytes(body)
        replayed = False

        async def replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {'type': 'http.request', 'body': body_bytes, 'more_body': False}
            return await receive()

        await self._app(scope, replay_receive, send)

    async def _stream(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        policy: BodyLimitPolicy,
        max_bytes: int,
        log: Any,
    ) -> None:
        """Пропустить поток к приложению, считая фактические байты."""
        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message['type'] == 'http.request':
                received += len(message.get('body', b''))
                if received > max_bytes:
                    raise PayloadTooLargeError(stage='stream', size=received)
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message['type'] == 'http.response.start':
                response_started = True
            await send(message)

        try:
            await self._app(scope, limited_receive, tracked_send)
        except PayloadTooLargeError as exc:
            log.warning(
                policy.warning_event,
                extra=self._log_extra(
                    policy,
                    stage=exc.stage,
                    size=exc.size or received,
                    response_started=response_started,
                ),
            )
            if response_started:
                # 413 поверх начатого ответа невозможен: пробрасываем ошибку серверу,
                # чтобы он оборвал соединение, а не оставил поток висеть.
                raise
            await self._reject(scope, receive, send, policy, max_bytes)

    def _log_extra(
        self,
        policy: BodyLimitPolicy,
        *,
        stage: str,
        size: int,
        response_started: bool | None = None,
    ) -> dict[str, object]:
        """Собрать поля лога отказа с машинным кодом и стадией."""
        extra: dict[str, object] = {'code': policy.code, 'stage': stage, 'size_bytes': size}
        if policy.include_max_bytes:
            extra['max_bytes'] = max(1, policy.max_bytes)
        if response_started is not None:
            extra['response_started'] = response_started
        return extra

    async def _reject(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        policy: BodyLimitPolicy,
        max_bytes: int,
    ) -> None:
        """Вернуть 413 через общий JSON-хелпер с `Connection: close`."""
        from src.ui_reflex.auth.http import localized_error_response  # noqa: PLC0415 - разрыв цикла импорта runtime → auth

        params: dict[str, object] | None = {'max_bytes': max_bytes} if policy.include_max_bytes else None
        response = localized_error_response(
            scope,
            413,
            policy.code,
            params=params,
            connection_close=True,
        )
        await response(scope, receive, send)


def _single_message(message: Message) -> Callable[[], Awaitable[Message]]:
    """Отдать приложению уже полученное не-body сообщение один раз."""
    delivered = False

    async def _receive() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return message
        return {'type': 'http.disconnect'}

    return _receive


async def read_request_body_limited(
    request: Any,
    *,
    max_bytes: int,
    log: Any | None = None,
    invalid_length_event: str = 'Content-Length не число',
) -> bytes:
    """Прочитать тело запроса с потоковым пределом для роутовых границ.

    Raises:
        PayloadTooLargeError: Заявленный или фактический размер больше `max_bytes`.
    """
    scope: Scope = request.scope
    active_log = log or _log
    declared = content_length(scope, log=active_log, event=invalid_length_event)
    if declared is not None and declared > max_bytes:
        raise PayloadTooLargeError(stage='content_length', size=declared)
    chunks: list[bytes] = []
    total = 0
    stream: AsyncIterator[bytes] = request.stream()
    async for chunk in stream:
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(stage='stream', size=total)
        chunks.append(chunk)
    return b''.join(chunks)
