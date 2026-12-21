"""`/readyz` сверяет версию схемы БД с файлами миграций сборки.

Расхождение — это не «БД жива, но новая», а ошибка выкладки: код и схема
разошлись. Такой процесс не должен получать трафик, поэтому probe отвечает 503
и логирует `expected`/`applied` без секретов.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from httpx import ASGITransport, AsyncClient

from src.ui_reflex.auth import routes as auth_routes
from src.ui_reflex.auth.routes import auth_app

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_EXPECTED = '190_future/010_schema_head.sql'
_APPLIED = '182_deletion/010_deleted_users.sql'


@pytest.fixture(autouse=True)
def _reset_readiness_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Модульный кэш переходов не должен протекать между тестами."""
    monkeypatch.setattr(auth_routes, '_LAST_READY', None)
    monkeypatch.setattr(auth_routes, '_LAST_SCHEMA_MISMATCH', None)


@asynccontextmanager
async def _client() -> AsyncGenerator[AsyncClient]:
    """HTTP-клиент поверх ASGI-приложения роутов."""
    async with AsyncClient(transport=ASGITransport(app=auth_app), base_url='https://app.example') as client:
        yield client


def _container(expected: str | None, applied: str | None, *, error: str | None = None) -> Any:
    """Fake-контейнер с живой БД и полной схемой."""

    class _Handle:
        async def ping(self) -> bool:
            return True

        async def schema_ready(self) -> bool:
            return True

        async def schema_version_status(self) -> Any:
            matches = error is None and expected is not None and applied == expected
            return SimpleNamespace(expected=expected, applied=applied, error=error, matches=matches)

    class _ReadinessContainer:
        async def ensure_runtime_ready(self, **_: Any) -> _Handle:
            return _Handle()

    return _ReadinessContainer()


async def test_readyz_ok_when_ledger_matches_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Совпадение версий — готовность 200."""
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(_EXPECTED, _EXPECTED))

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 200
    assert response.json() == {'status': 'ready'}


async def test_readyz_returns_503_when_ledger_head_differs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отставший ledger — 503 и ERROR с expected/applied."""
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(_EXPECTED, _APPLIED))
    caplog.set_level(logging.ERROR, logger='src.ui_reflex.auth.routes')

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 503
    assert response.json() == {'status': 'unavailable'}
    mismatches = [record for record in caplog.records if record.message.startswith('readiness: версия схемы БД')]
    assert mismatches, 'расхождение версий должно логироваться'
    assert mismatches[0].__dict__['expected'] == _EXPECTED
    assert mismatches[0].__dict__['applied'] == _APPLIED


async def test_readyz_returns_503_when_ledger_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой ledger не может совпасть с непустой сборкой."""
    monkeypatch.setattr(auth_routes, 'get_app_container', lambda: _container(_EXPECTED, None))

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 503


async def test_readyz_returns_503_when_build_version_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отсутствие миграций в образе — явная ошибка сборки, а не тихий 200."""
    build_error = 'каталог миграций не найден: /app/db/migrations'
    monkeypatch.setattr(
        auth_routes,
        'get_app_container',
        lambda: _container(None, _APPLIED, error=build_error),
    )
    caplog.set_level(logging.ERROR, logger='src.ui_reflex.auth.routes')

    async with _client() as client:
        response = await client.get('/readyz')

    assert response.status_code == 503
    assert any(record.message.startswith('readiness: версия схемы сборки') for record in caplog.records)
