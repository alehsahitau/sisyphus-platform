"""Сборка и регистрация `HarnessProfile` (`deepagents`) под провайдеров репозитория.

Модуль соединяет декларативный `HarnessConfig` (`config/harness.toml`) и профили
моделей из `LLMConfig` (`config/llm.toml`) с реестром `deepagents.profiles`:

    * распознаёт семейство модели (`ModelFamily`) по паре `(provider, model_name)`,
      включая модели за OpenAI-совместимыми шлюзами (`vllm` с `Qwen/Qwen3-8B`,
      `openrouter` с `openai/gpt-oss-120b`, `claude`, `kimi-k2`, `glm-4.5`);
    * строит рантайм-экземпляр `deepagents.HarnessProfile` (и сериализуемый
      `HarnessProfileConfig`) со связкой `ToolSchemaSanitizerMiddleware`,
      `ReasoningProtocolMiddleware` и `ThinkMiddleware`;
    * идемпотентно регистрирует профили в `deepagents` через
      `register_harness_profile` под каноническими ключами провайдеров и моделей
      (`ollama`, `ollama:qwen3:8b`, `mistral`, `mistralai`,
      `mistral:mistral-large-latest`, `mistral:codestral-latest`, `openai`,
      `openai:gpt-4.1-mini`, `deepseek`, `deepseek:deepseek-chat`,
      `deepseek:deepseek-reasoner`, а также `openai:<custom_model>` для
      шлюзов на базе `ChatOpenAI`).
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from deepagents import (
    GeneralPurposeSubagentProfile,
    HarnessProfile,
    HarnessProfileConfig,
    register_harness_profile,
)

from src.agent_core.harness.middleware import (
    ReasoningContentPassbackMiddleware,
    ReasoningProtocolMiddleware,
    ToolSchemaSanitizerMiddleware,
)
from src.agent_core.harness.reasoning import ReasoningEffortMiddleware
from src.agent_core.harness.settings import (
    HarnessConfig,
    ModelFamily,
    ProviderHarnessSection,
    ReasoningMode,
    ToolCallFormat,
    harness_config,
)
from src.agent_core.harness.think import ThinkMiddleware, ThinkSettings
from src.agent_core.models.settings import LLMConfig
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from langchain.agents.middleware.types import AgentMiddleware
    from langchain_core.language_models import BaseChatModel

_log = get_logger(__name__)

#: Отпечатки зарегистрированных профилей: ключ -> fingerprint декларативной части.
#: Позволяет заметить изменение `config/harness.toml` без рестарта процесса.
_REGISTERED_PROFILES: dict[str, str] = {}

#: Разрешён ли `execute` в профилях: включает composition root только при
#: собранном sandbox-backend; иначе reasoning-семейства скрывают shell.
_SHELL_EXECUTE_ALLOWED: bool = False


def set_shell_execute_allowed(enabled: bool) -> bool:
    """Разрешить/запретить `execute` в harness-профилях; вернуть прежнее значение.

    Профили регистрируются глобально на процесс, поэтому смена флага входит в
    fingerprint и при следующей сборке перерегистрирует затронутые профили.
    Вызывающий composition root сам сбрасывает кэш графов, если значение
    изменилось.
    """
    global _SHELL_EXECUTE_ALLOWED  # noqa: PLW0603 - процессный флаг сборки профилей
    previous = _SHELL_EXECUTE_ALLOWED
    _SHELL_EXECUTE_ALLOWED = bool(enabled)
    return previous


#: Базовый профиль ключа до первой регистрации из этого модуля. При повторной
#: регистрации от него отсчитывается merge, поэтому снятые middleware не
#: остаются от прошлой конфигурации, а чужие/встроенные — сохраняются.
_BASE_PROFILES: dict[str, HarnessProfile | None] = {}

#: Регулярное выражение для распознавания reasoning-моделей OpenAI (o1, o3, o4, gpt-5).
_OPENAI_REASONING_RE: re.Pattern[str] = re.compile(r'(?:^|/|:)(?:o[134](?:-[a-z0-9]+)?|gpt-5(?:[.\-][a-z0-9]+)*)$')

#: Семейства, которым нужен passback `reasoning_content` в запрос.
_PASSBACK_FAMILIES: frozenset[ModelFamily] = frozenset(
    {
        ModelFamily.DEEPSEEK_V3,
        ModelFamily.DEEPSEEK_R1,
        ModelFamily.DEEPSEEK_V4,
        ModelFamily.KIMI_K2,
        ModelFamily.KIMI_K3,
        ModelFamily.GLM_45,
        ModelFamily.GLM_53,
    }
)


def _model_params(model: BaseChatModel) -> dict[str, Any]:
    """Вернуть `ls_*`-параметры модели через публичный контракт LangChain."""
    getter = getattr(model, '_get_ls_params', None)
    if callable(getter):
        try:
            params = getter()
        except TypeError:
            params = None
        if isinstance(params, dict):
            return params
    return {}


def _model_identifier(model: BaseChatModel) -> str | None:
    """Определить идентификатор модели для ключа harness-профиля."""
    params = _model_params(model)
    for key in ('ls_model_name', 'model_name', 'model'):
        value = params.get(key)
        if isinstance(value, str) and value:
            return value
    for attr in ('model_name', 'model'):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(model).__name__


def _model_provider(model: BaseChatModel) -> str | None:
    """Определить провайдера модели для ключа harness-профиля."""
    value = _model_params(model).get('ls_provider')
    return value if isinstance(value, str) and value else None


def infer_model_family(provider: str | None, model_name: str | None = None) -> ModelFamily:
    """Определить семейство LLM по имени провайдера и идентификатору модели.

    Сначала анализируется идентификатор модели (так как за `ollama`, `vllm` или
    `openrouter` могут стоять `qwen3`, `deepseek-r1`, `codestral`, `claude`,
    `kimi-k2`, `glm-4.5`), затем — имя провайдера из `LLMConfig`. Имя `ollama`
    семейство не задаёт: локальный сервинг отдаёт любую модель.

    Args:
        provider: Имя провайдера (`ollama`, `mistral`, `openai`, `deepseek`, ...).
        model_name: Идентификатор модели (`qwen3:8b`, `mistral-large-latest`, ...).

    Returns:
        Распознанное значение `ModelFamily`.
    """
    norm_model = (model_name or '').strip().lower()
    norm_provider = (provider or '').strip().lower()

    family_from_model = _infer_from_model_name(norm_model)
    if family_from_model is not None:
        return family_from_model

    provider_map: dict[str, ModelFamily] = {
        'mistral': ModelFamily.MISTRAL,
        'mistralai': ModelFamily.MISTRAL,
        'codestral': ModelFamily.CODESTRAL,
        'openai': ModelFamily.OPENAI_GPT,
        'openai_reasoning': ModelFamily.OPENAI_REASONING,
        'deepseek': ModelFamily.DEEPSEEK_V3,
        'deepseek_reasoner': ModelFamily.DEEPSEEK_R1,
        'anthropic': ModelFamily.CLAUDE,
        'claude': ModelFamily.CLAUDE,
        'kimi': ModelFamily.KIMI_K2,
        'glm': ModelFamily.GLM_45,
    }
    return provider_map.get(norm_provider, ModelFamily.GENERIC)


#: Таблица подстрок для распознавания семейства модели по её идентификатору.
_MODEL_TOKEN_RULES: tuple[tuple[tuple[str, ...], ModelFamily], ...] = (
    (('codestral',), ModelFamily.CODESTRAL),
    (('qwen3', 'qwen-3', 'qwq'), ModelFamily.QWEN3),
    (('deepseek-v4', 'deepseek-v4.1', 'deepseek-v4-pro'), ModelFamily.DEEPSEEK_V4),
    (('deepseek-reasoner', 'deepseek-r1', ':r1'), ModelFamily.DEEPSEEK_R1),
    (('deepseek',), ModelFamily.DEEPSEEK_V3),
    (('gpt-4', 'gpt-oss', 'gpt-3.5'), ModelFamily.OPENAI_GPT),
    (('mistral', 'ministral', 'pixtral', 'magistral'), ModelFamily.MISTRAL),
    (('claude',), ModelFamily.CLAUDE),
    (('kimi-k3',), ModelFamily.KIMI_K3),
    (('kimi', 'moonshot'), ModelFamily.KIMI_K2),
    (('glm-5.3', 'glm-5-3'), ModelFamily.GLM_53),
    (('glm-4', 'glm-5', 'glm4'), ModelFamily.GLM_45),
)


def _infer_from_model_name(norm_model: str) -> ModelFamily | None:
    """Распознать `ModelFamily` по нормализованному имени модели."""
    if not norm_model:
        return None
    if _OPENAI_REASONING_RE.search(norm_model) and 'codex' not in norm_model:
        return ModelFamily.OPENAI_REASONING
    for tokens, family in _MODEL_TOKEN_RULES:
        if any(token in norm_model for token in tokens):
            return family
    return None


def resolve_harness_section(
    provider: str | None,
    model_name: str | None = None,
    *,
    config: HarnessConfig | None = None,
) -> ProviderHarnessSection:
    """Подобрать секцию правил `ProviderHarnessSection` для провайдера и модели.

    Args:
        provider: Имя профиля провайдера или вида провайдера.
        model_name: Идентификатор модели (опционально).
        config: Экземпляр `HarnessConfig`; при `None` загружается `harness_config()`.

    Returns:
        Провалидированная секция `ProviderHarnessSection` с учётом семейства модели.
    """
    cfg = config or harness_config()
    family = infer_model_family(provider, model_name)

    family_to_section: dict[ModelFamily, ProviderHarnessSection] = {
        ModelFamily.QWEN3: cfg.ollama,
        ModelFamily.MISTRAL: cfg.mistral,
        ModelFamily.CODESTRAL: cfg.codestral,
        ModelFamily.OPENAI_GPT: cfg.openai,
        ModelFamily.OPENAI_REASONING: cfg.openai_reasoning,
        ModelFamily.DEEPSEEK_V3: cfg.deepseek,
        ModelFamily.DEEPSEEK_R1: cfg.deepseek_reasoner,
    }
    if cfg.claude is not None:
        family_to_section[ModelFamily.CLAUDE] = cfg.claude
    if cfg.kimi_k3 is not None:
        family_to_section[ModelFamily.KIMI_K3] = cfg.kimi_k3
    if cfg.glm_53 is not None:
        family_to_section[ModelFamily.GLM_53] = cfg.glm_53
    if cfg.deepseek_v4 is not None:
        family_to_section[ModelFamily.DEEPSEEK_V4] = cfg.deepseek_v4
    mapped = family_to_section.get(family)
    if mapped is not None and mapped.family is family:
        return mapped

    if family is ModelFamily.CLAUDE:
        return cfg.openai_compatible.model_copy(
            update={
                'family': ModelFamily.CLAUDE,
                'tool_call_format': ToolCallFormat.ANTHROPIC_TOOL_USE,
                'reasoning_mode': ReasoningMode.EXTENDED_THINKING,
                'strict_json_schema': False,
                'forbid_react_stopwords': False,
                'strip_think_tags': False,
                'preserve_reasoning_content': True,
            }
        )

    if family is ModelFamily.KIMI_K2:
        return cfg.openai_compatible.model_copy(
            update={
                'family': ModelFamily.KIMI_K2,
                'tool_call_format': ToolCallFormat.OPENAI_TOOLS,
                'reasoning_mode': ReasoningMode.REASONING_CONTENT,
                'preserve_reasoning_content': True,
            }
        )

    if family is ModelFamily.GLM_45:
        return cfg.openai_compatible.model_copy(
            update={
                'family': ModelFamily.GLM_45,
                'tool_call_format': ToolCallFormat.OPENAI_TOOLS,
                'reasoning_mode': ReasoningMode.TOGGLEABLE,
                'strip_think_tags': True,
                'preserve_reasoning_content': True,
            }
        )

    norm_provider = (provider or '').strip().lower()
    section = cfg.sections().get(norm_provider)
    if section is not None and (not (model_name or '').strip() or section.family is family):
        return section
    return cfg.openai_compatible


def resolve_think_settings(
    section: ProviderHarnessSection,
    *,
    config: HarnessConfig | None = None,
) -> ThinkSettings:
    """Вернуть бюджеты `think` из harness-секции.

    Args:
        section: Секция правил провайдера/семейства.
        config: Конфигурация `HarnessConfig`.

    Returns:
        Бюджеты, которые использует переопределяющий `ThinkMiddleware`.
    """
    cfg = config or harness_config()
    return ThinkSettings(
        max_calls_per_turn=section.think_max_calls_per_turn,
        max_thought_chars=section.think_max_thought_chars,
        ack_message=cfg.think.ack_message,
    )


def build_harness_middleware_factory(
    section: ProviderHarnessSection,
    *,
    provider: str | None = None,
    config: HarnessConfig | None = None,
) -> Callable[[], Sequence[AgentMiddleware[Any, Any, Any]]]:
    """Создать фабрику `extra_middleware` для `deepagents.HarnessProfile`.

    Фабрика возвращает новые экземпляры middleware на каждый собираемый стек
    (основной агент, `general-purpose` и декларативные саб-агенты), исключая
    разделение мутабельного состояния между графами.

    Args:
        section: Секция правил провайдера/семейства.
        provider: Имя профиля провайдера для manual capability lookup.
        config: Конфигурация `HarnessConfig`.

    Returns:
        Функция без аргументов, создающая список `AgentMiddleware`.
    """
    cfg = config or harness_config()
    think_enabled = cfg.think.enabled and section.think_enabled and section.supports_tool_calling
    think_calls = section.think_max_calls_per_turn if think_enabled else 0
    think_chars = section.think_max_thought_chars
    ack_msg = cfg.think.ack_message
    strict_rejection = cfg.strict_codestral_tool_rejection

    def _factory() -> Sequence[AgentMiddleware[Any, Any, Any]]:
        stack: list[AgentMiddleware[Any, Any, Any]] = [
            ToolSchemaSanitizerMiddleware(
                supports_tool_calling=section.supports_tool_calling,
                strict_json_schema=section.strict_json_schema,
                forbid_react_stopwords=section.forbid_react_stopwords,
                strict_rejection=strict_rejection,
            ),
        ]
        if section.strip_think_tags or section.preserve_reasoning_content:
            stack.append(
                ReasoningProtocolMiddleware(
                    strip_think_tags=section.strip_think_tags,
                    preserve_reasoning_content=section.preserve_reasoning_content,
                )
            )
        if section.preserve_reasoning_content and section.family in _PASSBACK_FAMILIES:
            stack.append(ReasoningContentPassbackMiddleware())
        if think_enabled and think_calls > 0:
            stack.append(
                ThinkMiddleware(
                    enabled=True,
                    max_calls_per_turn=think_calls,
                    max_thought_chars=think_chars,
                    ack_message=ack_msg,
                )
            )
        if cfg.apply_run_reasoning:
            stack.append(ReasoningEffortMiddleware(provider_hint=provider))
        return stack

    return _factory


def build_harness_profile_config(
    provider: str | None,
    model_name: str | None = None,
    *,
    config: HarnessConfig | None = None,
) -> HarnessProfileConfig:
    """Построить декларативный `HarnessProfileConfig` (`deepagents`) для сериализации.

    Args:
        provider: Имя провайдера.
        model_name: Идентификатор модели.
        config: Конфигурация `HarnessConfig`.

    Returns:
        Экземпляр `HarnessProfileConfig` (совместимый с YAML/JSON/TOML-экспортом `deepagents`).
    """
    cfg = config or harness_config()
    section = resolve_harness_section(provider, model_name, config=cfg)
    excluded = set(section.excluded_tools)
    if cfg.exclude_execute_by_default:
        excluded.add('execute')
    if _SHELL_EXECUTE_ALLOWED:
        excluded.discard('execute')

    return HarnessProfileConfig(
        base_system_prompt=section.base_system_prompt,
        system_prompt_suffix=section.system_prompt_suffix or None,
        tool_description_overrides=dict(section.tool_description_overrides),
        excluded_tools=frozenset(excluded),
        excluded_middleware=frozenset(section.excluded_middleware),
        general_purpose_subagent=GeneralPurposeSubagentProfile(
            enabled=section.enable_general_purpose_subagent,
        ),
    )


def build_harness_profile(
    provider: str | None,
    model_name: str | None = None,
    *,
    config: HarnessConfig | None = None,
) -> HarnessProfile:
    """Построить рантайм-профиль `deepagents.HarnessProfile` для провайдера/модели.

    Args:
        provider: Имя провайдера (`ollama`, `mistral`, `openai`, `deepseek`, ...).
        model_name: Идентификатор модели (`qwen3:8b`, `mistral-large-latest`, ...).
        config: Конфигурация `HarnessConfig`.

    Returns:
        Готовый к регистрации экземпляр `deepagents.HarnessProfile`.
    """
    cfg = config or harness_config()
    if not cfg.enabled:
        excluded = frozenset({'execute'}) if cfg.exclude_execute_by_default else frozenset()
        if _SHELL_EXECUTE_ALLOWED:
            excluded = frozenset()
        return HarnessProfile(
            excluded_tools=excluded,
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        )

    section = resolve_harness_section(provider, model_name, config=cfg)
    declarative = build_harness_profile_config(provider, model_name, config=cfg)

    return HarnessProfile(
        base_system_prompt=declarative.base_system_prompt,
        system_prompt_suffix=declarative.system_prompt_suffix,
        tool_description_overrides=declarative.tool_description_overrides,
        excluded_tools=declarative.excluded_tools,
        excluded_middleware=declarative.excluded_middleware,
        extra_middleware=build_harness_middleware_factory(
            section,
            provider=provider,
            config=cfg,
        ),
        general_purpose_subagent=declarative.general_purpose_subagent,
    )


def _config_fingerprint(cfg: HarnessConfig, provider: str | None, model_name: str | None) -> str:
    """Вернуть отпечаток конфигурации, из которой строится профиль.

    В отпечаток входит вся секция провайдера/семейства (включая `think`-бюджеты
    и флаги middleware) и глобальные переключатели harness.
    """
    section = resolve_harness_section(provider, model_name, config=cfg)
    return repr(
        (
            section.model_dump(mode='json'),
            cfg.think.model_dump(mode='json'),
            cfg.enabled,
            cfg.exclude_execute_by_default,
            _SHELL_EXECUTE_ALLOWED,
            cfg.strict_codestral_tool_rejection,
            cfg.apply_run_reasoning,
        )
    )


def _harness_registry() -> dict[str, HarnessProfile] | None:
    """Вернуть внутренний реестр профилей `deepagents`, загрузив встроенные.

    Публичного API снятия профиля нет, поэтому замена опирается на внутренний
    реестр. Встроенные профили загружаются до снимка базы: иначе первая
    регистрация запомнит `None` и повторная потеряет базовые значения.
    """
    try:
        from deepagents.profiles.harness.harness_profiles import (  # noqa: PLC0415 - публичного API нет
            _HARNESS_PROFILES,
            _ensure_harness_profiles_loaded,
        )
    except (ImportError, AttributeError) as exc:  # pragma: no cover - защита от смены внутреннего API deepagents
        _log.warning(
            'реестр harness deepagents недоступен, перерегистрация профиля требует рестарта',
            extra={'error_type': type(exc).__name__},
        )
        return None
    _ensure_harness_profiles_loaded()
    return _HARNESS_PROFILES


def _replace_excluded_sets(key: str, profile: HarnessProfile) -> None:
    """Заменить `excluded_tools`/`excluded_middleware` после merge.

    `deepagents` объединяет множества при повторной регистрации, поэтому снятие
    исключения иначе не применяется без рестарта. Остальные поля остаются
    результатом merge.
    """
    stored_registry = _harness_registry()
    if stored_registry is None:
        return
    stored = stored_registry.get(key)
    if stored is None:
        return
    updated = stored
    if stored.excluded_tools != profile.excluded_tools:
        updated = replace(updated, excluded_tools=profile.excluded_tools)
    if stored.excluded_middleware != profile.excluded_middleware:
        updated = replace(updated, excluded_middleware=profile.excluded_middleware)
    if updated is not stored:
        stored_registry[key] = updated


def _register_profile(key: str, profile: HarnessProfile, *, fingerprint: str) -> None:
    """Зарегистрировать профиль и запомнить отпечаток его конфигурации.

    Повторная регистрация с тем же отпечатком пропускается. Перед новой
    регистрацией профиль откатывается к снимку, снятому до первой регистрации:
    `deepagents` объединяет `extra_middleware` по типу, и без отката middleware
    прошлой конфигурации остались бы в стеке. `excluded_tools`/`excluded_middleware`
    после merge принудительно приводятся к новому набору.
    """
    if _REGISTERED_PROFILES.get(key) == fingerprint:
        return
    registry = _harness_registry()
    if registry is None:
        register_harness_profile(key, profile)
        _REGISTERED_PROFILES[key] = fingerprint
        return
    if key in _BASE_PROFILES:
        base = _BASE_PROFILES[key]
        if base is None:
            registry.pop(key, None)
        else:
            registry[key] = base
    else:
        _BASE_PROFILES[key] = registry.get(key)
    register_harness_profile(key, profile)
    _replace_excluded_sets(key, profile)
    _REGISTERED_PROFILES[key] = fingerprint


def ensure_harness_profiles_registered(
    *,
    config: HarnessConfig | None = None,
    llm_cfg: LLMConfig | None = None,
) -> tuple[str, ...]:
    """Идемпотентно зарегистрировать `HarnessProfile` для всех провайдеров репозитория.

    Регистрирует как базовые ключи провайдеров (`ollama`, `mistral`, `mistralai`,
    `openai`, `deepseek`, `openai_compatible`), так и точные ключи `provider:model`
    из `LLMConfig` (включая `custom`-шлюзы `openrouter`, `vllm` и спец-модели
    `codestral`, `deepseek-reasoner`).

    Args:
        config: Конфигурация `HarnessConfig`; при `None` загружается `HarnessConfig.load()`.
        llm_cfg: Конфигурация `LLMConfig`; при `None` загружается `LLMConfig.load()`.

    Returns:
        Кортеж зарегистрированных ключей в реестре `deepagents`.
    """
    cfg = config or harness_config()
    resolved_llm = llm_cfg or LLMConfig.load()

    provider_entries: tuple[tuple[str, str | None], ...] = (
        ('ollama', resolved_llm.ollama.model),
        ('mistral', resolved_llm.mistral.model),
        ('mistralai', resolved_llm.mistral.model),
        ('openai', resolved_llm.openai.model),
        ('deepseek', resolved_llm.deepseek.model),
        ('openai_compatible', None),
    )
    for provider_key, default_model in provider_entries:
        base_profile = build_harness_profile(provider_key, None, config=cfg)
        _register_profile(
            provider_key,
            base_profile,
            fingerprint=_config_fingerprint(cfg, provider_key, None),
        )
        if default_model:
            exact_profile = build_harness_profile(provider_key, default_model, config=cfg)
            _register_profile(
                f'{provider_key}:{default_model}',
                exact_profile,
                fingerprint=_config_fingerprint(cfg, provider_key, default_model),
            )

    # Специализированные модели, требующие отличного от дефолта провайдера поведения:
    special_specs: tuple[tuple[str, str], ...] = (
        ('mistral', 'codestral-latest'),
        ('mistralai', 'codestral-latest'),
        ('deepseek', 'deepseek-reasoner'),
        ('ollama', 'deepseek-r1:8b'),
        ('openai', 'gpt-5'),
        ('openai', 'o3-mini'),
        ('openai', 'Qwen/Qwen3-8B'),
        ('openai', 'openai/gpt-oss-120b'),
    )
    for prov, model_id in special_specs:
        _register_profile(
            f'{prov}:{model_id}',
            build_harness_profile(prov, model_id, config=cfg),
            fingerprint=_config_fingerprint(cfg, prov, model_id),
        )

    # Кастомные OpenAI-совместимые шлюзы из `config/llm.toml` (например, openrouter, vllm):
    for custom_name, custom_profile in resolved_llm.custom.items():
        custom_harness = build_harness_profile(custom_name, custom_profile.model, config=cfg)
        custom_fingerprint = _config_fingerprint(cfg, custom_name, custom_profile.model)
        _register_profile(custom_name, custom_harness, fingerprint=custom_fingerprint)
        _register_profile(f'{custom_name}:{custom_profile.model}', custom_harness, fingerprint=custom_fingerprint)
        # `build_openai_compatible` создаёт `ChatOpenAI`, поэтому `_get_ls_params()`
        # репортит `ls_provider='openai'`: регистрируем `openai:<model>`, чтобы
        # `_harness_profile_for_model` нашёл точный профиль.
        _register_profile(
            f'openai:{custom_profile.model}',
            custom_harness,
            fingerprint=_config_fingerprint(cfg, 'openai', custom_profile.model),
        )

    return tuple(sorted(_REGISTERED_PROFILES))


def ensure_model_harness_registered(
    model: BaseChatModel,
    *,
    provider_name: str | None = None,
    config: HarnessConfig | None = None,
) -> HarnessProfile:
    """Разрешить и зарегистрировать `HarnessProfile` для конкретного экземпляра `BaseChatModel`.

    Вызывается перед передачей модели в `create_deep_agent(model=...)`, чтобы
    гарантировать точное совпадение ключа `f"{ls_provider}:{model_id}"` во
    внутреннем резолвере `deepagents`.

    Args:
        model: Инициализированный экземпляр `BaseChatModel`.
        provider_name: Имя профиля провайдера из `AgentSpec` / `LLMConfig`.
        config: Конфигурация `HarnessConfig`.

    Returns:
        Разрешённый экземпляр `HarnessProfile`.
    """
    cfg = config or harness_config()
    ensure_harness_profiles_registered(config=cfg)

    ls_provider = _model_provider(model)
    model_id = _model_identifier(model)
    effective_provider = provider_name or ls_provider or 'openai_compatible'

    profile = build_harness_profile(effective_provider, model_id, config=cfg)

    fingerprint = _config_fingerprint(cfg, effective_provider, model_id)
    if ls_provider and model_id:
        _register_profile(f'{ls_provider}:{model_id}', profile, fingerprint=fingerprint)
    if provider_name and model_id:
        _register_profile(
            f'{provider_name.strip().lower()}:{model_id}',
            profile,
            fingerprint=_config_fingerprint(cfg, provider_name, model_id),
        )
    if ls_provider and ls_provider not in _REGISTERED_PROFILES:
        _register_profile(ls_provider, profile, fingerprint=fingerprint)

    _log.debug(
        'профиль harness разрешён для модели',
        extra={
            'provider': effective_provider,
            'ls_provider': ls_provider,
            'model': model_id,
            'family': infer_model_family(effective_provider, model_id).value,
        },
    )
    return profile
