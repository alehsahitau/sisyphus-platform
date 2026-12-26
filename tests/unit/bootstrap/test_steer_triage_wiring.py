"""Проводка SmartSteerTriage: флаги decision models и сборка сценариев в контейнере."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.decision_models.steer_triage import SmartSteerTriageClassifier
from tests.support.container import build_inmemory_storage, build_test_container

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv стенда и кэш конфигов decision models."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in list(os.environ):
        if name.startswith('DECISION_MODELS_'):
            monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_STEER_TRIAGE_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')


def test_steer_triage_is_wired_in_storage_and_container_by_default() -> None:
    """Сценарии и репозиторий собраны по умолчанию, классификатор выключен."""
    storage = build_inmemory_storage()
    assert storage.steer_proposals is not None
    container = build_test_container()

    assert container.triage_run_message_use_case is not None
    assert container.list_steer_proposals_query is not None
    assert container.resolve_steer_proposal_use_case is not None
    classifier = container.triage_run_message_use_case._classifier
    assert classifier is None


def test_steer_triage_classifier_stays_off_without_steer_subflag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мастер decision models без подфлага триажа не создаёт классификатор ветки."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    container = build_test_container()

    assert container.triage_run_message_use_case._classifier is None


def test_steer_triage_builds_classifier_when_flags_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """При включённых флагах триаж получает классификатор и лимит из конфига."""
    _enable(monkeypatch)
    monkeypatch.setenv('DECISION_MODELS_STEER_TRIAGE_MAX_SIDE_BRANCH_PER_RUN', '5')
    container = build_test_container()

    classifier = container.triage_run_message_use_case._classifier
    assert isinstance(classifier, SmartSteerTriageClassifier)
    assert container.triage_run_message_use_case._max_side_branch_per_run == 5
