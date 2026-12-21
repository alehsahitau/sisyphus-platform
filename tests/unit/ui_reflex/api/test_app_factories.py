"""Ленивые фабрики API/auth-приложений и их явный сброс для тестов."""

from __future__ import annotations

import subprocess
import sys

from starlette.applications import Starlette

from src.ui_reflex.api import router as api_router
from src.ui_reflex.auth import routes as auth_routes


def test_api_app_is_lazy_singleton_with_explicit_reset() -> None:
    """`api_app` создаётся при обращении и сбрасывается для изолированного теста."""
    first = api_router.get_api_app()

    assert isinstance(first, Starlette)
    assert api_router.api_app is first
    api_router.reset_api_app()
    second = api_router.get_api_app()
    assert isinstance(second, Starlette)
    assert second is not first


def test_auth_app_factory_mounts_injected_api_and_resets_singleton() -> None:
    """`build_auth_app` принимает готовое API-приложение; singleton сбрасывается явно."""
    first = auth_routes.get_auth_app()
    assert isinstance(first, Starlette)
    assert auth_routes.auth_app is first

    auth_routes.reset_auth_app()
    second = auth_routes.get_auth_app()
    assert isinstance(second, Starlette)
    assert second is not first

    custom_api = Starlette()
    built = auth_routes.build_auth_app(api_app=custom_api)
    assert any(getattr(route, 'app', None) is custom_api for route in built.routes)


def test_importing_api_and_auth_modules_does_not_load_api_settings() -> None:
    """Импорт модулей не читает `ApiSettings` и не строит ASGI-приложение."""
    script = (
        'from src.infrastructure.config.api import ApiSettings\n'
        'def _forbid(*_args, **_kwargs):\n'
        "    raise AssertionError('ApiSettings.load вызван при импорте')\n"
        'ApiSettings.load = classmethod(_forbid)\n'
        'import src.ui_reflex.api\n'
        'import src.ui_reflex.auth.routes\n'
    )

    result = subprocess.run(  # noqa: S603 - фиксированная команда интерпретатора, без shell
        [sys.executable, '-c', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )

    assert result.returncode == 0, result.stderr
