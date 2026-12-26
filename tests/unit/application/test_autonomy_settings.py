"""Настройки режима автономии: owner-scoped чтение/смена и честный feature flag."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from tests.support.storage.autonomy_store import InMemoryUserAutonomySettingsRepository

from src.application.autonomy.dto import SetAutonomyModeCommand
from src.application.autonomy.settings import (
    GetAutonomySettingsQuery,
    SetAutonomyModeUseCase,
    UserAutonomySettingsService,
)
from src.application.errors import InvalidCommandError
from src.domain.autonomy import AUTONOMY_MODES, AutonomyMode

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _service(
    repository: InMemoryUserAutonomySettingsRepository,
    *,
    feature_enabled: bool = True,
) -> UserAutonomySettingsService:
    return UserAutonomySettingsService(
        repository=repository,
        feature_enabled=feature_enabled,
        clock=lambda: _NOW,
    )


async def test_default_mode_is_manual_even_when_feature_enabled() -> None:
    """Новая строка не создаётся до выбора: чтение возвращает manual."""
    repository = InMemoryUserAutonomySettingsRepository()
    query = GetAutonomySettingsQuery(service=_service(repository))

    view = await query.execute(user_id='usr_a')

    assert view.mode is AutonomyMode.MANUAL
    assert view.feature_enabled is True
    assert view.available_modes == AUTONOMY_MODES
    assert await repository.get('usr_a') is None


async def test_feature_disabled_view_is_honest_but_preference_is_stored() -> None:
    """При выключенной фиче выбор сохраняется, а view честно сообщает `feature_enabled=false`."""
    repository = InMemoryUserAutonomySettingsRepository()
    service = _service(repository, feature_enabled=False)
    use_case = SetAutonomyModeUseCase(service=service)

    saved = await use_case.execute(SetAutonomyModeCommand(user_id='usr_a', mode='high'))
    loaded = await GetAutonomySettingsQuery(service=service).execute(user_id='usr_a')

    assert saved.mode is AutonomyMode.HIGH
    assert saved.feature_enabled is False
    assert loaded.mode is AutonomyMode.HIGH
    assert loaded.feature_enabled is False
    assert await repository.get('usr_a') is AutonomyMode.HIGH
    assert repository.updated_at('usr_a') == _NOW


@pytest.mark.parametrize('mode', ['manual', 'high', 'unattended', AutonomyMode.UNATTENDED])
async def test_set_mode_validates_and_persists(mode: str | AutonomyMode) -> None:
    """Допустимые режимы сохраняются и возвращаются во view."""
    repository = InMemoryUserAutonomySettingsRepository()
    service = _service(repository)

    view = await service.set_mode(SetAutonomyModeCommand(user_id='usr_a', mode=mode))

    assert view.mode is AutonomyMode(mode)
    assert await repository.get('usr_a') is view.mode


async def test_invalid_mode_is_rejected_before_write() -> None:
    """Неизвестный режим — `InvalidCommandError`, строка не меняется."""
    repository = InMemoryUserAutonomySettingsRepository()
    service = _service(repository)

    with pytest.raises(InvalidCommandError) as raised:
        await service.set_mode(SetAutonomyModeCommand(user_id='usr_a', mode='auto'))

    assert raised.value.details['reason'] == 'invalid_autonomy_mode'
    assert await repository.get('usr_a') is None


@pytest.mark.parametrize('user_id', ['', '   '])
async def test_anonymous_principal_is_rejected_on_read_and_write(user_id: str) -> None:
    """Пустой principal не читает и не пишет настройки."""
    repository = InMemoryUserAutonomySettingsRepository()
    service = _service(repository)

    with pytest.raises(InvalidCommandError):
        await service.get(user_id)
    with pytest.raises(InvalidCommandError):
        await service.set_mode(SetAutonomyModeCommand(user_id=user_id, mode='high'))
    assert await repository.get(user_id) is None


async def test_settings_are_owner_scoped_a_b() -> None:
    """Режим A не виден B и не перезаписывается B."""
    repository = InMemoryUserAutonomySettingsRepository()
    service = _service(repository)

    await service.set_mode(SetAutonomyModeCommand(user_id='usr_a', mode='high'))
    view_b = await service.get('usr_b')
    await service.set_mode(SetAutonomyModeCommand(user_id='usr_b', mode='unattended'))

    assert view_b.mode is AutonomyMode.MANUAL
    assert (await service.get('usr_a')).mode is AutonomyMode.HIGH
    assert (await service.get('usr_b')).mode is AutonomyMode.UNATTENDED


async def test_mode_change_is_logged_without_content(caplog: pytest.LogCaptureFixture) -> None:
    """Смена режима пишет INFO `autonomy_mode_changed` с user_id/mode."""
    repository = InMemoryUserAutonomySettingsRepository()
    service = _service(repository)
    caplog.set_level(logging.INFO, logger='src.application.autonomy.settings')

    await service.set_mode(SetAutonomyModeCommand(user_id='usr_a', mode='unattended'))

    records = [record for record in caplog.records if record.__dict__.get('code') == 'autonomy_mode_changed']
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.INFO
    assert record.__dict__['user_id'] == 'usr_a'
    assert record.__dict__['mode'] == 'unattended'
