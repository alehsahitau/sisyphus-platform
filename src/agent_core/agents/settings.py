"""Спецификации агентов и runtime-настройки core-движка на базе `create_deep_agent`.

Разделение намеренное:

    * `AgentRuntimeConfig` — то, что меняется от окружения к окружению (лимиты,
      `recursion_limit`, дефолты capabilities). Живёт в `BaseAppConfig` с префиксом
      `AGENT_` и файлом `config/agents.toml`.
    * `AgentSpec` / `SubAgentSpec` / `AgentCapabilities` — то, что описывает
      конкретного агента в коде: промпт, инструменты, набор способностей,
      навыки (`skills`), память (`memory`), права ФС (`permissions`) и бэкенд
      (`StateBackend` / `StoreBackend` / `FilesystemBackend`).
      Это не конфиг окружения, поэтому обычные frozen-модели pydantic.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

if TYPE_CHECKING:
    from collections.abc import Iterable

#: Поведение при упоре в лимит вызовов: завершить run либо поднять ошибку.
type LimitExitBehavior = Literal['end', 'error']

#: Режим стрима LangGraph.
type StreamMode = Literal['values', 'updates', 'messages', 'debug']

#: Режим доступности встроенных инструментов `FilesystemMiddleware` из `deepagents`.
type FilesystemToolsMode = Literal['all', 'read_only', 'none']

#: Способ публикации саб-агентов родителю (`task_<name>` инструменты, нативный `task` из `deepagents`, либо оба).
type SubAgentDispatchMode = Literal['tools', 'native', 'both']

#: Режим контекстной изоляции саб-агента в `deepagents` (`isolated` — чистый вход, `fork` — наследование истории).
type SubAgentIsolationMode = Literal['isolated', 'fork']

#: Явный профиль сборки middleware для специализированных субагентов (вместо копирования родителя).
type SubAgentMiddlewareProfile = Literal['subagent', 'reviewer']


#: Последний резерв для графа, собранного вне фабрики (тесты, ручной handle):
#: обычный путь всегда вычисляет бюджет по составу графа (`step_budget`).
FALLBACK_RECURSION_LIMIT = 50


def validate_retryable_tools(retryable_tools: Iterable[str], *, side_effect_tools: Iterable[str]) -> None:
    """Запретить автоматические ретраи инструментов побочного действия.

    Набор side-effect инструментов передаёт composition root (`TOOL_CRITICALITY`,
    MCP write, `interrupt_on`): ядро не должно знать продуктовых имён. Пустой
    набор означает «внешняя классификация не передана» и ничего не запрещает.

    Raises:
        ValueError: Если allow-list пересекается с инструментами побочного действия.
    """
    forbidden = set(retryable_tools) & set(side_effect_tools)
    if forbidden:
        raise ValueError(f'Ретраи side-effect инструментов запрещены: {sorted(forbidden)}')


@dataclass(frozen=True, slots=True)
class StepBudget:
    """Стоимость одной инвокации графа в superstep'ах `recursion_limit`.

    Каждый middleware-хук `before_model`/`after_model` и `before_agent`/
    `after_agent` в LangChain компилируется в отдельный узел графа, то есть
    тратит отдельный шаг; каждый tool call тоже тратит шаг. Поэтому бюджет
    считается по собранному графу, а не по константе.

    Attributes:
        required: Минимальный `recursion_limit`, при котором middleware-бюджеты
            (`model_call_limit`, `tool_call_limit`) успевают сработать раньше
            предохранителя.
        entry_steps: Узлы `before_agent`/`after_agent` (один раз на инвокацию).
        steps_per_turn: `1 + before_model + after_model` — модель плюс её хуки.
        model_call_limit: Бюджет вызовов модели, заложенный в расчёт.
        tool_call_limit: Бюджет tool call'ов, заложенный в расчёт.
        critical_rubric_turns: Дополнительные ходы модели на ревизию после
            критической рубрики; не входят в `model_call_limit`.
    """

    required: int
    entry_steps: int
    steps_per_turn: int
    model_call_limit: int
    tool_call_limit: int
    critical_rubric_turns: int = 0


def step_budget(
    node_names: Iterable[str],
    *,
    model_call_limit: int | None,
    tool_call_limit: int | None,
    critical_rubric_turns: int = 0,
) -> StepBudget:
    """Посчитать минимальный бюджет шагов по составу скомпилированного графа.

    Формула выведена из устройства `langchain.agents.factory`: `model` — шаг,
    каждый `*.before_model`/`*.after_model` — шаг на ход, `*.before_agent`/
    `*.after_agent` — шаг на инвокацию, каждый tool call — шаг. Запас `+1`
    оставляет место финальному шагу после последнего бюджетного вызова.

    Args:
        node_names: Имена узлов `graph.get_graph().nodes`.
        model_call_limit: Предел вызовов модели (`None` — без предела, считается 0).
        tool_call_limit: Предел tool call'ов (`None` — без предела, считается 0).
        critical_rubric_turns: Ходы ревизии критической рубрики сверх бюджета
            модели; расширяют `recursion_limit`, не меняя `model_call_limit`.

    Returns:
        `StepBudget` с обязательным минимумом и составом графа для лога.
    """
    names = tuple(node_names)
    before_model = sum(name.endswith('.before_model') for name in names)
    after_model = sum(name.endswith('.after_model') for name in names)
    before_agent = sum(name.endswith('.before_agent') for name in names)
    after_agent = sum(name.endswith('.after_agent') for name in names)
    steps_per_turn = 1 + before_model + after_model
    entry_steps = before_agent + after_agent
    model_budget = model_call_limit or 0
    tool_budget = tool_call_limit or 0
    rubric_turns = max(0, critical_rubric_turns)
    required = entry_steps + steps_per_turn * (model_budget + 1 + rubric_turns) + tool_budget + 1
    return StepBudget(
        required=required,
        entry_steps=entry_steps,
        steps_per_turn=steps_per_turn,
        model_call_limit=model_budget,
        tool_call_limit=tool_budget,
        critical_rubric_turns=rubric_turns,
    )


class CapabilityDefaults(ConfigSection):
    """Дефолты `AgentCapabilities` из секции `[capabilities]` в `config/agents.toml`.

    Attributes:
        todo_list: Инструмент планирования `write_todos`.
        summarization: Принудительно переопределить порог суммаризации в сообщениях.
        summarization_trigger: Порог срабатывания суммаризации в сообщениях.
        summarization_keep: Сколько последних сообщений сохранять.
        summarization_trigger_fraction: Доля окна модели, запускающая суммаризацию при наличии `max_input_tokens`.
        summarization_keep_fraction: Доля окна модели, остающаяся после суммаризации.
        summarization_truncate_args: Укорачивать старые аргументы инструментов до суммаризации.
        context_editing: Очищать старые результаты инструментов до суммаризации (`ContextEditingMiddleware`).
        context_editing_trigger_fraction: Доля окна модели, запускающая очистку результатов инструментов.
        context_editing_keep: Сколько последних результатов инструментов не очищать.
        model_call_limit: Предел вызовов модели за запуск; `None` — без предела.
        tool_call_limit: Предел вызовов одного инструмента за запуск.
        budget_finalize: Включать финальный synthesis-вызов до жёсткого лимита.
        budget_warn_fraction: Доля лимита вызовов модели для предупреждения (0..1).
        loop_guard: Блокировать повторяющиеся вызовы одного инструмента (`LoopGuardMiddleware`).
        loop_guard_threshold: Число одинаковых вызовов, начиная с которого вызов блокируется.
        max_total_tokens: Мягкий бюджет токенов на запуск; при превышении run помечается `degraded`.
        max_wall_clock_sec: Мягкий бюджет времени на запуск (секунды); при превышении run помечается `degraded`.
        max_cost_usd: Мягкий бюджет стоимости запуска (USD); при превышении run помечается
            `degraded(cost_budget)`. Требует тариф в `config/llm.toml`; без него не применяется.
        model_retries: Повторы вызова модели при ретраебельных ошибках (`ModelRetryMiddleware`).
        tool_retries: Повторы вызова инструмента при транзиентных сбоях (`ToolRetryMiddleware`).
        retryable_tools: Allow-list идемпотентных инструментов для ретраев;
            инструменты побочного действия запрещены валидацией composition root.
        handle_tool_errors: Перехватывать и маскировать ошибки тулов (`ToolErrorMiddleware`).
        allow_external_fallback: Разрешать ли fallback с локального `ollama` в облачные API.
        limit_exit_behavior: Что делать при упоре в лимит.
        filesystem_mode: Режим доступности виртуальной ФС (`all`, `read_only`, `none`).
        allow_shell_execute: Разрешать ли инструмент `execute` (требует sandbox backend).
        general_purpose_subagent: Включать ли встроенного `general-purpose` саб-агента.
        subagent_mode: Способ публикации `SubAgentSpec` (`tools`, `native`, `both`).
        skill_tool_disclosure: Скрывать action-инструменты из `metadata.include_tools`
            скилла до прочтения его `SKILL.md`; выключатель — `AGENT_CAPABILITIES__SKILL_TOOL_DISCLOSURE=false`.
    """

    todo_list: bool = True
    summarization: bool = False
    summarization_trigger: int = Field(default=60, gt=0)
    summarization_keep: int = Field(default=20, gt=0)
    summarization_trigger_fraction: float = Field(default=0.75, gt=0, lt=1)
    summarization_keep_fraction: float = Field(default=0.15, gt=0, lt=1)
    summarization_truncate_args: bool = True
    context_editing: bool = True
    context_editing_trigger_fraction: float = Field(default=0.55, gt=0, lt=1)
    context_editing_keep: int = Field(default=3, ge=1)
    model_call_limit: int | None = Field(default=100, gt=0)
    tool_call_limit: int | None = Field(default=50, gt=0)
    budget_finalize: bool = True
    budget_warn_fraction: float = Field(default=0.75, gt=0, lt=1)
    loop_guard: bool = True
    loop_guard_threshold: int = Field(default=5, ge=2)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_wall_clock_sec: float | None = Field(default=None, gt=0)
    max_cost_usd: float | None = Field(default=None, gt=0)
    model_retries: int = Field(default=2, ge=0)
    tool_retries: int = Field(default=1, ge=0)
    retryable_tools: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    handle_tool_errors: bool = True
    allow_external_fallback: bool = False
    limit_exit_behavior: LimitExitBehavior = 'end'
    filesystem_mode: FilesystemToolsMode = 'read_only'
    allow_shell_execute: bool = False
    general_purpose_subagent: bool = False
    subagent_mode: SubAgentDispatchMode = 'tools'
    skill_tool_disclosure: bool = True

    @model_validator(mode='after')
    def _validate_summarization_fractions(self) -> CapabilityDefaults:
        """Проверить, что после суммаризации остаётся меньше доли порога."""
        if self.summarization_keep_fraction >= self.summarization_trigger_fraction:
            raise ValueError(
                f'summarization_keep_fraction={self.summarization_keep_fraction} должен быть меньше '
                f'summarization_trigger_fraction={self.summarization_trigger_fraction}'
            )
        return self


class DelegationSection(ConfigSection):
    """Тексты и метки делегирования из секции `[delegation]`.

    Attributes:
        tag: Тег спанов Phoenix для запусков саб-агентов.
        tool_description_template: Шаблон описания инструмента `task_<name>`;
            обязан содержать подстановку `{description}`.
        empty_result_message: Ответ родителю, если саб-агент не вернул текста.
    """

    tag: str = Field(default='subagent', min_length=1)
    tool_description_template: str = (
        '{description}\n\n'
        'Делегируй этому саб-агенту законченную подзадачу одним вызовом: он не видит '
        'историю диалога, поэтому в `task` опиши задачу, входные данные и требуемый '
        'формат результата. Вернётся только итоговый ответ саб-агента.'
    )
    empty_result_message: str = Field(default='Саб-агент не вернул текстового результата.', min_length=1)

    @field_validator('tool_description_template')
    @classmethod
    def _has_description_placeholder(cls, value: str) -> str:
        """Проверить наличие подстановки `{description}`."""
        if '{description}' not in value:
            raise ValueError('tool_description_template должен содержать подстановку {description}')
        return value


def runtime_config() -> AgentRuntimeConfig:
    """Вернуть кэшированные runtime-настройки фабрики агентов."""
    return AgentRuntimeConfig.load()


def capability_defaults() -> CapabilityDefaults:
    """Вернуть дефолты способностей из конфига."""
    return runtime_config().capabilities


class SpecModel(BaseModel):
    """База для спек агентов: неизменяемые, строгие, с поддержкой tool-объектов."""

    model_config = ConfigDict(
        frozen=True,
        extra='forbid',
        arbitrary_types_allowed=True,
        validate_default=True,
        str_strip_whitespace=True,
    )


class CriticalRubricPolicy(SpecModel):
    """Фиксированная политика самопроверки критической мутации данных.

    Политика принадлежит коду спеки: клиентский ввод, `RunRequest` и состояние
    графа не могут подменить текст рубрики, список триггерных инструментов или
    число проходов грейдера.

    Attributes:
        rubric: Текст критериев, который видит грейдер.
        trigger_tools: Инструменты мутации, чей успешный применённый результат
            запускает проверку.
        max_iterations: Число проходов грейдера (`>= 2` — первичная оценка,
            не более одной ревизии и финальная оценка).
    """

    rubric: str = Field(min_length=1)
    trigger_tools: tuple[str, ...] = Field(min_length=1)
    max_iterations: int = Field(default=2, ge=2)

    @field_validator('trigger_tools')
    @classmethod
    def _validate_trigger_tools(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Отклонить пустые и повторяющиеся имена триггерных инструментов."""
        if any(not item.strip() for item in value):
            raise ValueError('trigger_tools не должен содержать пустые имена')
        if len(set(value)) != len(value):
            raise ValueError('trigger_tools не должен содержать дубли')
        return value


class AgentCapabilities(SpecModel):
    """Набор способностей глубокого агента (`create_deep_agent`).

    Чистый декларативный Value Object (`SpecModel`): не выполняет дискового или
    env-ввода/вывода при инстанцировании. Дефолты соответствуют секции
    `[capabilities]` в `config/agents.toml`, а runtime-переопределения из
    `AgentRuntimeConfig` накладываются явно при сборке в `build_agent()`.

    Attributes:
        todo_list: Инструмент планирования `write_todos` (`TodoListMiddleware`).
        think: Управление `ThinkMiddleware` (`None` — по `HarnessProfile` провайдера,
            `True` — принудительно включить, `False` — принудительно выключить).
        summarization: Явно переопределить параметры `SummarizationMiddleware`.
        summarization_trigger: Порог срабатывания суммаризации в сообщениях.
        summarization_keep: Сколько последних сообщений сохранять.
        summarization_trigger_fraction: Доля окна модели, запускающая суммаризацию
            при наличии `profile['max_input_tokens']`.
        summarization_keep_fraction: Доля окна модели, остающаяся после суммаризации.
        summarization_truncate_args: Укорачивать старые аргументы инструментов
            до суммаризации (когда профиль модели известен).
        context_editing: Очищать старые результаты инструментов до суммаризации
            (`ContextEditingMiddleware`); требует профиль модели.
        context_editing_trigger_fraction: Доля окна модели, запускающая очистку.
        context_editing_keep: Сколько последних результатов инструментов не очищать.
        summarization_provider: Провайдер модели-суммаризатора; при `None`
            используется модель самого агента.
        model_call_limit: Предел вызовов модели за запуск; `None` — без предела.
        tool_call_limit: Предел вызовов одного инструмента за запуск.
        budget_finalize: Финальный synthesis-вызов до жёсткого лимита
            (`BudgetFinalizeMiddleware`); при исчерпании run получает `degraded`.
        budget_warn_fraction: Доля лимита вызовов модели, на которой добавляется
            эфемерное предупреждение «сузь план и готовь итог».
        loop_guard: Блокировать повторяющиеся вызовы одного инструмента
            (`LoopGuardMiddleware`); причина деградации — `stuck_loop`.
        loop_guard_threshold: Число одинаковых вызовов, начиная с которого
            инструмент блокируется (по умолчанию 5).
        max_total_tokens: Мягкий бюджет токенов на запуск; превышение даёт `degraded`.
        max_wall_clock_sec: Мягкий бюджет времени на запуск; превышение даёт `degraded`.
        max_cost_usd: Мягкий бюджет стоимости запуска в USD; превышение даёт `degraded(cost_budget)`.
        limit_exit_behavior: Что делать при упоре в лимит.
        model_retries: Повторы вызова модели (`ModelRetryMiddleware`).
        tool_retries: Повторы вызова инструмента (`ToolRetryMiddleware`).
        retryable_tools: Allow-list имён идемпотентных инструментов для ретраев;
            пустой кортеж — ретраев инструментов нет. Инструменты побочного
            действия запрещены валидацией по набору, переданному composition root.
        side_effect_tools: Инструменты побочного действия, переданные composition
            root только для валидации `retryable_tools` и политик рантайма.
        handle_tool_errors: Перехватывать ошибки инструментов (`ToolErrorMiddleware`).
        fallback_providers: Имена профилей провайдеров из `LLMConfig` для `ModelFallbackMiddleware`.
        allow_external_fallback: Разрешать ли fallback с локального `ollama` в облачные API.
        filesystem_mode: Режим доступности инструментов виртуальной ФС
            (`'all'`, `'read_only'`, `'none'`).
        allow_shell_execute: Разрешать ли инструмент `execute` (требует sandbox backend).
        general_purpose_subagent: Включать ли встроенного `general-purpose` саб-агента.
        subagent_mode: Способ публикации `SubAgentSpec` (`'tools'`, `'native'`, `'both'`).
        skills: POSIX-пути к директориям навыков для `SkillsMiddleware` в `create_deep_agent`.
        skill_tool_disclosure: Скрывать action-инструменты из `metadata.include_tools`
            скилла до прочтения его `SKILL.md`; выключатель —
            `AGENT_CAPABILITIES__SKILL_TOOL_DISCLOSURE=false`.
        memory: POSIX-пути к файлам памяти (`AGENTS.md`) для `MemoryMiddleware`.
        allow_user_mcp: Подключать ли пользовательские MCP-инструменты к этому
            агенту. `False` — граф собирается только с декларативным набором.
        permissions: Правила `FilesystemPermission` для `FilesystemMiddleware`.
        interrupt_on: Инструменты, требующие подтверждения человеком
            (`{'run_sql': True}`); передаются нативно в `create_deep_agent(interrupt_on=...)`.
        critical_rubric: Фиксированная политика проверки критической мутации;
            `None` — агент не проверяется. Включается флагом
            `AgentRuntimeConfig.critical_rubric_enabled`.
        subagents: Спеки саб-агентов (`SubAgentSpec`).
        extra_middleware: Готовые middleware, добавляемые в стек агента.
    """

    todo_list: bool = True
    think: bool | None = None
    summarization: bool = False
    summarization_trigger: int = Field(default=60, gt=0)
    summarization_keep: int = Field(default=20, gt=0)
    summarization_trigger_fraction: float = Field(default=0.75, gt=0, lt=1)
    summarization_keep_fraction: float = Field(default=0.15, gt=0, lt=1)
    summarization_truncate_args: bool = True
    context_editing: bool = True
    context_editing_trigger_fraction: float = Field(default=0.55, gt=0, lt=1)
    context_editing_keep: int = Field(default=3, ge=1)
    summarization_provider: str | None = None
    model_call_limit: int | None = Field(default=100, gt=0)
    tool_call_limit: int | None = Field(default=50, gt=0)
    budget_finalize: bool = True
    budget_warn_fraction: float = Field(default=0.75, gt=0, lt=1)
    loop_guard: bool = True
    loop_guard_threshold: int = Field(default=5, ge=2)
    max_total_tokens: int | None = Field(default=None, gt=0)
    max_wall_clock_sec: float | None = Field(default=None, gt=0)
    max_cost_usd: float | None = Field(default=None, gt=0)
    limit_exit_behavior: LimitExitBehavior = 'end'
    model_retries: int = Field(default=2, ge=0)
    tool_retries: int = Field(default=1, ge=0)
    retryable_tools: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    #: Набор приходит из composition root; исключается из сериализации, потому
    #: что это внешняя классификация, а не часть декларативной спеки.
    side_effect_tools: tuple[str, ...] = Field(default=(), exclude=True)
    handle_tool_errors: bool = True
    fallback_providers: tuple[str, ...] = ()
    allow_external_fallback: bool = False
    filesystem_mode: FilesystemToolsMode = 'read_only'
    allow_shell_execute: bool = False
    general_purpose_subagent: bool = False
    subagent_mode: SubAgentDispatchMode = 'tools'
    skills: tuple[str, ...] = ()
    skill_tool_disclosure: bool = True
    memory: tuple[str, ...] = ()
    allow_user_mcp: bool = True
    permissions: tuple[Any, ...] = ()
    interrupt_on: dict[str, bool] = Field(default_factory=dict)
    critical_rubric: CriticalRubricPolicy | None = None
    subagents: tuple[SubAgentSpec, ...] = ()
    extra_middleware: tuple[Any, ...] = ()

    @field_validator('skills', 'memory')
    @classmethod
    def _validate_backend_source_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Источники backend-контента — абсолютные POSIX-пути без выхода наверх.

        Опечатка вида `skills/lib` вместо `/skills/lib` не ломается в рантайме
        молча, а валит сборку спеки.
        """
        for source in value:
            if not source.startswith('/') or not source.endswith('/'):
                raise ValueError(f'источник backend-контента должен быть абсолютным POSIX-путём со слэшем: {source!r}')
            if '..' in source.split('/'):
                raise ValueError(f'относительные сегменты в источнике backend-контента запрещены: {source!r}')
        return value

    @model_validator(mode='after')
    def _reject_side_effect_retries(self) -> AgentCapabilities:
        """Запретить автоматические ретраи инструментов с побочными эффектами."""
        validate_retryable_tools(
            self.retryable_tools,
            side_effect_tools=(*self.side_effect_tools, *self.interrupt_on),
        )
        return self

    @field_validator('summarization_keep')
    @classmethod
    def _keep_less_than_trigger(cls, value: int, info: Any) -> int:
        """Проверить, что после суммаризации остаётся меньше, чем порог."""
        trigger = info.data.get('summarization_trigger', 60)
        if value >= trigger:
            raise ValueError(f'summarization_keep={value} должен быть меньше summarization_trigger={trigger}')
        return value

    @model_validator(mode='after')
    def _validate_summarization_fractions(self) -> AgentCapabilities:
        """Проверить, что доля сохранения после суммаризации меньше доли порога."""
        if self.summarization_keep_fraction >= self.summarization_trigger_fraction:
            raise ValueError(
                f'summarization_keep_fraction={self.summarization_keep_fraction} должен быть меньше '
                f'summarization_trigger_fraction={self.summarization_trigger_fraction}'
            )
        return self

    def resolve_with_runtime(
        self,
        runtime: AgentRuntimeConfig,
        *,
        defaults: CapabilityDefaults | None = None,
    ) -> AgentCapabilities:
        """Наложить дефолты на поля, которые не были явно заданы в спеке.

        Args:
            runtime: Runtime-настройки фабрики.
            defaults: Секция дефолтов; при `None` берётся `runtime.capabilities`.
                Субагенты используют отдельную секцию (`subagent_capabilities`),
                чтобы их middleware-бюджеты были сжаты и срабатывали раньше
                предохранителя шагов.
        """
        resolved = defaults or runtime.capabilities
        updates: dict[str, Any] = {}
        for field_name in (
            'todo_list',
            'summarization',
            'summarization_trigger',
            'summarization_keep',
            'summarization_trigger_fraction',
            'summarization_keep_fraction',
            'summarization_truncate_args',
            'context_editing',
            'context_editing_trigger_fraction',
            'context_editing_keep',
            'model_call_limit',
            'tool_call_limit',
            'budget_finalize',
            'budget_warn_fraction',
            'loop_guard',
            'loop_guard_threshold',
            'max_total_tokens',
            'max_wall_clock_sec',
            'max_cost_usd',
            'limit_exit_behavior',
            'model_retries',
            'tool_retries',
            'retryable_tools',
            'required_tools',
            'handle_tool_errors',
            'allow_external_fallback',
            'filesystem_mode',
            'allow_shell_execute',
            'general_purpose_subagent',
            'subagent_mode',
            'skill_tool_disclosure',
        ):
            if field_name not in self.model_fields_set:
                updates[field_name] = getattr(resolved, field_name)
        result = self.model_copy(update=updates) if updates else self
        # `model_copy` не запускает валидаторы: runtime-дефолты из
        # `config/agents.toml` проверяются здесь тем же набором, что передан
        # composition root, иначе ретрай write-инструмента прошёл бы незаметно.
        validate_retryable_tools(
            result.retryable_tools,
            side_effect_tools=(*result.side_effect_tools, *result.interrupt_on),
        )
        return result


class AgentSpec(SpecModel):
    """Декларативное описание агента для сборки через `create_deep_agent`.

    Attributes:
        name: Имя агента; попадает в имя графа и в трейсы Phoenix.
        system_prompt: Системный промпт агента (`USER`-слот перед `BASE` и `SUFFIX`).
        description: Для чего агент нужен; используется в UI и при делегировании.
        provider: Имя профиля провайдера из `LLMConfig`; при `None` берётся
            `default_provider` (локальный сервинг).
        model_params: Переопределения профиля модели (`temperature`, `num_ctx`, ...).
        tools: Прикладные инструменты агента.
        capabilities: Набор способностей (планирование, делегирование, VFS, skills, memory, HITL).
        response_format: Схема структурированного ответа для `create_deep_agent`.
        state_schema: Кастомная схема состояния (подкласс `DeepAgentState`).
        context_schema: Схема неизменяемого runtime-контекста LangGraph.
        backend: Экземпляр `BackendProtocol` (`StateBackend`, `StoreBackend`,
            `FilesystemBackend`, `CompositeBackend`); при `None` создаётся `StateBackend()`.
        debug: Флаг отладочного режима компиляции графа.
        allowed_roles: Роли пользователей, которым доступен агент (`()` — доступен всем).
        tags: Теги, попадающие в спаны Phoenix при каждом запуске.
        metadata: Постоянные метаданные для спанов Phoenix.
    """

    name: str = Field(min_length=1, pattern=r'^[a-z0-9_\-]+$')
    system_prompt: str = Field(min_length=1)
    description: str = ''
    provider: str | None = None
    model_params: dict[str, Any] = Field(default_factory=dict)
    tools: tuple[Any, ...] = ()
    capabilities: AgentCapabilities = Field(default_factory=AgentCapabilities)
    response_format: Any = None
    state_schema: Any = None
    context_schema: Any = None
    backend: Any = None
    debug: bool = False
    allowed_roles: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)


class SubAgentSpec(AgentSpec):
    """Спека саб-агента, публикуемого родителю через `subagents=` (`task`) или `task_<name>`.

    Attributes:
        description: Обязательно: по этому тексту родительский агент решает,
            когда делегировать задачу.
        tool_name: Имя инструмента делегирования; по умолчанию `task_<name>`.
        recursion_limit: Явный предел шагов графа саб-агента; при `None`
            используется бюджет, вычисленный по собранному графу субагента
            (или пол `runtime.subagent_recursion_limit`).
        inherit_tools: Добавлять ли инструменты родителя к собственным.
        inherit_tool_names: Allow-list имён инструментов родителя при `inherit_tools=True`
            (пустой кортеж — не наследовать ничего); защищает от передачи write-инструментов.
        mode: Режим контекста (`'isolated'` — чистый вход, `'fork'` — продолжение истории родителя).
        middleware_profile: Именованный профиль сборки middleware субагента
            (`'subagent'`, `'reviewer'`, `'sql_analyst'`, `'custom'`), чтобы
            субагент получал собственные политики вместо копирования родительских.
    """

    description: str = Field(min_length=1)
    tool_name: str | None = None
    recursion_limit: int | None = Field(default=None, gt=0)
    inherit_tools: bool = False
    inherit_tool_names: tuple[str, ...] = ()
    mode: SubAgentIsolationMode = 'isolated'
    middleware_profile: SubAgentMiddlewareProfile = 'subagent'

    @model_validator(mode='after')
    def _validate_reviewer_tools(self) -> SubAgentSpec:
        """Запретить write-инструменты в allow-list ревьюера."""
        if self.middleware_profile == 'reviewer':
            side_effect_tools = {*self.capabilities.side_effect_tools, *self.capabilities.interrupt_on}
            forbidden = side_effect_tools & set(self.inherit_tool_names)
            if forbidden:
                raise ValueError(f'Ревьюер не может наследовать write-инструменты: {sorted(forbidden)}')
        return self

    def resolve_recursion_limit(self, runtime: AgentRuntimeConfig, *, derived: int | None = None) -> int:
        """Вернуть предел шагов саб-агента с учётом бюджета его графа.

        Приоритет: явный `recursion_limit` спеки → `derived` (бюджет
        скомпилированного графа саб-агента) → `runtime.subagent_recursion_limit`
        → последний резерв для handle вне фабрики.
        """
        if self.recursion_limit is not None:
            return self.recursion_limit
        if derived is not None:
            return derived
        if runtime.subagent_recursion_limit is not None:
            return runtime.subagent_recursion_limit
        return FALLBACK_RECURSION_LIMIT

    @property
    def delegation_tool_name(self) -> str:
        """Имя инструмента делегирования (`tool_name` либо `task_<name>`)."""
        return self.tool_name or f'task_{self.name}'


AgentCapabilities.model_rebuild()
AgentSpec.model_rebuild()
SubAgentSpec.model_rebuild()


class AgentRuntimeConfig(BaseAppConfig):
    """Runtime-настройки core-движка агентов (`config/agents.toml`, префикс `AGENT_`)."""

    model_config = BaseAppConfig.build_config(env_prefix='AGENT_')

    config_files: ClassVar[tuple[str, ...]] = ('config/agents.toml',)

    recursion_limit: int | None = Field(default=None, gt=0)
    subagent_recursion_limit: int | None = Field(default=None, gt=0)
    max_subagent_depth: int = Field(default=2, ge=0)
    default_provider: str | None = None
    tracing: bool = True
    critical_rubric_enabled: bool = False
    capture_prompt_in_metadata: bool = True
    stream_default: StreamMode = 'values'
    capabilities: CapabilityDefaults = CapabilityDefaults()
    subagent_capabilities: CapabilityDefaults = CapabilityDefaults(model_call_limit=15, tool_call_limit=10)
    delegation: DelegationSection = DelegationSection()
    subagent_prompts: dict[str, str] = Field(default_factory=dict)

    def check_invariants(self) -> None:
        """Проверить согласованность runtime-настроек."""
        if (
            self.recursion_limit is not None
            and self.subagent_recursion_limit is not None
            and self.subagent_recursion_limit > self.recursion_limit
        ):
            raise ValueError(
                f'subagent_recursion_limit={self.subagent_recursion_limit} '
                f'не может превышать recursion_limit={self.recursion_limit}'
            )

        for name, section in (
            ('capabilities', self.capabilities),
            ('subagent_capabilities', self.subagent_capabilities),
        ):
            if section.summarization_keep >= section.summarization_trigger:
                raise ValueError(
                    f'{name}.summarization_keep={section.summarization_keep} должен быть меньше '
                    f'{name}.summarization_trigger={section.summarization_trigger}'
                )
            if section.summarization_keep_fraction >= section.summarization_trigger_fraction:
                raise ValueError(
                    f'{name}.summarization_keep_fraction={section.summarization_keep_fraction} должен быть меньше '
                    f'{name}.summarization_trigger_fraction={section.summarization_trigger_fraction}'
                )
