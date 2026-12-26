"""Конфигурация `HarnessProfile` под провайдеров и семейства моделей репозитория.

Модуль связывает провайдеров из `LLMConfig` (`ollama`, `mistral`, `openai`,
`deepseek`, `openai_compatible` / `custom`) с декларативными правилами
поведения агентного рантайма (`create_deep_agent` из `deepagents`):

    * `ollama` (opt-in локальный сервинг; семейство определяет модель) — для
      `qwen3` Hermes tool-calling, запрет текстового ReAct со стоп-словами
      внутри `<think>`, очистка XML-тегов `<think>`/`<thinking>`, ограниченный
      `num_ctx` (`4096..8192`);
    * `mistral` (`mistral-large-latest`, `codestral`) — строгая нормализация
      JSON Schema Draft-07 с `additionalProperties: false`, блокировка
      вызова инструментов для `codestral`;
    * `openai` (`gpt-4.1-mini`, `gpt-5*`, `o1`/`o3`/`o4-mini`) — параллельные
      tool-вызовы, гигиена `write_todos`, сохранение reasoning items;
    * `deepseek` (`deepseek-chat` / V3 и `deepseek-reasoner` / R1) — строгий
      JSON `tool_calls`, извлечение `<thinking>` и перенос `reasoning_content`;
    * `openai_compatible` (`openrouter`, `vllm`, `kimi-k2`, `glm-4.5`, `claude`) —
      адаптивный резолвинг правил по семейству модели за шлюзом.
"""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar, Literal

from pydantic import Field

from src.agent_core.harness.errors import UnknownHarnessProfileError
from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection


class ModelFamily(StrEnum):
    """Семейство LLM, определяющее протокол tool-calling и reasoning."""

    QWEN3 = 'qwen3'
    MISTRAL = 'mistral'
    CODESTRAL = 'codestral'
    OPENAI_GPT = 'openai_gpt'
    OPENAI_REASONING = 'openai_reasoning'
    DEEPSEEK_V3 = 'deepseek_v3'
    DEEPSEEK_R1 = 'deepseek_r1'
    CLAUDE = 'claude'
    KIMI_K2 = 'kimi_k2'
    KIMI_K3 = 'kimi_k3'
    GLM_45 = 'glm_45'
    GLM_53 = 'glm_53'
    DEEPSEEK_V4 = 'deepseek_v4'
    GENERIC = 'generic'


class ToolCallFormat(StrEnum):
    """Формат протокола вызова инструментов для семейства модели."""

    HERMES = 'hermes'
    MISTRAL_STRICT = 'mistral_strict'
    OPENAI_TOOLS = 'openai_tools'
    ANTHROPIC_TOOL_USE = 'anthropic_tool_use'
    NONE = 'none'


class ReasoningMode(StrEnum):
    """Режим рассуждений (reasoning) и рефлексии между вызовами инструментов."""

    NONE = 'none'
    THINK_TOOL = 'think_tool'
    XML_THINK_TAGS = 'xml_think_tags'
    REASONING_CONTENT = 'reasoning_content'
    NATIVE_EFFORT = 'native_effort'
    EXTENDED_THINKING = 'extended_thinking'
    TOGGLEABLE = 'toggleable'


class ThinkSection(ConfigSection):
    """Настройки по умолчанию для инструмента рефлексии `think` (`ThinkMiddleware`).

    Бюджеты `think` живут в секции провайдера (`think_max_calls_per_turn`,
    `think_max_thought_chars` в `ProviderHarnessSection`): одна глобальная пара
    не может описывать разные семейства моделей.

    Attributes:
        enabled: Включён ли `ThinkMiddleware` по умолчанию.
        ack_message: Короткое подтверждение в `ToolMessage`, возвращаемое модели.
    """

    enabled: bool = True
    ack_message: str = Field(
        default='Размышление зафиксировано. Переходи к следующему действию или итоговому ответу.',
        min_length=1,
    )


#: Бюджет вызовов `think` на один ход: то же значение использует middleware.
THINK_MAX_CALLS_PER_TURN = 4

#: Предел длины одной заметки `think`: то же значение использует middleware.
THINK_MAX_THOUGHT_CHARS = 2000


class ProviderHarnessSection(ConfigSection):
    """Декларативные правила `HarnessProfile` для провайдера или семейства моделей.

    Attributes:
        family: Семейство LLM (`qwen3`, `mistral`, `codestral`, `openai_gpt`, ...).
        tool_call_format: Протокол tool-calling (`hermes`, `mistral_strict`, `openai_tools`, `none`).
        reasoning_mode: Режим рассуждений (`xml_think_tags`, `think_tool`, `native_effort`, ...).
        supports_tool_calling: Поддерживает ли модель вызов инструментов.
        strict_json_schema: Требуется ли строгая Draft-07 схема с `additionalProperties: false`.
        forbid_react_stopwords: Запрещать ли текстовые ReAct-стоп-слова (`Observation:`).
        strip_think_tags: Вырезать ли сырые теги `<think>`/`<thinking>` из `AIMessage.content`.
        preserve_reasoning_content: Сохранять ли `reasoning_content` в `additional_kwargs`.
        think_enabled: Включать ли `ThinkMiddleware` для этого профиля.
        think_max_calls_per_turn: Бюджет вызовов `think` на один ход пользователя.
        think_max_thought_chars: Лимит символов одной заметки `thought`.
        excluded_tools: Инструменты, скрываемые на уровне профиля провайдера.
        excluded_middleware: Имена middleware, исключаемых из стека `create_deep_agent`.
        enable_general_purpose_subagent: Автоматически добавлять ли `general-purpose` саб-агента.
        base_system_prompt: Опциональная замена базового системного промпта (`BASE` слот).
        system_prompt_suffix: Дополнение в конец системного промпта (`SUFFIX` слот).
        tool_description_overrides: Переопределения описаний инструментов по их именам.
        prompt_cache_mode: Режим prompt caching (`auto`/`off`/`anthropic_ephemeral`/`openai_cache_key`).
        prompt_cache_ttl: TTL ephemeral-кэша Anthropic (`5m`/`1h`).
        prompt_cache_min_tokens: Минимальный приблизительный размер стабильного префикса для кэша.
        prompt_cache_user_prefix_enabled: Разрешить cache-breakpoint на стабильной границе
            пользовательской истории (opt-in; по умолчанию пользовательский контент не кэшируется).
    """

    family: ModelFamily = ModelFamily.GENERIC
    tool_call_format: ToolCallFormat = ToolCallFormat.OPENAI_TOOLS
    reasoning_mode: ReasoningMode = ReasoningMode.THINK_TOOL
    supports_tool_calling: bool = True
    strict_json_schema: bool = False
    forbid_react_stopwords: bool = False
    strip_think_tags: bool = False
    preserve_reasoning_content: bool = False
    think_enabled: bool = True
    think_max_calls_per_turn: int = Field(default=THINK_MAX_CALLS_PER_TURN, ge=0)
    think_max_thought_chars: int = Field(default=THINK_MAX_THOUGHT_CHARS, gt=0)
    excluded_tools: tuple[str, ...] = ('execute',)
    excluded_middleware: tuple[str, ...] = ()
    enable_general_purpose_subagent: bool = False
    base_system_prompt: str | None = None
    system_prompt_suffix: str = ''
    tool_description_overrides: dict[str, str] = Field(default_factory=dict)
    prompt_cache_mode: Literal['auto', 'off', 'anthropic_ephemeral', 'openai_cache_key'] = 'auto'
    prompt_cache_ttl: Literal['5m', '1h'] = '5m'
    prompt_cache_min_tokens: int = Field(default=1024, gt=0)
    prompt_cache_user_prefix_enabled: bool = False


class HarnessConfig(BaseAppConfig):
    """Конфигурация слоя `HarnessProfile` (`config/harness.toml`, префикс `HARNESS_`).

    Attributes:
        enabled: Глобальный флаг активации профилей адаптации.
        exclude_execute_by_default: Скрывать ли инструмент `execute` по умолчанию.
        strict_codestral_tool_rejection: Поднимать ли исключение при передаче tools в `Codestral`.
        apply_run_reasoning: Применять ли выбранный на запуск reasoning через middleware.
        think: Глобальные настройки `ThinkMiddleware`.
        ollama: Профиль для локального сервинга Ollama (opt-in; допускает любое `family`).
        mistral: Профиль для Mistral AI (`mistral-large-latest`).
        codestral: Профиль для моделей семейства Codestral.
        openai: Профиль для OpenAI (`gpt-4.1-mini`, `gpt-4o`).
        openai_reasoning: Профиль для reasoning-серии OpenAI (`gpt-5*`, `o1`/`o3`/`o4`).
        deepseek: Профиль для DeepSeek V3 (`deepseek-chat`).
        deepseek_reasoner: Профиль для DeepSeek R1 (`deepseek-reasoner`).
        claude: Профиль для Claude за OpenAI-совместимым шлюзом.
        kimi_k3: Профиль для Kimi K3 (`reasoning_content` вместо `think`).
        glm_53: Профиль для GLM 5.3.
        deepseek_v4: Профиль для DeepSeek V4.
        openai_compatible: Базовый профиль для OpenAI-совместимых шлюзов (`custom`).
    """

    model_config = BaseAppConfig.build_config(env_prefix='HARNESS_')

    config_files: ClassVar[tuple[str, ...]] = ('config/harness.toml',)

    enabled: bool = True
    exclude_execute_by_default: bool = True
    strict_codestral_tool_rejection: bool = False
    apply_run_reasoning: bool = True
    think: ThinkSection = Field(default_factory=ThinkSection)
    ollama: ProviderHarnessSection
    mistral: ProviderHarnessSection
    codestral: ProviderHarnessSection
    openai: ProviderHarnessSection
    openai_reasoning: ProviderHarnessSection
    deepseek: ProviderHarnessSection
    deepseek_reasoner: ProviderHarnessSection
    claude: ProviderHarnessSection | None = None
    kimi_k3: ProviderHarnessSection | None = None
    glm_53: ProviderHarnessSection | None = None
    deepseek_v4: ProviderHarnessSection | None = None
    openai_compatible: ProviderHarnessSection

    def sections(self) -> dict[str, ProviderHarnessSection]:
        """Вернуть словарь всех именованных секций профилей.

        Returns:
            Словарь `ключ -> ProviderHarnessSection`, включая алиас `mistralai`.
        """
        return {
            'ollama': self.ollama,
            'mistral': self.mistral,
            'mistralai': self.mistral,
            'codestral': self.codestral,
            'openai': self.openai,
            'openai_reasoning': self.openai_reasoning,
            'deepseek': self.deepseek,
            'deepseek_reasoner': self.deepseek_reasoner,
            'claude': self.claude or self.openai_compatible,
            'kimi_k3': self.kimi_k3 or self.openai_compatible,
            'glm_53': self.glm_53 or self.openai_compatible,
            'deepseek_v4': self.deepseek_v4 or self.deepseek,
            'openai_compatible': self.openai_compatible,
        }

    def section(self, name: str) -> ProviderHarnessSection:
        """Вернуть секцию правил по имени провайдера или подпрофиля.

        Args:
            name: Имя секции (`ollama`, `mistral`, `mistralai`, `openai`, `deepseek`, ...).

        Returns:
            Соответствующий экземпляр `ProviderHarnessSection`.

        Raises:
            UnknownHarnessProfileError: Если секция не найдена.
        """
        normalized = name.strip().lower()
        mapping = self.sections()
        if normalized not in mapping:
            raise UnknownHarnessProfileError(normalized, tuple(mapping))
        return mapping[normalized]

    def check_invariants(self) -> None:
        """Проверить архитектурные инварианты правил `HarnessProfile`.

        `family` в секции определяет, какой протокол она описывает: от него
        зависит passback `reasoning_content` и атрибуты спанов. Правила
        семейства `qwen3` обязательны в любой секции, объявившей это семейство;
        секция `ollama` может описывать любое семейство.

        Raises:
            ValueError: При нарушении обязательных ограничений провайдеров или
                несоответствии `family` имени секции.
        """
        for section_name in (
            'ollama',
            'mistral',
            'codestral',
            'openai',
            'openai_reasoning',
            'deepseek',
            'deepseek_reasoner',
            'claude',
            'kimi_k3',
            'glm_53',
            'deepseek_v4',
            'openai_compatible',
        ):
            section = getattr(self, section_name, None)
            if section is None or section.family is not ModelFamily.QWEN3:
                continue
            if section.tool_call_format is not ToolCallFormat.HERMES:
                raise ValueError(
                    f'Секция {section_name!r} (семейство qwen3) обязана использовать tool_call_format="hermes"'
                )
            if not section.forbid_react_stopwords:
                raise ValueError(
                    f'Секция {section_name!r} (семейство qwen3) обязана запрещать ReAct stop-слова '
                    '(forbid_react_stopwords=True)'
                )
        if not self.mistral.strict_json_schema:
            raise ValueError('Профиль mistral обязан требовать strict_json_schema=True (additionalProperties: false)')
        if self.codestral.supports_tool_calling:
            raise ValueError('Профиль codestral не поддерживает вызов инструментов (supports_tool_calling=False)')

        expected_family = {
            'mistral': ModelFamily.MISTRAL,
            'codestral': ModelFamily.CODESTRAL,
            'openai': ModelFamily.OPENAI_GPT,
            'openai_reasoning': ModelFamily.OPENAI_REASONING,
            'deepseek': ModelFamily.DEEPSEEK_V3,
            'deepseek_reasoner': ModelFamily.DEEPSEEK_R1,
            'claude': ModelFamily.CLAUDE,
            'kimi_k3': ModelFamily.KIMI_K3,
            'glm_53': ModelFamily.GLM_53,
            'deepseek_v4': ModelFamily.DEEPSEEK_V4,
        }
        for name, family in expected_family.items():
            section = getattr(self, name)
            if section is not None and section.family is not family:
                raise ValueError(f'Секция {name!r}: family={section.family.value!r} не совпадает с именем секции')


def harness_config() -> HarnessConfig:
    """Вернуть кэшированный экземпляр `HarnessConfig`.

    Returns:
        Единый на процесс экземпляр `HarnessConfig`.
    """
    return HarnessConfig.load()
