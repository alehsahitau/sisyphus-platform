"""Интеграция UI-слушателя LISTEN/NOTIFY с живым PostgreSQL.

Проверяет прямой `LISTEN` на HMAC-канал пользователя: `pg_notify` доставляется
только после `COMMIT`, откат ничего не присылает. Без `SISYPHUS_TEST_DATABASE_URL`
тест пропускается общим integration-контрактом.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg

from src.infrastructure.config.listen_notify import ListenNotifyConfig
from src.infrastructure.persistence.pg_notify import channel_for_user, encode_signal
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.runtime.pg_notify_listener import PgNotifyListener
from src.ui_reflex.runtime.wake_bus import WakeBus

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class _StateManager:
    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    async def get_state(self, token: Any) -> Any:
        del token
        return SimpleNamespace(user_id=self._user_id)


class _Processor:
    async def enqueue(self, token: str, event: Any, *, session_token: Any = None) -> None:
        del token, event, session_token


async def _wait_until(predicate: Callable[[], bool], *, wait_limit: float = 5.0) -> None:
    deadline = time.monotonic() + wait_limit
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError('условие не выполнено за отведённое время')


def test_listener_receives_notify_after_commit_and_not_after_rollback(
    test_dsn: str,
    selector_run: Callable[[Awaitable[Any]], Any],
) -> None:
    """Прямое соединение слушает HMAC-канал: commit доставляет сигнал, rollback — нет."""
    suffix = uuid4().hex[:10]
    user_id = f'it-{suffix}-listener-user'
    token = f'it-{suffix}-client-token'
    secret = 'it-listen-secret'  # noqa: S105 - тестовый секрет канала
    channel = channel_for_user(user_id, secret)
    config = ListenNotifyConfig(enabled=True, reconcile_interval_seconds=12.0, secret=secret)

    async def _scenario() -> tuple[bool, bool]:
        notify_runtime.reset()
        bus = WakeBus()
        app = SimpleNamespace(
            event_namespace=SimpleNamespace(token_to_sid={token: f'it-{suffix}-sid'}),
            state_manager=_StateManager(user_id),
            event_processor=_Processor(),
        )
        listener = PgNotifyListener(
            app,
            config=config,
            dsn=test_dsn,
            wake_bus=bus,
            notify_timeout_seconds=0.05,
            subscription_refresh_seconds=0.05,
            debounce_seconds=0.02,
        )
        task = asyncio.create_task(listener.run())
        emitter = await psycopg.AsyncConnection.connect(test_dsn, autocommit=False)
        try:
            await _wait_until(notify_runtime.is_active)
            committed_waiter = asyncio.create_task(bus.wait(token, 3.0))
            async with emitter.cursor() as cursor:
                await cursor.execute(
                    'SELECT pg_notify(%s, %s)',
                    (channel, encode_signal('run.status', entity_id='run-commit')),
                )
            await emitter.commit()
            committed = await committed_waiter

            rolled_waiter = asyncio.create_task(bus.wait(token, 0.4))
            async with emitter.cursor() as cursor:
                await cursor.execute(
                    'SELECT pg_notify(%s, %s)',
                    (channel, encode_signal('run.status', entity_id='run-rollback')),
                )
            await emitter.rollback()
            rolled_back = await rolled_waiter
            return committed, rolled_back
        finally:
            await emitter.close()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            notify_runtime.reset()

    committed, rolled_back = selector_run(_scenario())

    assert committed is True
    assert rolled_back is False
