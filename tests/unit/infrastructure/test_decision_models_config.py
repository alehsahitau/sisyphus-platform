"""Тесты конфигурации decision models (`DECISION_MODELS_`): флаги и инварианты."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, Literal

import pytest
from pydantic import SecretStr, ValidationError

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.decision_models import (
    DEFAULT_TYPESAFE_MODEL,
    DecisionModelsConfig,
    DecisionRouteSection,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env, dotenv и кэш экземпляров конфига."""
    for name in list(os.environ):
        if name.startswith('DECISION_MODELS_'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def test_disabled_by_default() -> None:
    """Слой выключен и не тянет провайдеров, пока стенд его не включит."""
    config = DecisionModelsConfig.load()

    assert config.enabled is False
    assert config.backend == 'typesafe'
    assert config.model == ''
    assert config.base_url == ''
    assert config.timeout_ms == 3000
    assert config.max_calls_per_run == 20
    assert config.router_enabled is False
    assert config.auto_mode_enabled is False
    assert config.steer_triage_enabled is False
    assert config.gearshift_enabled is False
    assert config.autonomy_enabled is False
    assert config.autonomy_high_min_confidence == 0.9
    assert config.autonomy_unattended_min_confidence == 0.75
    assert config.fork_advisor_enabled is False
    assert config.fork_advisor_min_confidence == 0.75
    assert config.speculative_fork_enabled is False
    assert config.speculative_fork_adjudication_min_confidence == 0.7
    assert config.skill_automode_enabled is False
    assert config.skill_automode_max_risk == 0.2
    assert config.skill_automode_allow_create is False
    assert config.steer_triage_side_branch_min_confidence == 0.8
    assert config.steer_triage_max_side_branch_per_run == 3
    assert config.gearshift_route_low == ''
    assert config.gearshift_route_standard == ''
    assert config.gearshift_route_high == ''
    assert config.gearshift_effort_low == 'low'
    assert config.gearshift_effort_standard == ''
    assert config.gearshift_effort_high == 'high'
    assert config.gearshift_low_threshold == 0.5
    assert config.gearshift_high_threshold == 1.5
    assert config.gearshift_classify_every_calls == 3
    assert config.gearshift_min_dwell_calls == 2
    assert config.gearshift_max_shifts_per_run == 3
    assert config.gearshift_breaker_repeats == 2
    assert config.routes == {}


def test_secret_not_exposed_in_repr_and_safe_dump() -> None:
    """Ключ не попадает в repr, str и safe_dump конфига."""
    secret = 'sk-decision-secret-42'  # noqa: S105 - тестовый секрет
    config = DecisionModelsConfig(
        enabled=True,
        backend='openai',
        model='gpt-decision',
        api_key=SecretStr(secret),
    )

    assert secret not in repr(config)
    assert secret not in str(config)
    assert secret not in str(config.safe_dump())
    assert config.api_key_value == secret


@pytest.mark.parametrize(
    'overrides',
    [
        {'router_enabled': True},
        {'auto_mode_enabled': True},
        {'steer_triage_enabled': True},
        {'gearshift_enabled': True},
        {'autonomy_enabled': True},
        {'fork_advisor_enabled': True},
        {'speculative_fork_enabled': True},
        {'skill_automode_enabled': True},
    ],
)
def test_subflags_require_master_switch(overrides: dict[str, Any]) -> None:
    """Подфлаг без мастер-флага — противоречивая конфигурация."""
    with pytest.raises(ValueError, match='требует enabled=true'):
        DecisionModelsConfig.model_validate(overrides)


def test_speculative_fork_requires_fork_advisor() -> None:
    """Speculative fork включается только вместе с fork advisor."""
    with pytest.raises(ValueError, match='fork_advisor_enabled=true'):
        DecisionModelsConfig.model_validate({'enabled': True, 'speculative_fork_enabled': True})


@pytest.mark.parametrize(
    'flag',
    [
        'steer_triage_enabled',
        'gearshift_enabled',
        'autonomy_enabled',
        'fork_advisor_enabled',
        'skill_automode_enabled',
    ],
)
def test_independent_subflags_are_accepted_with_master_switch(flag: str) -> None:
    """Новые подфлаги независимы друг от друга при включённом мастере."""
    config = DecisionModelsConfig.model_validate({'enabled': True, 'base_url': 'http://127.0.0.1:8080', flag: True})

    assert getattr(config, flag) is True


def test_speculative_fork_is_accepted_with_fork_advisor() -> None:
    """Speculative fork допустим при включённых мастере и fork advisor."""
    config = DecisionModelsConfig(
        enabled=True,
        base_url='http://127.0.0.1:8080',
        fork_advisor_enabled=True,
        speculative_fork_enabled=True,
    )

    assert config.speculative_fork_enabled is True


def test_router_requires_routes_and_route_target() -> None:
    """Включённый роутер требует маршруты с provider или model."""
    with pytest.raises(ValueError, match='непустые routes'):
        DecisionModelsConfig(
            enabled=True,
            base_url='http://127.0.0.1:8080',
            router_enabled=True,
        )

    with pytest.raises(ValueError, match='требует provider или model'):
        DecisionModelsConfig(
            enabled=True,
            base_url='http://127.0.0.1:8080',
            router_enabled=True,
            routes={'fast': DecisionRouteSection()},
        )

    config = DecisionModelsConfig(
        enabled=True,
        base_url='http://127.0.0.1:8080',
        router_enabled=True,
        routes={'fast': DecisionRouteSection(provider='ollama', model='qwen3', criteria='простые задачи')},
    )
    assert config.routes['fast'].provider == 'ollama'


@pytest.mark.parametrize(
    ('base_url', 'match'),
    [
        ('http://decision.example.com', 'только для loopback'),
        ('ftp://decision.example.com', 'http(s)'),
        ('not-a-url', 'http(s)'),
    ],
)
def test_base_url_rejects_unsafe_scheme(base_url: str, match: str) -> None:
    """Внешний HTTP и мусорный адрес отвергаются."""
    with pytest.raises(ValueError, match=match):
        DecisionModelsConfig(backend='typesafe', base_url=base_url)


@pytest.mark.parametrize(
    'base_url',
    ['http://127.0.0.1:8080', 'http://localhost:8080', 'http://[::1]:8080', 'https://decision.example.com'],
)
def test_loopback_http_and_https_are_allowed(base_url: str) -> None:
    """Loopback HTTP разрешён, внешний endpoint требует HTTPS."""
    config = DecisionModelsConfig(
        enabled=True,
        backend='typesafe',
        base_url=base_url,
        api_key=SecretStr('only-when-external'),
    )

    assert config.base_url == base_url


def test_typesafe_default_model_and_key_rules() -> None:
    """TypeSafe подставляет `jev-latest`, а ключ обязателен вне loopback."""
    local = DecisionModelsConfig(enabled=True, backend='typesafe', base_url='http://127.0.0.1:8080')
    assert local.effective_model == DEFAULT_TYPESAFE_MODEL
    assert local.has_loopback_base_url is True

    with pytest.raises(ValueError, match='api_key вне loopback'):
        DecisionModelsConfig(enabled=True, backend='typesafe')

    with pytest.raises(ValueError, match='api_key вне loopback'):
        DecisionModelsConfig(enabled=True, backend='typesafe', base_url='https://decision.example.com')

    with pytest.raises(ValueError, match='api_key вне loopback'):
        DecisionModelsConfig(backend='typesafe', base_url='https://decision.example.com')

    external = DecisionModelsConfig(
        enabled=True,
        backend='typesafe',
        base_url='https://decision.example.com',
        model='jev-fixed',
        api_key=SecretStr('typesafe-key'),
    )
    assert external.effective_model == 'jev-fixed'


@pytest.mark.parametrize('backend', ['openai', 'google'])
def test_openai_and_google_require_model_and_key(backend: Literal['openai', 'google']) -> None:
    """OpenAI/Google требуют модель и ключ при включённом слое."""
    with pytest.raises(ValueError, match='требует model'):
        DecisionModelsConfig(enabled=True, backend=backend, api_key=SecretStr('key'))

    with pytest.raises(ValueError, match='требует model'):
        DecisionModelsConfig(backend=backend)

    with pytest.raises(ValueError, match='требует api_key'):
        DecisionModelsConfig(enabled=True, backend=backend, model='decision-model')

    config = DecisionModelsConfig(enabled=True, backend=backend, model='decision-model', api_key=SecretStr('key'))
    assert config.effective_model == 'decision-model'


def test_limits_are_bounded() -> None:
    """Таймаут, бюджет вызовов и пороги триажа ограничены сверху и снизу."""
    with pytest.raises(ValidationError):
        DecisionModelsConfig(timeout_ms=0)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(timeout_ms=60_001)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(max_calls_per_run=0)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(max_calls_per_run=1001)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(steer_triage_side_branch_min_confidence=0.49)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(steer_triage_side_branch_min_confidence=1.01)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(steer_triage_max_side_branch_per_run=0)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(steer_triage_max_side_branch_per_run=11)
    config = DecisionModelsConfig(
        steer_triage_side_branch_min_confidence=1.0,
        steer_triage_max_side_branch_per_run=10,
    )
    assert config.steer_triage_side_branch_min_confidence == 1.0
    assert config.steer_triage_max_side_branch_per_run == 10


def test_env_nested_routes_and_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаги и вложенные маршруты читаются из env."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    monkeypatch.setenv('DECISION_MODELS_ROUTER_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_STEER_TRIAGE_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_STEER_TRIAGE_SIDE_BRANCH_MIN_CONFIDENCE', '0.9')
    monkeypatch.setenv('DECISION_MODELS_STEER_TRIAGE_MAX_SIDE_BRANCH_PER_RUN', '5')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_FORK_ADVISOR_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_SPECULATIVE_FORK_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_SKILL_AUTOMODE_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__PROVIDER', 'ollama')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__MODEL', 'qwen3')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__CRITERIA', 'простые задачи')
    clear_config_cache()

    config = DecisionModelsConfig.load()

    assert config.enabled is True
    assert config.router_enabled is True
    assert config.steer_triage_enabled is True
    assert config.steer_triage_side_branch_min_confidence == 0.9
    assert config.steer_triage_max_side_branch_per_run == 5
    assert config.gearshift_enabled is True
    assert config.autonomy_enabled is True
    assert config.fork_advisor_enabled is True
    assert config.speculative_fork_enabled is True
    assert config.skill_automode_enabled is True
    assert config.routes['fast'].provider == 'ollama'
    assert config.routes['fast'].model == 'qwen3'
    assert config.routes['fast'].criteria == 'простые задачи'


def test_gearshift_fields_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Маршруты, effort и лимиты передач читаются из env-секций."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_ROUTE_LOW', 'fast')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_ROUTE_HIGH', 'smart')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_EFFORT_LOW', 'minimal')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_EFFORT_STANDARD', 'medium')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_EFFORT_HIGH', 'high')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_LOW_THRESHOLD', '0.4')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_HIGH_THRESHOLD', '1.7')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_CLASSIFY_EVERY_CALLS', '5')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_MIN_DWELL_CALLS', '4')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_MAX_SHIFTS_PER_RUN', '2')
    monkeypatch.setenv('DECISION_MODELS_GEARSHIFT_BREAKER_REPEATS', '3')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__PROVIDER', 'ollama')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__FAST__MODEL', 'qwen3')
    monkeypatch.setenv('DECISION_MODELS_ROUTES__SMART__MODEL', 'gpt-5')
    clear_config_cache()

    config = DecisionModelsConfig.load()

    assert config.gearshift_route_low == 'fast'
    assert config.gearshift_route_high == 'smart'
    assert config.gearshift_effort_low == 'minimal'
    assert config.gearshift_effort_standard == 'medium'
    assert config.gearshift_effort_high == 'high'
    assert config.gearshift_low_threshold == 0.4
    assert config.gearshift_high_threshold == 1.7
    assert config.gearshift_classify_every_calls == 5
    assert config.gearshift_min_dwell_calls == 4
    assert config.gearshift_max_shifts_per_run == 2
    assert config.gearshift_breaker_repeats == 3


def test_gearshift_route_must_reference_existing_route_with_target() -> None:
    """Непустой gearshift_route обязан существовать и иметь provider или model."""
    with pytest.raises(ValueError, match='неизвестный маршрут'):
        DecisionModelsConfig(gearshift_route_low='missing')

    with pytest.raises(ValueError, match='требует provider или model'):
        DecisionModelsConfig(
            gearshift_route_low='empty',
            routes={'empty': DecisionRouteSection(criteria='без модели')},
        )

    config = DecisionModelsConfig(
        enabled=True,
        base_url='http://127.0.0.1:8080',
        gearshift_enabled=True,
        gearshift_route_low='fast',
        gearshift_route_standard='fast',
        routes={'fast': DecisionRouteSection(provider='ollama', model='qwen3')},
    )
    assert config.gearshift_route_standard == 'fast'


@pytest.mark.parametrize('field', ['gearshift_effort_low', 'gearshift_effort_standard', 'gearshift_effort_high'])
def test_gearshift_effort_allowlist_allows_empty_and_known_levels(field: str) -> None:
    """Уровень effort передачи допускает пустое значение и общий allowlist."""
    DecisionModelsConfig.model_validate({field: ''})
    config = DecisionModelsConfig.model_validate({field: 'xhigh'})
    assert getattr(config, field) == 'xhigh'

    with pytest.raises(ValueError, match='gearshift_effort'):
        DecisionModelsConfig.model_validate({field: 'maximum'})


def test_gearshift_thresholds_invariant_and_bounds() -> None:
    """Пороги сложности обязаны удовлетворять 0 <= low < high <= 2."""
    with pytest.raises(ValueError, match='gearshift_low_threshold'):
        DecisionModelsConfig(gearshift_low_threshold=1.5, gearshift_high_threshold=1.5)
    with pytest.raises(ValueError, match='gearshift_low_threshold'):
        DecisionModelsConfig(gearshift_low_threshold=1.8, gearshift_high_threshold=1.2)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(gearshift_low_threshold=-0.1)
    with pytest.raises(ValidationError):
        DecisionModelsConfig(gearshift_high_threshold=2.1)


@pytest.mark.parametrize(
    ('field', 'value'),
    [
        ('gearshift_classify_every_calls', 0),
        ('gearshift_classify_every_calls', 21),
        ('gearshift_min_dwell_calls', -1),
        ('gearshift_min_dwell_calls', 21),
        ('gearshift_max_shifts_per_run', -1),
        ('gearshift_max_shifts_per_run', 21),
        ('gearshift_breaker_repeats', 0),
        ('gearshift_breaker_repeats', 11),
    ],
)
def test_gearshift_limits_are_bounded(field: str, value: int) -> None:
    """Лимиты классификации, dwell, max_shifts и breaker ограничены."""
    with pytest.raises(ValidationError):
        DecisionModelsConfig.model_validate({field: value})


@pytest.mark.parametrize('field', ['autonomy_high_min_confidence', 'autonomy_unattended_min_confidence'])
def test_autonomy_thresholds_are_bounded_and_read_from_env(
    field: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пороги автономии ограничены `0.5..1.0` и читаются из env."""
    with pytest.raises(ValidationError):
        DecisionModelsConfig.model_validate({field: 0.49})
    with pytest.raises(ValidationError):
        DecisionModelsConfig.model_validate({field: 1.01})
    assert getattr(DecisionModelsConfig.model_validate({field: 0.5}), field) == 0.5
    assert getattr(DecisionModelsConfig.model_validate({field: 1.0}), field) == 1.0

    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_HIGH_MIN_CONFIDENCE', '0.92')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_UNATTENDED_MIN_CONFIDENCE', '0.72')
    clear_config_cache()

    config = DecisionModelsConfig.load()

    assert config.autonomy_high_min_confidence == 0.92
    assert config.autonomy_unattended_min_confidence == 0.72


@pytest.mark.parametrize(
    'field',
    ['fork_advisor_min_confidence', 'speculative_fork_adjudication_min_confidence'],
)
def test_fork_thresholds_are_bounded_and_read_from_env(
    field: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пороги ForkAdvisor/арбитража ограничены `0.5..1.0` и читаются из env."""
    with pytest.raises(ValidationError):
        DecisionModelsConfig.model_validate({field: 0.49})
    with pytest.raises(ValidationError):
        DecisionModelsConfig.model_validate({field: 1.01})
    assert getattr(DecisionModelsConfig.model_validate({field: 0.5}), field) == 0.5
    assert getattr(DecisionModelsConfig.model_validate({field: 1.0}), field) == 1.0

    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    monkeypatch.setenv('DECISION_MODELS_FORK_ADVISOR_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_FORK_ADVISOR_MIN_CONFIDENCE', '0.83')
    monkeypatch.setenv('DECISION_MODELS_SPECULATIVE_FORK_ADJUDICATION_MIN_CONFIDENCE', '0.66')
    clear_config_cache()

    config = DecisionModelsConfig.load()

    assert config.fork_advisor_min_confidence == 0.83
    assert config.speculative_fork_adjudication_min_confidence == 0.66
