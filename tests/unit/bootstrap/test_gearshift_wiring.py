"""Проводка CognitiveGearshift: флаги, advisor в run-стеке и middleware в агенте."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from src.agent_core.agents.middlewares.gearshift import GearshiftMiddleware
from src.application.llm.dto import AUTO_MODEL_ID
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.decision_models.gearshift import GearshiftAdvisor
from tests.support.container import build_test_container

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
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')


def test_gearshift_is_off_by_default_in_run_stack_and_agents() -> None:
    """По умолчанию резолвер и middleware передач не собираются."""
    container = build_test_container()

    assert container.accept_turn_use_case._gearshift is None
    assert container.start_forked_turn_use_case._gearshift is None
    deps = container.registry.middleware_deps
    assert deps is not None
    assert not [item for item in deps.extra_middleware if isinstance(item, GearshiftMiddleware)]


def test_gearshift_advisor_and_middleware_are_wired_when_flags_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Флаги включают advisor в accept/fork и middleware в middleware-депсы агентов."""
    _enable(monkeypatch)
    container = build_test_container()

    assert isinstance(container.accept_turn_use_case._gearshift, GearshiftAdvisor)
    assert container.accept_turn_use_case._gearshift is container.start_forked_turn_use_case._gearshift
    deps = container.registry.middleware_deps
    assert deps is not None
    assert [item for item in deps.extra_middleware if isinstance(item, GearshiftMiddleware)]


def test_gearshift_without_subflag_does_not_build_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мастер decision models без gearshift-подфлага оставляет run-стек без резолвера."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    container = build_test_container()

    assert container.accept_turn_use_case._gearshift is None
    assert container.start_forked_turn_use_case._gearshift is None


async def test_auto_model_option_is_hidden_by_default() -> None:
    """По умолчанию селектор моделей не предлагает «Лучший (авто)»."""
    container = build_test_container()

    options = await container.user_llm_service.catalog(user_id='usr-1')

    assert AUTO_MODEL_ID not in [item.id for item in options]


async def test_gearshift_flags_offer_auto_model_option(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мастер флаг и gearshift-подфлаг добавляют auto-опцию в каталог."""
    _enable(monkeypatch)
    container = build_test_container()

    options = await container.user_llm_service.catalog(user_id='usr-1')

    assert options[0].id == AUTO_MODEL_ID
    assert sum(1 for item in options if item.id == AUTO_MODEL_ID) == 1


async def test_gearshift_without_subflag_keeps_auto_model_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """Одного мастер-флага без gearshift недостаточно для auto-опции."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    container = build_test_container()

    options = await container.user_llm_service.catalog(user_id='usr-1')

    assert AUTO_MODEL_ID not in [item.id for item in options]


def test_broken_gearshift_route_does_not_crash_startup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка построения модели маршрута передачи пропускает ступень и не роняет старт."""
    _enable(monkeypatch)
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__PROVIDER', 'missing-provider')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_ROUTE_LOW', 'fast')
    caplog.set_level('WARNING', logger='sisyphus.bootstrap.factories.decision_models')

    container = build_test_container()

    assert isinstance(container.accept_turn_use_case._gearshift, GearshiftAdvisor)
    skipped = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_model_gearshift_route_skipped'
    ]
    assert len(skipped) == 1
    assert skipped[0].__dict__['gear'] == 'low'
    assert skipped[0].__dict__['route'] == 'fast'
