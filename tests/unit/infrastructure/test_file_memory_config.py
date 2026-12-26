"""FileMemoryConfig: дефолты, env-префикс, инварианты и отсутствие TOML-файла."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from src.application.memory_workspace.policy import FileMemoryPolicy
from src.infrastructure.config.file_memory import FileMemoryConfig

_ROOT = Path(__file__).resolve().parents[3]


def test_defaults_match_contract_and_disable_master_flag() -> None:
    """Все дефолты соответствуют контракту; мастер-флаг выключен."""
    config = FileMemoryConfig()

    assert config.enabled is False
    assert config.curator_enabled is True
    assert config.curator_schedule_days == 30
    assert config.curator_scan_seconds == 3600.0
    assert config.curator_lease_seconds == 1800.0
    assert config.curator_batch_runs == 20
    assert config.curator_max_input_chars == 60000
    assert config.revision_history_limit == 20
    assert config.revision_retention_days == 90
    assert config.max_memory_file_bytes == 32768
    assert config.core_max_chars == 4000
    assert config.inbox_max_items == 50
    assert config.user_skills_enabled is True
    assert config.product_memory_enabled is True
    assert config.skill_curator_enabled is False
    assert config.skill_curator_schedule_days == 30
    assert config.skill_curator_scan_seconds == 3600.0
    assert config.skill_curator_lease_seconds == 1800.0
    assert config.skill_proposal_max_sources == 5
    assert config.skill_proposal_max_per_job == 5
    assert config.skill_automode_max_applied_per_job == 1
    assert config.memory_active is False
    assert config.curator_active is False
    assert config.user_skills_active is False
    assert config.product_memory_active is False
    assert config.skill_curator_active is False


def test_no_config_file_for_defaults() -> None:
    """Отдельного TOML-файла нет: он бы заморозил дефолты класса."""
    assert FileMemoryConfig.config_files == ()
    assert not (_ROOT / 'config' / 'file_memory.toml').exists()


def test_env_prefix_and_effective_flags() -> None:
    """Env `FILE_MEMORY_*` включает мастер-флаг и эффективные контуры."""
    config = FileMemoryConfig.from_env_mapping(
        {
            'FILE_MEMORY_ENABLED': 'true',
            'FILE_MEMORY_CURATOR_ENABLED': 'false',
            'FILE_MEMORY_CORE_MAX_CHARS': '2048',
            'FILE_MEMORY_INBOX_MAX_ITEMS': '7',
        }
    )

    assert config.enabled is True
    assert config.curator_enabled is False
    assert config.core_max_chars == 2048
    assert config.inbox_max_items == 7
    assert config.memory_active is True
    assert config.curator_active is False
    assert config.user_skills_active is True
    assert config.product_memory_active is True


def test_disabled_master_flag_is_not_an_error() -> None:
    """При `enabled=false` декларации куратора/skills/product не ошибка."""
    config = FileMemoryConfig(
        enabled=False,
        curator_enabled=True,
        user_skills_enabled=True,
        product_memory_enabled=True,
        skill_curator_enabled=False,
        skill_curator_schedule_days=30,
        skill_curator_scan_seconds=3600.0,
        skill_curator_lease_seconds=1800.0,
        skill_proposal_max_sources=5,
        skill_proposal_max_per_job=5,
        skill_automode_max_applied_per_job=1,
    )

    assert config.curator_active is False
    assert config.user_skills_active is False


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('curator_schedule_days', 0),
        ('curator_scan_seconds', 0),
        ('curator_lease_seconds', -1),
        ('curator_batch_runs', 0),
        ('curator_max_input_chars', 0),
        ('revision_history_limit', 0),
        ('revision_retention_days', 0),
        ('max_memory_file_bytes', 0),
        ('core_max_chars', 0),
        ('inbox_max_items', 0),
        ('skill_curator_schedule_days', 0),
        ('skill_curator_scan_seconds', 0),
        ('skill_curator_lease_seconds', 0),
        ('skill_proposal_max_sources', 0),
        ('skill_proposal_max_per_job', 0),
        ('skill_automode_max_applied_per_job', -1),
    ],
)
def test_non_positive_limits_are_rejected(field: str, value: int) -> None:
    """Неположительные лимиты падают на валидации."""
    with pytest.raises(ValidationError):
        FileMemoryConfig.model_validate({field: value})


def test_to_policy_roundtrip() -> None:
    """`to_policy()` переносит все поля в application-политику без потерь."""
    config = FileMemoryConfig(enabled=True, curator_schedule_days=14, revision_history_limit=5)

    policy = config.to_policy()

    assert isinstance(policy, FileMemoryPolicy)
    assert policy == FileMemoryPolicy(
        enabled=True,
        curator_enabled=True,
        curator_schedule_days=14,
        curator_scan_seconds=3600.0,
        curator_lease_seconds=1800.0,
        curator_batch_runs=20,
        curator_max_input_chars=60000,
        revision_history_limit=5,
        revision_retention_days=90,
        max_memory_file_bytes=32768,
        core_max_chars=4000,
        inbox_max_items=50,
        user_skills_enabled=True,
        product_memory_enabled=True,
        skill_curator_enabled=False,
        skill_curator_schedule_days=30,
        skill_curator_scan_seconds=3600.0,
        skill_curator_lease_seconds=1800.0,
        skill_proposal_max_sources=5,
        skill_proposal_max_per_job=5,
        skill_automode_max_applied_per_job=1,
    )
    assert policy.curator_active is True
