"""Feature-gated проводка куратора скиллов в composition root и trigger hook."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from tests.support.container import build_test_container

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать dotenv стенда и переменные подсистем."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in (
        'FILE_MEMORY_ENABLED',
        'FILE_MEMORY_PRODUCT_MEMORY_ENABLED',
        'FILE_MEMORY_USER_SKILLS_ENABLED',
        'FILE_MEMORY_CURATOR_ENABLED',
        'FILE_MEMORY_SKILL_CURATOR_ENABLED',
    ):
        monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FILE_MEMORY_ENABLED', 'true')
    monkeypatch.setenv('FILE_MEMORY_SKILL_CURATOR_ENABLED', 'true')


async def test_skill_curator_services_are_wired_when_flags_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При включённых флагах собраны сервисы курации, предложений и настроек."""
    _enable(monkeypatch)
    container = build_test_container()

    assert container.skill_curation_service is not None
    assert container.skill_proposal_service is not None
    assert container.user_skill_settings_service is not None
    settings = await container.user_skill_settings_service.get('user-a')
    assert settings.automode_enabled is False
    assert settings.automode_scope == 'patches_only'
    assert settings.curation_paused is False


async def test_skill_curator_disabled_by_default_is_honest_none() -> None:
    """Без флага куратора сервисы курации не собираются."""
    container = build_test_container()

    assert container.skill_curation_service is None
    assert container.skill_proposal_service is None
    assert container.user_skill_settings_service is None
