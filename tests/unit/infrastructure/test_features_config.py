"""Контракт фич-флагов интерфейса: три состояния и переопределение из env."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.features import FeatureConfig, FeatureState

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    """Конфиг кэшируется на класс: изолируем тесты друг от друга."""
    clear_config_cache()
    yield
    clear_config_cache()


def test_actions_reflect_what_is_implemented() -> None:
    """Микрофон и текстовые вложения включены в поставке; дефолт класса скрепки остаётся `soon`."""
    config = FeatureConfig.load()

    assert config.composer_mic is FeatureState.ON
    assert FeatureConfig.model_fields['composer_attach'].default is FeatureState.SOON
    assert config.composer_attach is FeatureState.ON


def test_env_override_turns_action_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """`off` убирает действие из интерфейса, не трогая код."""
    monkeypatch.setenv('FEATURES_COMPOSER_MIC', 'off')

    assert FeatureConfig.load().composer_mic is FeatureState.OFF


def test_env_override_turns_action_soon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переменная окружения может вернуть скрепку в `soon` или `off` без правки кода."""
    monkeypatch.setenv('FEATURES_COMPOSER_ATTACH', 'soon')

    assert FeatureConfig.load().composer_attach is FeatureState.SOON


def test_unknown_state_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Опечатка в состоянии — ошибка конфигурации, а не молчаливый дефолт."""
    monkeypatch.setenv('FEATURES_COMPOSER_MIC', 'later')

    with pytest.raises(ValidationError):
        FeatureConfig.load()


def test_support_assistant_is_on_in_shipped_config() -> None:
    """Поставка включает поддержку; код без файла оставляет безопасный `off`."""
    assert FeatureConfig.model_fields['support_assistant'].default is FeatureState.OFF
    assert FeatureConfig.load().support_assistant is FeatureState.ON


def test_support_assistant_can_be_disabled_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Экстренное выключение не требует правки TOML."""
    monkeypatch.setenv('FEATURES_SUPPORT_ASSISTANT', 'off')

    assert FeatureConfig.load().support_assistant is FeatureState.OFF
