"""Тесты harness/agents (часть старого монолита)."""

from __future__ import annotations

from typing import Any, cast

import pytest
from deepagents.profiles.harness.harness_profiles import _get_harness_profile
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import AIMessage

from src.agent_core import (
    HarnessConfig,
    ModelFamily,
    ReasoningMode,
    ToolCallFormat,
    ensure_harness_profiles_registered,
)
from src.agent_core.agents.builders import build_main_middlewares
from src.agent_core.agents.settings import AgentCapabilities
from src.agent_core.harness import (
    ThinkMiddleware,
    UnknownHarnessProfileError,
    build_harness_profile_config,
    ensure_model_harness_registered,
    infer_model_family,
    resolve_harness_section,
    resolve_think_settings,
)
from src.agent_core.models.settings import CustomProviderProfile, LLMConfig, LocalProviderProfile
from tests.unit.agent_core._harness_helpers import (
    _harness_config,
    _reset_harness_profiles,
    _ToolSupportingFakeModel,
)


def test_harness_config_load_and_invariants() -> None:
    """Проверить загрузку `config/harness.toml` и валидацию архитектурных инвариантов."""
    cfg = HarnessConfig.load()
    assert cfg.enabled is True
    assert cfg.ollama.family is ModelFamily.QWEN3
    assert cfg.ollama.tool_call_format is ToolCallFormat.HERMES
    assert cfg.ollama.forbid_react_stopwords is True
    assert cfg.mistral.strict_json_schema is True
    assert cfg.codestral.supports_tool_calling is False
    assert cfg.section('mistralai').family is ModelFamily.MISTRAL

    with pytest.raises(UnknownHarnessProfileError):
        cfg.section('non_existent_provider')

    with pytest.raises(ValueError, match='tool_call_format="hermes"'):
        _harness_config(ollama=cfg.ollama.model_copy(update={'tool_call_format': ToolCallFormat.OPENAI_TOOLS}))

    with pytest.raises(ValueError, match='forbid_react_stopwords=True'):
        _harness_config(ollama=cfg.ollama.model_copy(update={'forbid_react_stopwords': False}))

    with pytest.raises(ValueError, match='strict_json_schema=True'):
        _harness_config(mistral=cfg.mistral.model_copy(update={'strict_json_schema': False}))

    with pytest.raises(ValueError, match='supports_tool_calling=False'):
        _harness_config(codestral=cfg.codestral.model_copy(update={'supports_tool_calling': True}))

    with pytest.raises(ValueError, match='не совпадает с именем секции'):
        _harness_config(mistral=cfg.mistral.model_copy(update={'family': ModelFamily.OPENAI_GPT}))


def test_harness_qwen3_rules_apply_by_family_and_ollama_accepts_other_families() -> None:
    """Требования Hermes/ReAct привязаны к family=qwen3, а секция ollama допускает любой family."""
    # Arrange
    cfg = HarnessConfig.load()
    generic_ollama = cfg.ollama.model_copy(
        update={
            'family': ModelFamily.GENERIC,
            'tool_call_format': ToolCallFormat.OPENAI_TOOLS,
            'forbid_react_stopwords': False,
        }
    )

    # Act
    accepted = _harness_config(ollama=generic_ollama)

    # Assert
    assert accepted.ollama.family is ModelFamily.GENERIC

    bad_section = cfg.openai_compatible.model_copy(
        update={
            'family': ModelFamily.QWEN3,
            'tool_call_format': ToolCallFormat.OPENAI_TOOLS,
        }
    )
    with pytest.raises(ValueError, match='tool_call_format="hermes"'):
        _harness_config(openai_compatible=bad_section)


def test_ollama_non_qwen_model_does_not_receive_qwen3_rules() -> None:
    """Не-qwen3 модель на Ollama получает generic-правила без Hermes и запрета ReAct."""
    assert infer_model_family('ollama', 'llama3:8b') is ModelFamily.GENERIC
    section = resolve_harness_section('ollama', 'llama3:8b')
    assert section.family is ModelFamily.GENERIC
    assert section.tool_call_format is ToolCallFormat.OPENAI_TOOLS


@pytest.mark.parametrize(
    ('provider', 'model_name', 'expected_family', 'expected_format', 'expected_reasoning'),
    [
        ('ollama', 'qwen3:8b', ModelFamily.QWEN3, ToolCallFormat.HERMES, ReasoningMode.XML_THINK_TAGS),
        ('ollama', 'llama3:8b', ModelFamily.GENERIC, ToolCallFormat.OPENAI_TOOLS, ReasoningMode.THINK_TOOL),
        (
            'ollama',
            'deepseek-r1:8b',
            ModelFamily.DEEPSEEK_R1,
            ToolCallFormat.OPENAI_TOOLS,
            ReasoningMode.REASONING_CONTENT,
        ),
        (
            'mistral',
            'mistral-large-latest',
            ModelFamily.MISTRAL,
            ToolCallFormat.MISTRAL_STRICT,
            ReasoningMode.THINK_TOOL,
        ),
        ('mistralai', 'codestral-latest', ModelFamily.CODESTRAL, ToolCallFormat.NONE, ReasoningMode.NONE),
        ('openai', 'gpt-4.1-mini', ModelFamily.OPENAI_GPT, ToolCallFormat.OPENAI_TOOLS, ReasoningMode.THINK_TOOL),
        ('openai', 'gpt-5', ModelFamily.OPENAI_REASONING, ToolCallFormat.OPENAI_TOOLS, ReasoningMode.NATIVE_EFFORT),
        ('openai', 'o3-mini', ModelFamily.OPENAI_REASONING, ToolCallFormat.OPENAI_TOOLS, ReasoningMode.NATIVE_EFFORT),
        ('deepseek', 'deepseek-chat', ModelFamily.DEEPSEEK_V3, ToolCallFormat.OPENAI_TOOLS, ReasoningMode.THINK_TOOL),
        (
            'deepseek',
            'deepseek-reasoner',
            ModelFamily.DEEPSEEK_R1,
            ToolCallFormat.OPENAI_TOOLS,
            ReasoningMode.REASONING_CONTENT,
        ),
        ('vllm', 'Qwen/Qwen3-8B', ModelFamily.QWEN3, ToolCallFormat.HERMES, ReasoningMode.XML_THINK_TAGS),
        (
            'openrouter',
            'openai/gpt-oss-120b',
            ModelFamily.OPENAI_GPT,
            ToolCallFormat.OPENAI_TOOLS,
            ReasoningMode.THINK_TOOL,
        ),
        (
            'openrouter',
            'anthropic/claude-sonnet-4-6',
            ModelFamily.CLAUDE,
            ToolCallFormat.ANTHROPIC_TOOL_USE,
            ReasoningMode.EXTENDED_THINKING,
        ),
        (
            'openrouter',
            'moonshotai/kimi-k2',
            ModelFamily.KIMI_K2,
            ToolCallFormat.OPENAI_TOOLS,
            ReasoningMode.REASONING_CONTENT,
        ),
        ('openrouter', 'zhipu/glm-4.5', ModelFamily.GLM_45, ToolCallFormat.OPENAI_TOOLS, ReasoningMode.TOGGLEABLE),
    ],
)
def test_infer_model_family_and_resolve_section(
    provider: str,
    model_name: str,
    expected_family: ModelFamily,
    expected_format: ToolCallFormat,
    expected_reasoning: ReasoningMode,
) -> None:
    """Проверить распознавание семейств моделей и правил `HarnessProfile` для всех провайдеров."""
    assert infer_model_family(provider, model_name) is expected_family
    section = resolve_harness_section(provider, model_name)
    assert section.family is expected_family
    assert section.tool_call_format is expected_format
    assert section.reasoning_mode is expected_reasoning


def test_harness_sections_are_defined_only_by_config_file() -> None:
    """Секции harness объявлены обязательными: Python-дефолтов, дублирующих toml, нет."""
    for field_name in (
        'ollama',
        'mistral',
        'codestral',
        'openai',
        'openai_reasoning',
        'deepseek',
        'deepseek_reasoner',
        'openai_compatible',
    ):
        assert HarnessConfig.model_fields[field_name].is_required()

    cfg = HarnessConfig.load()
    assert set(cfg.sections()) >= {
        'ollama',
        'mistral',
        'codestral',
        'openai',
        'openai_reasoning',
        'deepseek',
        'deepseek_reasoner',
        'openai_compatible',
    }


def test_registered_profile_reflects_changed_config() -> None:
    """После изменения конфигурации профиль перерегистрируется, а не игнорируется молча."""
    _reset_harness_profiles()
    try:
        base = HarnessConfig.load()
        changed = base.model_copy(
            update={
                'ollama': base.ollama.model_copy(update={'system_prompt_suffix': 'NEW-CONFIG-SUFFIX'}),
            }
        )

        ensure_harness_profiles_registered(config=changed, llm_cfg=LLMConfig())

        profile = _get_harness_profile('ollama')
        assert profile is not None
        assert profile.system_prompt_suffix == 'NEW-CONFIG-SUFFIX'
    finally:
        _reset_harness_profiles()


def test_registered_profile_reflects_changed_think_budget() -> None:
    """Изменение think-бюджета в конфиге перерегистрирует middleware, а не теряется."""
    _reset_harness_profiles()
    try:
        base = HarnessConfig.load()
        changed = base.model_copy(
            update={
                'ollama': base.ollama.model_copy(update={'think_max_calls_per_turn': 9}),
            }
        )

        ensure_harness_profiles_registered(config=changed, llm_cfg=LLMConfig())

        profile = _get_harness_profile('ollama')
        assert profile is not None
        think_middleware = next(
            item for item in profile.materialize_extra_middleware() if type(item).__name__ == 'ThinkMiddleware'
        )
        assert isinstance(think_middleware, ThinkMiddleware)
        assert think_middleware.max_calls_per_turn == 9
    finally:
        _reset_harness_profiles()


def test_harness_profile_registration_and_declarative_roundtrip() -> None:
    """Проверить регистрацию `HarnessProfile` в `deepagents` и round-trip `HarnessProfileConfig`."""
    _reset_harness_profiles()
    custom_llm_cfg = LLMConfig(
        ollama=LocalProviderProfile(model='qwen3:8b'),
        custom={
            'vllm': CustomProviderProfile(model='Qwen/Qwen3-8B', base_url='http://localhost:8000/v1'),
            'openrouter': CustomProviderProfile(model='openai/gpt-oss-120b', base_url='https://openrouter.ai/api/v1'),
        },
    )
    registered = ensure_harness_profiles_registered(llm_cfg=custom_llm_cfg)
    for key in (
        'ollama',
        f'ollama:{custom_llm_cfg.ollama.model}',
        'mistral',
        'mistralai',
        'mistral:mistral-large-latest',
        'mistral:codestral-latest',
        'openai',
        'openai:gpt-4.1-mini',
        'deepseek',
        'deepseek:deepseek-chat',
        'deepseek:deepseek-reasoner',
        'vllm:Qwen/Qwen3-8B',
        'openai:Qwen/Qwen3-8B',
        'openrouter:openai/gpt-oss-120b',
    ):
        assert key in registered
        resolved = _get_harness_profile(key)
        assert resolved is not None
        assert 'execute' in resolved.excluded_tools

    # Проверяем, что для `openai:Qwen/Qwen3-8B` (когда vLLM работает через ChatOpenAI)
    # подтянулся именно Hermes-профиль Qwen3, а не дефолтный суффикс OpenAI:
    vllm_profile = _get_harness_profile('openai:Qwen/Qwen3-8B')
    assert vllm_profile is not None
    assert vllm_profile.system_prompt_suffix is not None
    assert 'Hermes tool-calling' in vllm_profile.system_prompt_suffix

    # Проверяем ensure_model_harness_registered на экземпляре фейковой модели:
    fake_m = _ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    resolved_model_prof = ensure_model_harness_registered(fake_m, provider_name='ollama')
    assert resolved_model_prof.system_prompt_suffix is not None
    assert 'Hermes tool-calling' in resolved_model_prof.system_prompt_suffix

    # Проверяем декларативный экспорт/импорт HarnessProfileConfig:
    decl = build_harness_profile_config('mistral', 'mistral-large-latest')
    dumped = decl.to_dict()
    restored = type(decl).from_dict(dumped)
    assert restored == decl


def test_think_override_uses_harness_budgets() -> None:
    """Явный `capabilities.think` меняет только включение, а бюджеты берёт из harness.toml."""
    section = resolve_harness_section('ollama', 'qwen3:8b')
    settings = resolve_think_settings(section)
    stack = build_main_middlewares(AgentCapabilities(think=True), think_settings=settings)
    think = next(item for item in stack if isinstance(item, ThinkMiddleware))

    assert think.enabled is True
    assert think.max_calls_per_turn == section.think_max_calls_per_turn
    assert think.max_thought_chars == section.think_max_thought_chars
    assert think.ack_message == settings.ack_message


def test_registered_profile_removes_excluded_tools_without_restart() -> None:
    """Снятие `excluded_tools` применяется при перерегистрации, а не только при рестарте."""
    _reset_harness_profiles()
    try:
        base = HarnessConfig.load()
        ensure_harness_profiles_registered(config=base, llm_cfg=LLMConfig())
        before = _get_harness_profile('ollama')
        assert before is not None
        assert 'execute' in before.excluded_tools

        changed = base.model_copy(
            update={
                'exclude_execute_by_default': False,
                'ollama': base.ollama.model_copy(update={'excluded_tools': ()}),
            }
        )
        ensure_harness_profiles_registered(config=changed, llm_cfg=LLMConfig())

        after = _get_harness_profile('ollama')
        assert after is not None
        assert after.excluded_tools == frozenset()
    finally:
        _reset_harness_profiles()


def test_registered_profile_removes_excluded_middleware_without_restart() -> None:
    """Снятие `excluded_middleware` также применяется при перерегистрации."""
    _reset_harness_profiles()
    try:
        base = HarnessConfig.load()
        with_middleware = base.model_copy(
            update={
                'ollama': base.ollama.model_copy(update={'excluded_middleware': ('ThinkMiddleware',)}),
            }
        )
        ensure_harness_profiles_registered(config=with_middleware, llm_cfg=LLMConfig())
        before = _get_harness_profile('ollama')
        assert before is not None
        assert 'ThinkMiddleware' in before.excluded_middleware

        without = base.model_copy(
            update={
                'ollama': base.ollama.model_copy(update={'excluded_middleware': ()}),
            }
        )
        ensure_harness_profiles_registered(config=without, llm_cfg=LLMConfig())

        after = _get_harness_profile('ollama')
        assert after is not None
        assert after.excluded_middleware == frozenset()
    finally:
        _reset_harness_profiles()


class _MiddlewareA(AgentMiddleware):
    """Тестовый middleware A для проверки перерегистрации по типу."""


class _MiddlewareB(AgentMiddleware):
    """Тестовый middleware B, который должен исчезнуть после перерегистрации."""


def test_reregistration_drops_previous_extra_middleware() -> None:
    """Повторная регистрация не оставляет middleware прошлой конфигурации."""
    from deepagents import HarnessProfile  # noqa: PLC0415 - импорт рядом с использованием

    from src.agent_core.harness.profiles import _register_profile  # noqa: PLC0415 - внутренняя точка

    _reset_harness_profiles()
    try:
        _register_profile(
            'test-reregister',
            HarnessProfile(extra_middleware=(_MiddlewareA(), _MiddlewareB())),
            fingerprint='first',
        )
        before = _get_harness_profile('test-reregister')
        assert before is not None
        before_seq = cast(
            'tuple[Any, ...]',
            before.extra_middleware() if callable(before.extra_middleware) else before.extra_middleware,
        )
        assert [type(item) for item in before_seq] == [_MiddlewareA, _MiddlewareB]

        _register_profile(
            'test-reregister',
            HarnessProfile(extra_middleware=(_MiddlewareA(),)),
            fingerprint='second',
        )

        after = _get_harness_profile('test-reregister')
        assert after is not None
        after_seq = cast(
            'tuple[Any, ...]',
            after.extra_middleware() if callable(after.extra_middleware) else after.extra_middleware,
        )
        assert [type(item) for item in after_seq] == [_MiddlewareA]
    finally:
        _reset_harness_profiles()


def test_missing_registry_bridge_invalidates_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без pinned-моста fingerprint не обновляется молча: перерегистрация не подтверждена."""
    from deepagents import HarnessProfile  # noqa: PLC0415 - импорт рядом с использованием
    from deepagents.profiles.harness.harness_profiles import _HARNESS_PROFILES  # noqa: PLC0415 - очистка тестового ключа

    from src.agent_core.harness import profiles as profiles_module  # noqa: PLC0415 - внутренний счётчик

    _reset_harness_profiles()
    key = 'test-bridge-missing'
    try:
        monkeypatch.setattr(profiles_module, '_harness_registry', lambda: None)

        # Act
        profiles_module._register_profile(key, HarnessProfile(), fingerprint='fp-without-bridge')

        # Assert: fingerprint инвалидирован, ключ не считается подтверждённым
        assert key not in profiles_module._REGISTERED_PROFILES
        assert key not in profiles_module._BASE_PROFILES
    finally:
        _HARNESS_PROFILES.pop(key, None)
        _reset_harness_profiles()
