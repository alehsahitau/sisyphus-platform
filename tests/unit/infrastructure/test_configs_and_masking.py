"""Инварианты TOML-конфигов и маскирования секретов."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

from src.agent_core.agents import AgentRuntimeConfig
from src.agent_core.harness import HarnessConfig
from src.agent_core.models import LLMConfig
from src.infrastructure.http.settings import HttpConfig
from src.infrastructure.masking.masker import mask_data, reset_masker


def test_configs_and_masking_invariants() -> None:
    """Проверить загрузку всех TOML-конфигов и маскирование секретов."""
    reset_masker()
    llm_cfg = LLMConfig.load()
    http_cfg = HttpConfig.load()
    agent_cfg = AgentRuntimeConfig.load()
    harness_cfg = HarnessConfig.load()

    assert llm_cfg.default_provider in llm_cfg.provider_names()
    assert http_cfg.timeout > 0
    assert agent_cfg.recursion_limit is None  # бюджет шагов вычисляется по графу, а не задаётся константой
    assert (agent_cfg.subagent_capabilities.model_call_limit or 0) > 0
    assert harness_cfg.enabled is True

    dumped = llm_cfg.safe_dump()
    assert isinstance(dumped, dict)
    assert dumped['ollama']['max_tokens'] != '<SECRET>'

    masked = mask_data({'api_key': 'sk-1234567890abcdef1234567890abcdef', 'max_tokens': 4096})
    assert masked['api_key'] == '<SECRET>'
    assert masked['max_tokens'] == 4096


def test_missing_dsn_points_to_make_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без DSN сообщение ведёт к `make env`, а не остаётся пустым `ValueError`."""
    from src.agent_core.persistence.settings import PersistenceConfig  # noqa: PLC0415 - локальный импорт
    from src.infrastructure.config.app_config import BaseAppConfig  # noqa: PLC0415 - локальный импорт

    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('PERSISTENCE_DSN', raising=False)

    with pytest.raises(ValueError, match='make env'):
        PersistenceConfig(dsn=None).resolved_raw_dsn()


def test_unknown_profile_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Опечатка в APP_ENV не должна тихо включать `local` (без prod-инвариантов)."""
    from src.infrastructure.config.app_config import Environment, detect_profile  # noqa: PLC0415 - локальный импорт

    monkeypatch.setenv('APP_ENV', 'Production')
    with pytest.raises(ValueError, match='Неизвестный профиль'):
        detect_profile()

    monkeypatch.setenv('APP_ENV', '  ')
    assert detect_profile() is Environment.LOCAL


def test_profile_env_file_overrides_base(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`.env.<profile>` и `.env.local` перекрывают базу, локальный оверлей — сильнее профиля."""
    from src.infrastructure.config import env as env_module  # noqa: PLC0415 - локальный импорт

    directory = tmp_path / 'environment'
    directory.mkdir()
    (directory / '.env').write_text('SISYPHUS_TEST_LAYER=base\n', encoding='utf-8')
    (directory / '.env.profile-test').write_text('SISYPHUS_TEST_LAYER=profile\n', encoding='utf-8')
    (directory / '.env.local').write_text('SISYPHUS_TEST_LAYER=local\n', encoding='utf-8')
    monkeypatch.delenv('SISYPHUS_TEST_LAYER', raising=False)

    try:
        loaded = env_module.load_env_files(env_module.resolve_env_files('profile-test', base_dir=tmp_path))
        assert [path.name for path in loaded] == ['.env', '.env.profile-test', '.env.local']
        assert os.environ['SISYPHUS_TEST_LAYER'] == 'local'
    finally:
        os.environ.pop('SISYPHUS_TEST_LAYER', None)
