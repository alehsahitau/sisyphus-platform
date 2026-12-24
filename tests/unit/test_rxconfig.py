"""Конфигурация Reflex-периметра: порт backend — системная константа, CORS явный."""

from __future__ import annotations

import importlib

import pytest

from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT


@pytest.fixture(autouse=True)
def _without_stand_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rxconfig` при reload не читает личный `environment/.env.local`."""
    from src.infrastructure.config import env as env_module  # noqa: PLC0415 - патчится до импорта rxconfig

    monkeypatch.setattr(env_module, 'load_env_file', lambda: ())


def test_backend_port_defaults_without_stand_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без окружения стенда порт — `DEFAULT_BACKEND_PORT`."""
    # Arrange
    import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

    monkeypatch.delenv('SISYPHUS_BACKEND_PORT', raising=False)

    # Act
    module = importlib.reload(rxconfig)

    # Assert
    assert module.config.backend_port == DEFAULT_BACKEND_PORT


def test_backend_port_env_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SISYPHUS_BACKEND_PORT` больше не переопределяет порт: он совпадает с образом/nginx."""
    # Arrange
    import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

    monkeypatch.setenv('SISYPHUS_BACKEND_PORT', '9001')

    try:
        # Act
        module = importlib.reload(rxconfig)

        # Assert
        assert module.config.backend_port == DEFAULT_BACKEND_PORT
    finally:
        monkeypatch.delenv('SISYPHUS_BACKEND_PORT', raising=False)
        importlib.reload(rxconfig)


def test_default_cors_origins_keep_only_local_backend_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Дефолтный allowlist — только loopback на порту backend, без dev-фронтенда :3000."""
    monkeypatch.delenv('SISYPHUS_CORS_ALLOWED_ORIGINS', raising=False)
    import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

    module = importlib.reload(rxconfig)

    assert module.config.cors_allowed_origins == [
        f'http://localhost:{DEFAULT_BACKEND_PORT}',
        f'http://127.0.0.1:{DEFAULT_BACKEND_PORT}',
    ]
    assert ':3000' not in str(module.config.cors_allowed_origins)
