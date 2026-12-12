"""Конфигурация Reflex-периметра: порт backend берётся из окружения стенда.

`rxconfig.py` читается Reflex до импорта приложения, поэтому значения приходят
из env, а без файлов стенда действуют безопасные дефолты: `reflex compile` в
образе и CI работают без `.env`.
"""

from __future__ import annotations

import importlib

import pytest

from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT, parse_port


def test_backend_port_defaults_without_stand_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без `SISYPHUS_BACKEND_PORT` порт — `8913`, как в образе и документации."""
    # Arrange
    import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

    monkeypatch.delenv('SISYPHUS_BACKEND_PORT', raising=False)

    # Act
    module = importlib.reload(rxconfig)

    # Assert
    assert module.config.backend_port == DEFAULT_BACKEND_PORT


def test_backend_port_comes_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env стенда переопределяет порт, не требуя пересборки образа."""
    # Arrange
    import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

    monkeypatch.setenv('SISYPHUS_BACKEND_PORT', '9001')

    try:
        # Act
        module = importlib.reload(rxconfig)

        # Assert
        assert module.config.backend_port == 9001
    finally:
        monkeypatch.delenv('SISYPHUS_BACKEND_PORT', raising=False)
        importlib.reload(rxconfig)


@pytest.mark.parametrize('raw', ['0', '65536', 'port'])
def test_parse_port_rejects_invalid_values(raw: str) -> None:
    """Опечатка в порте падает на старте, а не подменяется дефолтом."""
    with pytest.raises(ValueError, match='SISYPHUS_BACKEND_PORT'):
        parse_port(raw, source='SISYPHUS_BACKEND_PORT')
