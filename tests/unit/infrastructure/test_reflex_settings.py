"""Тесты политики UI-адаптера (`SISYPHUS_REFLEX_`, дефолты класса)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.reflex import ReflexSettings

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env, базовый каталог конфигов и кэш экземпляров."""
    for name in list(os.environ):
        if name.startswith(('SISYPHUS_UI_', 'SISYPHUS_REFLEX_')):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def test_defaults_match_previous_constants() -> None:
    """Умолчания повторяют константы, которые стояли в `state.py`."""
    settings = ReflexSettings()

    assert settings.schema_version == 1
    assert settings.follower.poll_interval_seconds == 0.4
    assert settings.follower.poll_interval_active_seconds == 0.12
    assert settings.follower.event_page_size == 200
    assert settings.follower.stall_seconds == 60.0
    assert settings.follower.follow_timeout_seconds == 1800.0
    assert settings.follower.max_fetch_failures == 5
    assert settings.history.page_size == 50
    assert settings.activity.expanded_by_default is False


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Политику можно переопределить без правки TOML."""
    monkeypatch.setenv('SISYPHUS_REFLEX_FOLLOWER__EVENT_PAGE_SIZE', '500')
    monkeypatch.setenv('SISYPHUS_REFLEX_HISTORY__PAGE_SIZE', '20')

    settings = ReflexSettings()

    assert settings.follower.event_page_size == 500
    assert settings.history.page_size == 20


def test_timeout_must_exceed_stall(monkeypatch: pytest.MonkeyPatch) -> None:
    """Таймаут наблюдения меньше stall не даёт показать предупреждение."""
    monkeypatch.setenv('SISYPHUS_REFLEX_FOLLOWER__FOLLOW_TIMEOUT_SECONDS', '10')

    with pytest.raises(ValidationError):
        ReflexSettings()


def test_poll_interval_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Слишком частый polling выжигает БД и превращается в busy-loop."""
    monkeypatch.setenv('SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_SECONDS', '0.01')

    with pytest.raises(ValidationError):
        ReflexSettings()


def test_active_poll_interval_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Активный интервал подчиняется тому же нижнему пределу, что и базовый."""
    monkeypatch.setenv('SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_ACTIVE_SECONDS', '0.01')

    with pytest.raises(ValidationError):
        ReflexSettings()


def test_active_poll_interval_not_slower_than_base(monkeypatch: pytest.MonkeyPatch) -> None:
    """Активный поток не может опрашиваться реже базового: иначе нет адаптива."""
    monkeypatch.setenv('SISYPHUS_REFLEX_FOLLOWER__POLL_INTERVAL_ACTIVE_SECONDS', '0.5')

    with pytest.raises(ValidationError):
        ReflexSettings()


@pytest.mark.parametrize('value', ['0', '-1', '501'])
def test_history_page_size_bounds(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Размер страницы истории положителен и ограничен сверху."""
    monkeypatch.setenv('SISYPHUS_REFLEX_HISTORY__PAGE_SIZE', value)

    with pytest.raises(ValidationError):
        ReflexSettings()


def test_stray_config_file_is_ignored(tmp_path: Path) -> None:
    """TOML-файла для ReflexSettings нет: посторонний `config/reflex.toml` не читается."""
    target = tmp_path / 'config'
    target.mkdir()
    (target / 'reflex.toml').write_text('[folower]\npoll_interval_seconds = 1\n', encoding='utf-8')

    settings = ReflexSettings()

    assert ReflexSettings.config_files == ()
    assert settings.follower.poll_interval_seconds == 0.4


def test_activity_can_open_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Раскрытие блока действий настраивается без правки кода."""
    monkeypatch.setenv('SISYPHUS_REFLEX_ACTIVITY__EXPANDED_BY_DEFAULT', 'true')

    settings = ReflexSettings.load()

    assert settings.activity.expanded_by_default is True


def test_watcher_defaults() -> None:
    """Наблюдение читает state-endpoint раз в секунду с потолком backoff 5 с."""
    settings = ReflexSettings()

    assert settings.watcher.poll_interval_seconds == 1.0
    assert settings.watcher.reconnect_max_interval_seconds == 5.0


def test_watcher_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Интервал наблюдения переопределяется по образцу follower-секции."""
    monkeypatch.setenv('SISYPHUS_REFLEX_WATCHER__POLL_INTERVAL_SECONDS', '2.5')

    settings = ReflexSettings()

    assert settings.watcher.poll_interval_seconds == 2.5


def test_watcher_poll_interval_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Слишком частый state-polling превращается в busy-loop."""
    monkeypatch.setenv('SISYPHUS_REFLEX_WATCHER__POLL_INTERVAL_SECONDS', '0.01')

    with pytest.raises(ValidationError):
        ReflexSettings()


def test_watcher_reconnect_cap_not_below_base(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потолок backoff ниже базы «ускорял» бы повторы вместо паузы."""
    monkeypatch.setenv('SISYPHUS_REFLEX_WATCHER__RECONNECT_MAX_INTERVAL_SECONDS', '0.5')

    with pytest.raises(ValidationError):
        ReflexSettings()
