"""Локальный in-process Phoenix для autostart-режима (только dev-стенд)."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
from typing import Any

from src.agent_core.agent_tracing.collector import CollectorHealth, check_collector
from src.agent_core.agent_tracing.errors import TracingNotInstalledError
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

#: Локально поднятая сессия Phoenix; хранится, чтобы не запускать её дважды.
_LOCAL_SESSION: Any = None


async def launch_local_collector(config: Any) -> CollectorHealth:
    """Поднять локальный in-process Phoenix и дождаться готовности.

    Raises:
        TracingNotInstalledError: Если не установлен пакет `arize-phoenix`.
    """
    global _LOCAL_SESSION  # noqa: PLW0603 - сессия одна на процесс

    if _LOCAL_SESSION is None:
        try:
            px: Any = importlib.import_module('phoenix')
        except ImportError as exc:
            raise TracingNotInstalledError('arize-phoenix', 'локального запуска коллектора') from exc
        os.environ.setdefault(config.port_env_var, str(config.autostart_port))
        _LOCAL_SESSION = await asyncio.to_thread(px.launch_app)
        _log.info(
            'локальный Phoenix запущен',
            extra={'url': getattr(_LOCAL_SESSION, 'url', config.base_url), 'port': config.autostart_port},
        )
    return await _wait_until_ready(config)


async def _wait_until_ready(config: Any, attempts: int | None = None) -> CollectorHealth:
    """Дождаться готовности коллектора после запуска."""
    total = config.readiness_attempts if attempts is None else attempts
    health = await check_collector(config)
    for _ in range(total - 1):
        if health.available:
            return health
        await asyncio.sleep(config.probe_timeout / 2)
        health = await check_collector(config)
    return health


async def close_local_collector() -> None:
    """Остановить локально поднятую сессию Phoenix, если она была запущена."""
    global _LOCAL_SESSION  # noqa: PLW0603 - сессия одна на процесс

    if _LOCAL_SESSION is None:
        return
    _LOCAL_SESSION = None
    try:
        px: Any = importlib.import_module('phoenix')
    except ImportError:
        return
    with contextlib.suppress(Exception):
        await asyncio.to_thread(px.close_app)
    _log.info('локальный Phoenix остановлен')


def local_session_url() -> str | None:
    """Вернуть URL локально поднятой сессии Phoenix либо `None`."""
    if _LOCAL_SESSION is None:
        return None
    url = getattr(_LOCAL_SESSION, 'url', None)
    return url if isinstance(url, str) else None


__all__ = ['close_local_collector', 'launch_local_collector', 'local_session_url']
