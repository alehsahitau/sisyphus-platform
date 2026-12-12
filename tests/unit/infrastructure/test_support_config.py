"""SupportConfig: поставка, env и fail-closed проверки репозитория."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.support import GithubSection, SupportConfig

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _reset_cache() -> Iterator[None]:
    """Конфиг кэшируется на класс."""
    clear_config_cache()
    yield
    clear_config_cache()


def test_shipped_config_enables_github_issue() -> None:
    """Поставка включает GitHub-обращения и задаёт репозиторий."""
    config = SupportConfig.load()

    assert config.github.enabled is True
    assert config.github.repo == 'alehsahitau/sisyphus'
    assert config.github.labels == ()


def test_token_comes_from_env_and_stays_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """PAT читается из env и не печатается в repr."""
    monkeypatch.setenv('SUPPORT_GITHUB__TOKEN', 'ghp_secret')

    config = SupportConfig.load()

    assert config.github.token.get_secret_value() == 'ghp_secret'
    assert 'ghp_secret' not in repr(config)


def test_invalid_repo_is_rejected() -> None:
    """Репозиторий обязан быть owner/name."""
    with pytest.raises(ValidationError):
        SupportConfig(github=GithubSection(enabled=True, repo='just-name'))


def test_enabled_without_repo_is_rejected() -> None:
    """Нельзя включить публикацию без адреса репозитория."""
    with pytest.raises(ValidationError):
        SupportConfig(github=GithubSection(enabled=True, repo=''))
