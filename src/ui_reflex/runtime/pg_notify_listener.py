"""UI-слушатель LISTEN/NOTIFY: прямое соединение, подписка на HMAC-каналы и fan-out.

PostgreSQL не поддерживает `LISTEN *`, а эмиттер C5a пишет в per-user
HMAC-канал `sisyphus_u_<hmac>`. Процесс периодически перечисляет активные
`client_token` из `app.event_namespace.token_to_sid`, читает principal из
state manager (`BaseStateToken` → `PrincipalState`) и держит `LISTEN` только на
каналах активных пользователей; исчезнувшие каналы получают `UNLISTEN`.
Пробуждение — только сигнал: payload (`kind`, `entity_id`, ≤256 байт) не
меняет данные и не попадает в payload события, а каждый последующий тик
перепроверяет сессию и владельца. При недоступном DSN/соединении слушатель
деградирует и переподключается с backoff, оставляя polling fallback'ом.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import psycopg
from psycopg import sql
from reflex.istate.manager.memory import StateManagerMemory
from reflex_base.event import Event
from reflex_base.session import SessionToken
from reflex_base.state.token import BaseStateToken

from src.infrastructure.config.listen_notify import ListenNotifyConfig
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence.pg_notify import MAX_SIGNAL_BYTES, channel_for_user
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.wake_bus import WakeBus, get_wake_bus
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.research_state import ResearchTasksState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

__all__ = [
    'LISTEN_DSN_ENV',
    'WORKER_LOCK_DSN_ENV',
    'NotifySignal',
    'PgNotifyListener',
    'build_pg_notify_listener',
    'decode_notify_signal',
    'resolve_listen_dsn',
    'wake_event_names',
]

LISTEN_DSN_ENV = 'SISYPHUS_LISTEN_DSN'
WORKER_LOCK_DSN_ENV = 'SISYPHUS_WORKER_LOCK_DSN'

#: Пачка сигналов одной сессии склеивается, чтобы не будить состояние на каждый
#: `pg_notify` из батча дельт.
DEFAULT_DEBOUNCE_SECONDS = 0.075
#: В простое `notifies()` ждёт сокет с этим таймаутом: сам `NOTIFY` будит
#: `add_reader` сразу, а таймаут лишь ограничивает холостые пробуждения.
DEFAULT_NOTIFY_TIMEOUT_SECONDS = 1.0
DEFAULT_SUBSCRIPTION_REFRESH_SECONDS = 1.0
DEFAULT_RECONNECT_BASE_SECONDS = 1.0
DEFAULT_RECONNECT_MAX_SECONDS = 30.0

_KIND_RE = re.compile(r'^[a-z][a-z0-9_.]{0,31}$')
_ENTITY_RE = re.compile(r'^[\x21-\x7e]{1,128}$')

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class NotifySignal:
    """Декодированный короткий сигнал: только вид и идентификатор сущности."""

    kind: str
    entity_id: str | None = None
    seq: int | None = None


def resolve_listen_dsn(environ: Mapping[str, str] | None = None) -> str:
    """Вернуть прямой DSN слушателя: `SISYPHUS_LISTEN_DSN`, затем lock-DSN."""
    source = os.environ if environ is None else environ
    for name in (LISTEN_DSN_ENV, WORKER_LOCK_DSN_ENV):
        value = str(source.get(name, '') or '').strip()
        if value:
            return value
    return ''


def decode_notify_signal(payload: object) -> NotifySignal | None:  # noqa: PLR0911 - последовательная проверка границ
    """Разобрать payload `pg_notify`; недоверенный и слишком длинный — `None`."""
    if not isinstance(payload, str):
        return None
    try:
        encoded = payload.encode('utf-8')
    except UnicodeEncodeError:
        _log.debug('listen-notify: payload не закодирован', extra={'error_type': 'UnicodeEncodeError'})
        return None
    if not encoded or len(encoded) > MAX_SIGNAL_BYTES:
        return None
    try:
        data = json.loads(payload)
    except TypeError, ValueError:
        _log.debug('listen-notify: payload не разобран', extra={'error_type': 'invalid_json'})
        return None
    if not isinstance(data, dict):
        return None
    kind = data.get('kind')
    if not isinstance(kind, str) or not _KIND_RE.fullmatch(kind):
        return None
    entity_id = data.get('entity_id')
    if entity_id is not None and (not isinstance(entity_id, str) or not _ENTITY_RE.fullmatch(entity_id)):
        return None
    seq = data.get('seq')
    if seq is not None and (isinstance(seq, bool) or not isinstance(seq, int) or seq < 0):
        return None
    return NotifySignal(kind=kind, entity_id=entity_id, seq=seq)


def wake_event_names(kind: str) -> tuple[str, ...]:
    """Имена безопасных обработчиков пробуждения для вида сигнала.

    Для `run.*` событие не ставится: follower/watcher уже ждут `WakeBus`.
    `notification.created` обновляет колокольчик и открытый раздел; обработчики
    не получают payload и перепроверяют principal/секцию сами.
    """
    if kind != 'notification.created':
        return ()
    return tuple(
        f'{state_cls.get_full_name()}.on_notify_wake'
        for state_cls in (NotificationsState, GoalsState, ResearchTasksState, MemoryState)
    )


async def _connect_direct(dsn: str) -> Any:
    """Открыть прямое соединение для LISTEN/NOTIFY (не pool, не PgBouncer)."""
    return await psycopg.AsyncConnection.connect(
        dsn,
        autocommit=True,
        prepare_threshold=None,
    )


class PgNotifyListener:
    """Держать LISTEN на активных каналах и будить сессии по `NOTIFY`."""

    def __init__(  # noqa: PLR0913 - параметры таймингов инжектируются для тестов
        self,
        app: Any,
        *,
        config: ListenNotifyConfig,
        dsn: str | None = None,
        secret: str | None = None,
        wake_bus: WakeBus | None = None,
        connector: Callable[[str], Awaitable[Any]] | None = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        notify_timeout_seconds: float = DEFAULT_NOTIFY_TIMEOUT_SECONDS,
        subscription_refresh_seconds: float = DEFAULT_SUBSCRIPTION_REFRESH_SECONDS,
        reconnect_base_seconds: float = DEFAULT_RECONNECT_BASE_SECONDS,
        reconnect_max_seconds: float = DEFAULT_RECONNECT_MAX_SECONDS,
    ) -> None:
        """Запомнить приложение, конфиг и тайминги; соединение откроется в `run`.

        Явный `secret` перекрывает `config.resolved_secret()` — для тестов и
        замера деградации без зависимости от env стенда.
        """
        self._app = app
        self._config = config
        self._reconcile_seconds = float(config.reconcile_interval_seconds)
        self._secret = config.resolved_secret() if secret is None else str(secret).strip()
        self._dsn = resolve_listen_dsn() if dsn is None else str(dsn or '').strip()
        self._wake_bus = get_wake_bus() if wake_bus is None else wake_bus
        self._connector = connector or _connect_direct
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._notify_timeout = max(0.01, float(notify_timeout_seconds))
        self._subscription_refresh = max(0.05, float(subscription_refresh_seconds))
        self._reconnect_base = max(0.01, float(reconnect_base_seconds))
        self._reconnect_max = max(self._reconnect_base, float(reconnect_max_seconds))
        self._subscribed: set[str] = set()
        self._known_tokens: set[str] = set()
        self._token_channels: dict[str, str] = {}
        self._force_refresh = False
        self._connected = False

    async def run(self) -> None:
        """Обслуживать соединение до отмены; деградация не роняет UI."""
        if not self._config.enabled:
            notify_runtime.set_disabled()
            _log.debug('listen-notify: выключен конфигурацией')
            return
        if not self._secret:
            notify_runtime.set_degraded(self._reconcile_seconds, error_type='missing_secret')
            _log.warning('listen-notify: секрет подписи не задан', extra={'error_type': 'missing_secret'})
            return
        if not self._dsn:
            notify_runtime.set_degraded(self._reconcile_seconds, error_type='missing_dsn')
            _log.warning('listen-notify: DSN слушателя не задан', extra={'error_type': 'missing_dsn'})
            return

        backoff = self._reconnect_base
        try:
            while True:
                self._connected = False
                try:
                    await self._run_connection()
                except Exception as exc:  # noqa: BLE001 - любая ошибка соединения деградирует, а не роняет UI
                    was_connected = self._connected
                    if was_connected:
                        backoff = self._reconnect_base
                    notify_runtime.set_degraded(self._reconcile_seconds, error_type=type(exc).__name__)
                    self._clear_known_tokens()
                    _log.warning(
                        'listen-notify: слушатель деградировал, переподключение',
                        extra={'error_type': type(exc).__name__, 'retry_in_seconds': round(backoff, 3)},
                    )
                    await asyncio.sleep(backoff)
                    if not was_connected:
                        backoff = min(backoff * 2.0, self._reconnect_max)
        finally:
            notify_runtime.set_disabled()
            self._clear_known_tokens()
            _log.info('listen-notify: слушатель остановлен')

    async def _run_connection(self) -> None:
        """Открыть соединение, подписаться и читать уведомления до ошибки/отмены."""
        connection = await self._connector(self._dsn)
        self._connected = True
        try:
            await self._refresh_subscriptions(connection, force_refresh=True)
            notify_runtime.set_active(self._reconcile_seconds)
            _log.info('listen-notify: слушатель активен', extra={'channels': len(self._subscribed)})
            loop = asyncio.get_running_loop()
            last_reconcile = loop.time()
            while True:
                sync_requested = notify_runtime.consume_sync_request()
                if sync_requested or loop.time() - last_reconcile >= self._subscription_refresh:
                    await self._refresh_subscriptions(connection, force_refresh=sync_requested)
                    last_reconcile = loop.time()
                notifications = await self._collect_notifications(connection, sync_event=notify_runtime.sync_event())
                if notify_runtime.consume_sync_request():
                    # Смена principal/revocation должна пересчитать каналы до dispatch
                    # уже собранной пачки, а не оставить её на старом кэше.
                    await self._refresh_subscriptions(connection, force_refresh=True)
                    last_reconcile = loop.time()
                if notifications:
                    await self._dispatch(notifications)
        finally:
            self._subscribed.clear()
            await self._close(connection)

    async def _refresh_subscriptions(self, connection: Any, *, force_refresh: bool) -> None:
        """Вызвать сверку через переопределяемый хук с режимом сброса кэша."""
        self._force_refresh = force_refresh
        try:
            await self._reconcile_subscriptions(connection)
        finally:
            self._force_refresh = False

    async def _close(self, connection: Any) -> None:
        """Закрыть соединение, не маскируя исходную ошибку/отмену."""
        close = getattr(connection, 'close', None)
        if close is None:
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - закрытие не должно скрывать причину выхода
            _log.debug('listen-notify: соединение не закрыто', extra={'error_type': type(exc).__name__})

    async def _collect_notifications(
        self,
        connection: Any,
        *,
        sync_event: asyncio.Event | None = None,
    ) -> list[Any]:
        """Собрать пачку уведомлений и подождать debounce после первого.

        В простое сокет ждёт до `notify_timeout` (не дальше `subscription_refresh`),
        а `NOTIFY` и `sync_event` прерывают ожидание сразу. После первого сигнала
        окно debounce фиксируется, и поток `notifies()` закрывается по его
        границе; поток дочитывается до конца, чтобы не потерять остаток пакета.
        """
        batch: list[Any] = []
        loop = asyncio.get_running_loop()
        deadline: float | None = None
        idle_timeout = min(self._notify_timeout, self._subscription_refresh)
        while True:
            if deadline is None:
                timeout = idle_timeout
            else:
                timeout = deadline - loop.time()
                if timeout <= 0:
                    break
            stream = connection.notifies(timeout=timeout)
            try:
                notes, interrupted, deadline = await self._collect_from_stream(
                    stream,
                    timeout,
                    deadline,
                    sync_event,
                )
            finally:
                await self._close_stream(stream)
            batch.extend(notes)
            if interrupted or not notes:
                break
            if deadline is not None and loop.time() >= deadline:
                break
        return batch

    async def _collect_from_stream(
        self,
        stream: Any,
        wait_seconds: float,
        deadline: float | None,
        sync_event: asyncio.Event | None,
    ) -> tuple[list[Any], bool, float | None]:
        """Прочитать поток `notifies()` до его конца, debounce-границы или sync-сигнала."""
        notes: list[Any] = []
        iterator = stream.__aiter__()
        loop = asyncio.get_running_loop()
        while True:
            if deadline is None:
                note, sync_woke = await self._next_note(iterator, wait_seconds, sync_event)
                if sync_woke:
                    return notes, True, deadline
            else:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                note, _ = await self._next_note(iterator, remaining, None)
            if note is None:
                break
            notes.append(note)
            if deadline is None:
                deadline = loop.time() + self._debounce_seconds
        return notes, False, deadline

    async def _next_note(
        self,
        iterator: Any,
        wait_seconds: float,
        sync_event: asyncio.Event | None,
    ) -> tuple[Any | None, bool]:
        """Дождаться следующего уведомления или sync-сигнала.

        Returns:
            `(note, False)` для уведомления, `(None, False)` по концу потока или
            таймауту, `(None, True)` при пробуждении `sync_event`.
        """
        anext_task = asyncio.ensure_future(iterator.__anext__())
        sync_task: asyncio.Task[Any] | None = None
        waiters: set[asyncio.Task[Any]] = {anext_task}
        if sync_event is not None:
            sync_task = asyncio.ensure_future(sync_event.wait())
            waiters.add(sync_task)
        try:
            done, _ = await asyncio.wait(
                waiters,
                timeout=max(0.0, wait_seconds),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if anext_task in done:
                try:
                    return anext_task.result(), False
                except StopAsyncIteration:  # observability noqa L3: штатное завершение потока notifies
                    return None, False
            if sync_task is not None and sync_task in done:
                await self._cancel_task(anext_task)
                return None, True
            await self._cancel_task(anext_task)
            if sync_task is not None:
                await self._cancel_task(sync_task)
            return None, False
        finally:
            cancelled: asyncio.CancelledError | None = None
            for cleanup_task in (sync_task, anext_task):
                if cleanup_task is None or cleanup_task.done():
                    continue
                try:
                    await self._cancel_task(cleanup_task)
                except asyncio.CancelledError as exc:  # observability noqa L3: отмена cleanup не маскирует исход
                    cancelled = exc
            if cancelled is not None:
                raise cancelled

    async def _cancel_task(self, task: asyncio.Task[Any]) -> None:
        """Отменить дочернюю задачу, не глотая отмену текущей задачи."""
        if task.done():
            return
        current = asyncio.current_task()
        cancels_before = current.cancelling() if current is not None else 0
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:  # observability noqa L3: ожидаемая отмена дочерней задачи
            if current is not None and current.cancelling() != cancels_before:
                raise
        except StopAsyncIteration:  # observability noqa L3: поток notifies уже завершён
            return

    async def _close_stream(self, stream: Any) -> None:
        aclose = getattr(stream, 'aclose', None)
        if aclose is not None:
            await aclose()

    async def _dispatch(self, notifications: Sequence[Any]) -> None:
        """Разложить пачку по каналам и разбудить только совпавшие токены."""
        by_channel: dict[str, set[str]] = {}
        for note in notifications:
            channel = str(getattr(note, 'channel', '') or '')
            signal = decode_notify_signal(getattr(note, 'payload', None))
            if not channel or signal is None:
                _log.debug('listen-notify: сигнал отброшен', extra={'error_type': 'invalid_payload'})
                continue
            by_channel.setdefault(channel, set()).add(signal.kind)
        if not by_channel:
            return
        targets: dict[str, list[str]] = {}
        for token in self._active_tokens():
            channel = self._token_channels.get(token)
            if channel:
                targets.setdefault(channel, []).append(token)
        if not targets:
            return
        for channel, kinds in by_channel.items():
            matched = targets.get(channel)
            if not matched:
                continue
            events = tuple(sorted({name for kind in kinds for name in wake_event_names(kind)}))
            for token in matched:
                await self._fanout_token(token, events)

    async def _fanout_token(self, token: str, event_names: tuple[str, ...]) -> None:
        """Разбудить один токен: сигнал `WakeBus` и (при необходимости) событие."""
        try:
            self._wake_bus.signal(token)
            if event_names:
                await self._enqueue_events(token, event_names)
        except Exception as exc:  # noqa: BLE001 - сбой одного токена не роняет слушатель
            _log.warning('listen-notify: токен не пробуждён', extra={'error_type': type(exc).__name__})

    async def _enqueue_events(self, token: str, event_names: tuple[str, ...]) -> None:
        """Поставить безопасные события пробуждения состояния без payload."""
        try:
            processor = getattr(self._app, 'event_processor', None)
        except Exception:  # noqa: BLE001 - event processor может быть ещё не поднят
            return
        if processor is None:
            return
        for name in event_names:
            try:
                await processor.enqueue(token, Event(name=name), session_token=SessionToken.SYSTEM)
            except Exception as exc:  # noqa: BLE001 - сбой одного события не роняет слушатель
                _log.warning(
                    'listen-notify: событие пробуждения не поставлено',
                    extra={'error_type': type(exc).__name__},
                )

    async def _reconcile_subscriptions(self, connection: Any) -> None:
        """Синхронизировать `LISTEN`/`UNLISTEN` с активными пользователями."""
        tokens = self._active_tokens()
        token_set = set(tokens)
        stale = self._known_tokens - token_set
        if stale:
            for token in tuple(stale):
                self._wake_bus.clear(token)
        self._known_tokens = token_set
        await self._sync_channel_cache(tokens, token_set, stale)
        await self._apply_listen_state(connection, set(self._token_channels.values()))

    async def _sync_channel_cache(
        self,
        tokens: Sequence[str],
        token_set: set[str],
        stale: set[str],
    ) -> None:
        """Обновить кэш `token -> channel`: новые токены и сброс при `request_sync`."""
        previous_channels = dict(self._token_channels)
        if self._force_refresh:
            self._token_channels.clear()
        else:
            for token in tuple(self._token_channels):
                if token not in token_set:
                    self._token_channels.pop(token, None)
        new_tokens = [token for token in tokens if token not in self._token_channels]
        if new_tokens:
            self._token_channels.update(await self._channels_for_tokens(new_tokens))
        for token, previous in previous_channels.items():
            if token in stale:
                continue
            if self._token_channels.get(token) == previous:
                continue
            self._wake_bus.clear(token)

    async def _apply_listen_state(self, connection: Any, desired: set[str]) -> None:
        """Привести `LISTEN`/`UNLISTEN` соединения к множеству нужных каналов."""
        for channel in sorted(self._subscribed - desired):
            await connection.execute(sql.SQL('UNLISTEN {}').format(sql.Identifier(channel)))
            self._subscribed.discard(channel)
        for channel in sorted(desired - self._subscribed):
            await connection.execute(sql.SQL('LISTEN {}').format(sql.Identifier(channel)))
            self._subscribed.add(channel)

    async def _channels_for_tokens(self, tokens: Sequence[str]) -> dict[str, str]:
        """Сопоставить client token с HMAC-каналами их principal."""
        result: dict[str, str] = {}
        for token in tokens:
            try:
                user_id = await self._token_user_id(token)
            except Exception as exc:  # noqa: BLE001 - один сломанный токен не блокирует остальных
                _log.debug('listen-notify: principal не прочитан', extra={'error_type': type(exc).__name__})
                continue
            if not user_id:
                continue
            try:
                result[token] = channel_for_user(user_id, self._secret)
            except ValueError:
                _log.debug('listen-notify: канал не построен', extra={'error_type': 'ValueError'})
                continue
        return result

    async def _token_user_id(self, token: str) -> str:
        """Прочитать `user_id` из `PrincipalState` состояния этого client token."""
        state_manager = self._app.state_manager
        if state_manager is None:
            return ''
        token_obj = BaseStateToken(ident=token, cls=PrincipalState)
        if isinstance(state_manager, StateManagerMemory) and token_obj.cache_key not in state_manager.states:
            # Не создаём пустое Reflex-состояние для токена, которого ещё нет в state manager.
            return ''
        state = state_manager.get_state(token_obj)
        if inspect.isawaitable(state):
            state = await state
        principal = state
        if not isinstance(state, PrincipalState) and hasattr(state, 'get_substate'):
            try:
                principal = state.get_substate(PrincipalState._get_substate_path())
            except Exception:  # noqa: BLE001 - fake/частичное дерево: пробуем сам объект
                principal = state
        return str(getattr(principal, 'user_id', '') or '').strip()

    def _active_tokens(self) -> tuple[str, ...]:
        """Список подключённых `client_token` из event namespace (без PII)."""
        try:
            namespace = getattr(self._app, 'event_namespace', None)
        except Exception as exc:  # noqa: BLE001 - ранний старт/тесты без namespace
            _log.debug('listen-notify: namespace недоступен', extra={'error_type': type(exc).__name__})
            return ()
        if namespace is None:
            return ()
        mapping = getattr(namespace, 'token_to_sid', None)
        if mapping is None:
            return ()
        try:
            if callable(mapping):
                mapping = mapping()
            return tuple(str(token) for token in mapping)
        except Exception as exc:  # noqa: BLE001 - сбой перечисления не роняет слушатель
            _log.debug('listen-notify: токены не перечислены', extra={'error_type': type(exc).__name__})
            return ()

    def _clear_known_tokens(self) -> None:
        for token in tuple(self._known_tokens):
            self._wake_bus.clear(token)
        self._known_tokens.clear()
        self._token_channels.clear()


def build_pg_notify_listener(
    app: Any,
    *,
    config: ListenNotifyConfig | None = None,
    **kwargs: Any,
) -> PgNotifyListener | None:
    """Собрать слушатель, если LISTEN/NOTIFY включён; выключенный флаг — no-op."""
    resolved = config if config is not None else ListenNotifyConfig.load()
    if not resolved.enabled:
        notify_runtime.set_disabled()
        return None
    return PgNotifyListener(app, config=resolved, **kwargs)
