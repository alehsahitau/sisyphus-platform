"""Конфигурация фоновых задач саб-агентов (`SUBAGENT_TASKS_*`)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.spend_limits import SpendLimitsConfig
from src.infrastructure.config.subagent_tasks import SubagentTasksConfig

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать конфиг от личного `.env.local` и переменных процесса."""
    for name in list(os.environ):
        if name.startswith(('SUBAGENT_TASKS_', 'SPEND_LIMITS_')):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def test_defaults_match_rollout_contract() -> None:
    """Дефолты держат выключенные флаги, стартовые квоты и сроки спецификации."""
    config = SubagentTasksConfig.load()

    assert config.enabled is False
    assert config.auto_wake is False
    assert config.goal_delegation_enabled is False
    assert config.max_conversation_active_tasks == 3
    assert config.max_user_active_tasks == 5
    assert config.max_running_subagent_per_user == 2
    assert config.background_worker_slots == 2
    assert config.deadline_sec == 900
    assert config.code_worker_deadline_sec == 1800
    assert config.fan_in_max_wait_sec == 60
    assert config.max_auto_continuations == 3
    assert config.max_wake_attempts == 2
    assert config.result_message_chars == 6000
    assert config.check_chunk_chars == 20_000
    assert config.background_age_boost_after_sec == 120
    assert config.config_files == ()
    assert SpendLimitsConfig.load().enforcement_enabled is False


def test_env_overrides_are_typed_and_flow_into_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Окружение переопределяет флаги, квоты и сроки, не меняя контракт use case."""
    env = {
        'SUBAGENT_TASKS_ENABLED': 'true',
        'SUBAGENT_TASKS_AUTO_WAKE': '1',
        'SUBAGENT_TASKS_GOAL_DELEGATION_ENABLED': 'yes',
        'SUBAGENT_TASKS_MAX_CONVERSATION_ACTIVE_TASKS': '4',
        'SUBAGENT_TASKS_MAX_USER_ACTIVE_TASKS': '6',
        'SUBAGENT_TASKS_MAX_RUNNING_SUBAGENT_PER_USER': '3',
        'SUBAGENT_TASKS_BACKGROUND_WORKER_SLOTS': '1',
        'SUBAGENT_TASKS_DEADLINE_SEC': '600',
        'SUBAGENT_TASKS_CODE_WORKER_DEADLINE_SEC': '1200',
        'SUBAGENT_TASKS_FAN_IN_MAX_WAIT_SEC': '30',
        'SUBAGENT_TASKS_MAX_AUTO_CONTINUATIONS': '2',
        'SUBAGENT_TASKS_MAX_WAKE_ATTEMPTS': '1',
        'SUBAGENT_TASKS_RESULT_MESSAGE_CHARS': '4000',
        'SUBAGENT_TASKS_CHECK_CHUNK_CHARS': '8000',
        'SUBAGENT_TASKS_BACKGROUND_AGE_BOOST_AFTER_SEC': '90',
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    clear_config_cache()

    config = SubagentTasksConfig.load()
    settings = config.to_settings()

    assert config.enabled is True
    assert config.max_running_subagent_per_user == 3
    assert config.background_worker_slots == 1
    assert config.background_age_boost_after_sec == 90
    assert settings.enabled is True
    assert settings.auto_wake is True
    assert settings.goal_delegation_enabled is True
    assert settings.max_conversation_active_tasks == 4
    assert settings.max_user_active_tasks == 6
    assert settings.max_running_subagent_per_user == 3
    assert settings.background_worker_slots == 1
    assert settings.background_age_boost_after_sec == 90
    assert settings.fan_in_max_wait_sec == 30
    assert settings.max_auto_continuations == 2
    assert settings.max_wake_attempts == 1
    assert settings.result_message_chars == 4000
    assert settings.check_chunk_chars == 8000
    code_policy = settings.agent('code_worker')
    analyst_policy = settings.agent('data_analyst')
    assert code_policy is not None
    assert analyst_policy is not None
    assert settings.deadline_for(code_policy) == 1200
    assert settings.deadline_for(analyst_policy) == 600


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('max_conversation_active_tasks', 0),
        ('max_user_active_tasks', 0),
        ('max_running_subagent_per_user', 0),
        ('background_worker_slots', 0),
        ('deadline_sec', 0),
        ('result_message_chars', 0),
        ('check_chunk_chars', 0),
        ('background_age_boost_after_sec', -1),
        ('max_auto_continuations', -1),
        ('max_wake_attempts', -1),
    ],
)
def test_invalid_limits_are_rejected(field: str, value: int) -> None:
    """Отрицательные/нулевые пределы не проходят валидацию конфига."""
    with pytest.raises(ValueError, match=field):
        SubagentTasksConfig.model_validate({field: value})


def test_result_message_chunk_cannot_exceed_check_chunk() -> None:
    """Фрагмент доставки не может быть больше лимита одного `check`."""
    with pytest.raises(ValueError, match='result_message_chars'):
        SubagentTasksConfig(result_message_chars=10, check_chunk_chars=5)
