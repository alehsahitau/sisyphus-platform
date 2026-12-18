"""Тесты конфигурации screening-слоя (`SCREENING_`): флаги и инварианты.

Файла `config/screening.toml` нет намеренно, поэтому источники изолируются
каталогом `tmp_path` и пустыми dotenv: тест не должен зависеть от стенда.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.screening import ScreeningConfig, ScreeningTaskSection

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env, dotenv и кэш экземпляров конфига."""
    for name in list(os.environ):
        if name.startswith('SCREENING_'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def test_disabled_by_default() -> None:
    """Слой выключен и не меняет поведение, пока стенд его не включит."""
    # Act.
    config = ScreeningConfig.load()

    # Assert.
    assert config.enabled is False
    assert config.mode == 'shadow'
    assert config.backend == 'fake'
    assert config.content_mode == 'structural'
    assert config.tasks == {}


def test_enforce_is_rejected() -> None:
    """`enforce` в v1 запрещён: без калибровки он ограничивал бы функциональность."""
    # Act + Assert.
    with pytest.raises(ValueError, match='enforce не поддержан'):
        ScreeningConfig(enabled=True, mode='enforce')


def test_task_enabled_requires_master_switch() -> None:
    """Включённая задача без мастер-флага — противоречивая конфигурация."""
    # Arrange: задача включена, слой выключен.
    tasks = {'reviewer_gate': ScreeningTaskSection(enabled=True)}

    # Act + Assert: без мастер-флага отказ.
    with pytest.raises(ValueError, match='требуют enabled=true'):
        ScreeningConfig(tasks=tasks)

    # Assert: с мастер-флагом конфигурация валидна.
    assert ScreeningConfig(enabled=True, tasks=tasks).tasks['reviewer_gate'].enabled is True


@pytest.mark.parametrize(
    ('base_url', 'expected'),
    [
        ('', 'требует base_url'),
        ('http://screening.example.com', 'требует https'),
        ('https://screening.example.com', None),
        ('http://127.0.0.1:8080', None),
        ('http://localhost:8080', None),
    ],
)
def test_typesafe_requires_base_url(base_url: str, expected: str | None) -> None:
    """Typesafe-backend требует адрес; TLS обязателен вне loopback-хоста."""
    # Act + Assert.
    if expected is None:
        assert ScreeningConfig(backend='typesafe', base_url=base_url).base_url == base_url
    else:
        with pytest.raises(ValueError, match=expected):
            ScreeningConfig(backend='typesafe', base_url=base_url)


def test_text_content_mode_requires_typesafe() -> None:
    """Текст аргументов уходит только на собственный typesafe-endpoint."""
    # Act + Assert: fake-backend текст не отправляет.
    with pytest.raises(ValueError, match='требует backend=typesafe'):
        ScreeningConfig(content_mode='text')

    # Assert: с typesafe и HTTPS режим допустим.
    config = ScreeningConfig(backend='typesafe', base_url='https://screening.example.com', content_mode='text')
    assert config.content_mode == 'text'


def test_env_nested_task_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вложенная секция задачи задаётся env и подчиняется мастер-флагу."""
    # Arrange: задача включена через env, слой выключен.
    monkeypatch.setenv('SCREENING_TASKS__REVIEWER_GATE__ENABLED', 'true')
    clear_config_cache()

    # Assert: мастер-флаг обязателен и для env-источника.
    with pytest.raises(ValueError, match='требуют enabled=true'):
        ScreeningConfig.load()

    # Act: включаем слой.
    monkeypatch.setenv('SCREENING_ENABLED', 'true')
    clear_config_cache()
    config = ScreeningConfig.load()

    # Assert: секция прочитана, ключ нормализован в нижний регистр.
    assert config.enabled is True
    assert config.tasks['reviewer_gate'].enabled is True
    assert config.tasks['reviewer_gate'].accept_threshold == 0.8
