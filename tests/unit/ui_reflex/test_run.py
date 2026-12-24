"""Тесты запуска Reflex UI: SelectorEventLoop для async psycopg на Windows."""

from __future__ import annotations

import asyncio
import importlib
import sys
from typing import cast

import pytest

from src.infrastructure.runtime import RecoveringSelectorEventLoop
from src.ui_reflex.run import LOOP_FACTORY
from src.ui_reflex.runtime.framework_config import parse_origins
from src.ui_reflex.runtime.loop import selector_loop_factory


def test_selector_loop_factory_returns_selector_loop() -> None:
    """Фабрика Uvicorn отдаёт SelectorEventLoop (не Proactor)."""
    loop = selector_loop_factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
        if sys.platform == 'win32':
            assert isinstance(loop, RecoveringSelectorEventLoop)
    finally:
        loop.close()


def test_selector_loop_factory_recovers_self_pipe_on_windows() -> None:
    """На Windows Uvicorn-цикл пересоздаёт self-pipe после EOF."""
    loop = selector_loop_factory()
    try:
        if sys.platform != 'win32':
            assert not isinstance(loop, RecoveringSelectorEventLoop)
            return
        recovering = cast('RecoveringSelectorEventLoop', loop)
        peer = recovering._csock
        assert peer is not None
        peer.close()
        recovering.call_later(0.05, recovering.stop)
        recovering.run_forever()
        assert recovering.self_pipe_recoveries == 1
    finally:
        loop.close()


def test_loop_factory_path_is_importable() -> None:
    """`UVICORN_LOOP` указывает на модуль/функцию, а не на встроенный alias."""
    module_path, _, attribute = LOOP_FACTORY.partition(':')

    assert module_path == 'src.ui_reflex.runtime.loop'
    assert attribute == 'selector_loop_factory'


def test_ui_security_defaults_are_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """По умолчанию UI слушает loopback, CORS не wildcard, auto-setters выключены."""
    from src.infrastructure.config import env as env_module  # noqa: PLC0415 - патчится до импорта rxconfig

    monkeypatch.setattr(env_module, 'load_env_file', lambda: ())
    monkeypatch.delenv('SISYPHUS_BACKEND_HOST', raising=False)
    monkeypatch.delenv('SISYPHUS_CORS_ALLOWED_ORIGINS', raising=False)
    try:
        import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

        config = importlib.reload(rxconfig).config

        assert config.backend_host == '127.0.0.1'
        assert config.cors_allowed_origins
        assert '*' not in config.cors_allowed_origins
        assert config.state_auto_setters is False
    finally:
        # Не оставляем в `sys.modules` конфиг, собранный под тестовым env.
        importlib.reload(rxconfig)


def test_cors_env_rejects_wildcard() -> None:
    """`*` в CORS-allowlist запрещён: периметр должен быть явным."""
    with pytest.raises(ValueError, match='wildcard'):
        parse_origins('*', source='SISYPHUS_CORS_ALLOWED_ORIGINS')


def test_cors_env_deduplicates_and_requires_http() -> None:
    """Allowlist чистит дубли и не принимает не-HTTP origin'ы."""
    assert parse_origins('https://a.example, https://a.example/', source='X') == ['https://a.example']
    with pytest.raises(ValueError, match='http'):
        parse_origins('file:///etc/passwd', source='X')
