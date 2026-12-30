"""Спецификации агентов и runtime-настройки core-движка на базе `create_deep_agent`.

Разделение намеренное:

    * `AgentRuntimeConfig` — то, что меняется от окружения к окружению (лимиты,
      `recursion_limit`, дефолты capabilities). Живёт в `BaseAppConfig` с префиксом
      `AGENT_` и файлом `config/agents.toml`.
    * `AgentSpec` / `PreActionReviewerSpec` / `AsyncSubAgentSpec` /
      `AgentCapabilities` — то, что описывает конкретного агента в коде:
      промпт, инструменты, набор способностей, навыки (`skills`), память
      (`memory`), права ФС (`permissions`) и бэкенд (`StateBackend` /
      `StoreBackend` / `FilesystemBackend`).
      Это не конфиг окружения, поэтому обычные frozen-модели pydantic.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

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

#: Явный профиль сборки middleware для воркеров и ревьюеров (вместо копирования родителя).
type SubAgentMiddlewareProfile = Literal['subagent', 'reviewer']

#: Режим хвоста после суммаризации: `lean` ограничивает дословный хвост бюджетом
#: токенов и сокращает старые `ToolMessage`, `legacy` сохраняет прежнее поведение.
type TailMode = Literal['legacy', 'lean']

#: Политика записи checkpoint LangGraph: `sync` ждёт до следующего шага, `async` пишет фоном,
#: `exit` сохраняет только при завершении.
type CheckpointDurability = Literal['async', 'sync', 'exit']

#: Значения политики durability в порядке документации.
CHECKPOINT_DURABILITY_MODES: tuple[CheckpointDurability, ...] = ('async', 'sync', 'exit')

#: Дефолт durability: неблокирующая запись сохраняет прежнее поведение запусков.
DEFAULT_CHECKPOINT_DURABILITY: CheckpointDurability = 'async'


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


def validate_inherited_tool_names(inherit_tool_names: Iterable[str], *, capabilities: Any) -> None:
    """Запретить наследование side-effect/interrupt инструментов любым субагентом.

    Raises:
        ValueError: Если allow-list наследования пересекается с tool-политикой.
    """
    side_effect_tools = {*capabilities.side_effect_tools, *capabilities.interrupt_on}
    forbidden = side_effect_tools & set(inherit_tool_names)
    if forbidden:
        raise ValueError(f'Субагент не может наследовать write-инструменты: {sorted(forbidden)}')


def checkpoint_durability_of(handle: Any) -> CheckpointDurability:
    """Вернуть effective durability handle; отсутствие поля означает дефолт `async`.

    Агент с async-делегированием обязан работать в режиме `sync`: иначе ACK
    доставки мог бы обогнать запись checkpoint, а повтор узла модели после
    падения создал бы вторую задачу с новым `tool_call_id`.

    Raises:
        ValueError: Если поле handle содержит недопустимый режим или async-агенту
            выбран не `sync`.
    """
    raw = getattr(handle, 'checkpoint_durability', DEFAULT_CHECKPOINT_DURABILITY)
    if isinstance(raw, str) and raw in CHECKPOINT_DURABILITY_MODES:
        durability = cast('CheckpointDurability', raw)
        if getattr(handle, 'requires_sync_checkpoint', False) and durability != 'sync':
            raise ValueError(
                f'агент с async-делегированием требует checkpoint_durability=sync; получено {durability!r}'
            )
        return durability
    allowed = ', '.join(CHECKPOINT_DURABILITY_MODES)
    raise ValueError(f'checkpoint_durability handle должен быть одним из {allowed}; получено {raw!r}')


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
        context_editing_clear_tool_inputs: Удалять аргументы исходного tool call при очистке его результата.
        model_call_limit: Предел вызовов модели за запуск; `None` — без предела.
        tool_call_limit: Предел вызовов одного инструмента за запуск (по умолчанию 200).
        budget_finalize: Включать финальный synthesis-вызов до жёсткого лимита.
        budget_warn_fraction: Доля лимита вызовов модели для предупреждения (0..1).
        loop_guard: Блокировать повторяющиеся вызовы одного инструмента (`LoopGuardMiddleware`);
            первый блок восстанавливаем, второй помечает `stuck_loop`.
        loop_guard_threshold: Число одинаковых вызовов, начиная с которого вызов блокируется
            (по умолчанию 10).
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
    """

    todo_list: bool = True
    summarization: bool = False
    summarization_trigger: int = Field(default=60, gt=0)
    summarization_keep: int = Field(default=20, gt=0)
    summarization_trigger_fraction: float = Field(default=0.8, gt=0, lt=1)
    summarization_keep_fraction: float = Field(default=0.15, gt=0, lt=1)
    summarization_truncate_args: bool = True
    context_editing: bool = True
    context_editing_trigger_fraction: float = Field(default=0.35, gt=0, lt=1)
    context_editing_keep: int = Field(default=3, ge=1)
    context_editing_clear_tool_inputs: bool = True
    model_call_limit: int | None = Field(default=100, gt=0)
    tool_call_limit: int | None = Field(default=200, gt=0)
    budget_finalize: bool = True
    budget_warn_fraction: float = Field(default=0.75, gt=0, lt=1)
    loop_guard: bool = True
    loop_guard_threshold: int = Field(default=10, ge=2)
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

    @model_validator(mode='after')
    def _validate_summarization_fractions(self) -> CapabilityDefaults:
        """Проверить, что после суммаризации остаётся меньше доли порога."""
        if self.summarization_keep_fraction >= self.summarization_trigger_fraction:
            raise ValueError(
                f'summarization_keep_fraction={self.summarization_keep_fraction} должен быть меньше '
                f'summarization_trigger_fraction={self.summarization_trigger_fraction}'
            )
        return self


#: Единый экземпляр дефолтов для фабрик middleware и builder-ов (не читает env/TOML).
CAPABILITY_DEFAULTS: CapabilityDefaults = CapabilityDefaults()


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


class PreActionReviewPolicy(SpecModel):
    """Фиксированная политика предварительного ревью действия до HITL.

    Политика принадлежит коду спеки: модель и клиентский ввод не выбирают
    ревьюера, список триггерных инструментов и глубину ревизий. Проверка
    предложенного, ещё не подтверждённого действия выражена детерминированно:
    ревью запускается для каждого триггерного tool call до паузы HITL, без
    вероятностного гейта.

    Attributes:
        trigger_tools: Имена инструментов, вызовы которых требуют ревью.
        reviewer: Имя изолированного ревьюера из `pre_action_reviewers`.
        max_revisions: Сколько раз модель может переработать ответ после
            `RISK` (`0..2`); после исчерпания предложение уходит в HITL как есть.
        timeout_sec: Предел времени одного вызова ревьюера.
    """

    trigger_tools: tuple[str, ...] = Field(min_length=1)
    reviewer: str = Field(min_length=1)
    max_revisions: int = Field(default=1, ge=0, le=2)
    timeout_sec: float = Field(default=60, gt=0)

    @field_validator('trigger_tools')
    @classmethod
    def _validate_trigger_tools(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Отклонить пустые и повторяющиеся имена триггерных инструментов."""
        if any(not item.strip() for item in value):
            raise ValueError('trigger_tools не должен содержать пустые имена')
        if len(set(value)) != len(value):
            raise ValueError('trigger_tools не должен содержать дубли')
        return value

    @field_validator('reviewer')
    @classmethod
    def _validate_reviewer(cls, value: str) -> str:
        """Отклонить пустое имя ревьюера."""
        if not value.strip():
            raise ValueError('reviewer не должен быть пустым')
        return value


class AgentCapabilities(CapabilityDefaults):
    """Набор способностей глубокого агента (`create_deep_agent`).

    Runtime-дефолты (`todo_list`, лимиты, ретраи, суммаризация, ФС-режим и
    остальные поля `CapabilityDefaults`) наследуются от `CapabilityDefaults` —
    единственного источника значений по умолчанию. Здесь объявлены только
    поля, которых нет в секции `[capabilities]`, плюс валидаторы и проекция
    runtime-дефолтов (`resolve_with_runtime`).

    Чистый декларативный Value Object (`SpecModel`): не выполняет дискового или
    env-ввода/вывода при инстанцировании. Дефолты соответствуют секции
    `[capabilities]` в `config/agents.toml`, а runtime-переопределения из
    `AgentRuntimeConfig` накладываются явно при сборке в `build_agent()`.

    Attributes:
        think: Управление `ThinkMiddleware` (`None` — по `HarnessProfile` провайдера,
            `True` — принудительно включить, `False` — принудительно выключить).
        summarization_provider: Провайдер модели-суммаризатора; при `None`
            используется модель самого агента.
        side_effect_tools: Инструменты побочного действия, переданные composition
            root только для валидации `retryable_tools` и политик рантайма.
        fallback_providers: Имена профилей провайдеров из `LLMConfig` для `ModelFallbackMiddleware`.
        skills: POSIX-пути к директориям навыков для `SkillsMiddleware` в `create_deep_agent`.
        memory: POSIX-пути к файлам памяти (`AGENTS.md`) для `MemoryMiddleware`.
        allow_user_mcp: Подключать ли пользовательские MCP-инструменты к этому
            агенту. `False` — граф собирается только с декларативным набором.
        user_memory: Монтировать ли read-only `/memory/` пользователя при
            включённой файловой памяти (`FileMemoryConfig.enabled`). При
            выключенном флаге настройка не действует.
        user_skills: Монтировать ли read-only `/skills/user/` пользователя и
            добавлять источник `/skills/user/` в `SkillsMiddleware` при
            активных пользовательских скиллах. При выключенном флаге источник
            и маршрут отсутствуют.
        product_memory: Добавлять ли read-only ядро продуктовой памяти в
            системный промпт при активной `FileMemoryPolicy.product_memory`.
        permissions: Правила `FilesystemPermission` для `FilesystemMiddleware`.
        interrupt_on: Инструменты, требующие подтверждения человеком
            (`{'run_sql': True}`); передаются нативно в `create_deep_agent(interrupt_on=...)`.
        critical_rubric: Фиксированная политика проверки критической мутации данных;
            `None` — агент не проверяется. Включается флагом
            `AgentRuntimeConfig.critical_rubric_enabled`.
        pre_action_review: Политика ревью предлагаемых действий до HITL;
            `None` — ревью выключено.
        pre_action_reviewers: Изолированные спеки ревьюеров для
            `pre_action_review`; не публикуются как инструменты делегирования.
        async_subagents: Спеки фоновых воркеров (`AsyncSubAgentSpec`); при
            непустом наборе агент получает `DurableSubAgentMiddleware`.
        extra_middleware: Готовые middleware, добавляемые в стек агента.
        tail_mode: Режим дословного хвоста после сжатия (`lean` по умолчанию).
        min_tail_user_messages: Минимум последних реальных `HumanMessage`, которые
            `lean`-хвост оставляет дословно даже сверх токенного бюджета.
        memory_flush_enabled: Разрешать тихий pre-compaction flush в inbox памяти
            при наличии `MiddlewareDependencies.memory_flush`.
        memory_flush_lead_fraction: Насколько раньше порога суммаризации (доля окна)
            срабатывает memoryFlush.
        prepare_ahead_enabled: Опционально готовить черновик сводки заранее
            (фоново, дефолт выключен; применяется только при неизменном диапазоне).
    """

    model_config = ConfigDict(**SpecModel.model_config)

    think: bool | None = None
    summarization_provider: str | None = None
    #: Набор приходит из composition root; исключается из сериализации, потому
    #: что это внешняя классификация, а не часть декларативной спеки.
    side_effect_tools: tuple[str, ...] = Field(default=(), exclude=True)
    fallback_providers: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    memory: tuple[str, ...] = ()
    allow_user_mcp: bool = True
    user_memory: bool = False
    user_skills: bool = False
    product_memory: bool = False
    permissions: tuple[Any, ...] = ()
    interrupt_on: dict[str, bool] = Field(default_factory=dict)
    critical_rubric: CriticalRubricPolicy | None = None
    pre_action_review: PreActionReviewPolicy | None = None
    pre_action_reviewers: tuple[PreActionReviewerSpec, ...] = ()
    async_subagents: tuple[AsyncSubAgentSpec, ...] = ()
    extra_middleware: tuple[Any, ...] = ()
    tail_mode: TailMode = 'lean'
    min_tail_user_messages: int = Field(default=2, ge=1)
    memory_flush_enabled: bool = True
    memory_flush_lead_fraction: float = Field(default=0.05, ge=0, lt=1)
    prepare_ahead_enabled: bool = False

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

    def resolve_with_runtime(
        self,
        runtime: AgentRuntimeConfig,
        *,
        defaults: CapabilityDefaults | None = None,
    ) -> AgentCapabilities:
        """Наложить дефолты на поля, которые не были явно заданы в спеке.

        Runtime-поля выводятся из `CapabilityDefaults.model_fields`: новый дефолт
        нельзя забыть добавить в ручной список проекции.

        Args:
            runtime: Runtime-настройки фабрики.
            defaults: Секция дефолтов; при `None` берётся `runtime.capabilities`.
                Ревьюеры и воркеры могут задать явные бюджеты в своей спеке.
        """
        resolved = defaults or runtime.capabilities
        updates: dict[str, Any] = {
            field_name: getattr(resolved, field_name)
            for field_name in CapabilityDefaults.model_fields
            if field_name not in self.model_fields_set
        }
        result = self.model_copy(update=updates) if updates else self
        # `model_copy` не запускает валидаторы: runtime-дефолты из
        # `config/agents.toml` проверяются здесь тем же набором, что передан
        # composition root, иначе ретрай write-инструмента прошёл бы незаметно.
        validate_retryable_tools(
            result.retryable_tools,
            side_effect_tools=(*result.side_effect_tools, *result.interrupt_on),
        )
        return result

    @model_validator(mode='after')
    def _validate_pre_action_reviewers(self) -> AgentCapabilities:
        """Проверить связь политики ревью с объявленными ревьюерами."""
        names = [reviewer.name for reviewer in self.pre_action_reviewers]
        if len(set(names)) != len(names):
            raise ValueError('имена pre_action_reviewers не уникальны')
        if self.pre_action_review is not None and self.pre_action_review.reviewer not in names:
            raise ValueError(
                f'pre_action_review.reviewer={self.pre_action_review.reviewer!r} отсутствует в pre_action_reviewers'
            )
        return self

    @model_validator(mode='after')
    def _validate_async_subagents(self) -> AgentCapabilities:
        """Проверить уникальность имён и типов async-воркеров."""
        if not self.async_subagents:
            return self
        names = [item.name for item in self.async_subagents]
        if len(set(names)) != len(names):
            raise ValueError('имена async_subagents не уникальны')
        agent_types = [item.agent_type for item in self.async_subagents]
        if len(set(agent_types)) != len(agent_types):
            raise ValueError('типы async_subagents не уникальны')
        return self


class AgentSpec(SpecModel):
    """Декларативное описание агента для сборки через `create_deep_agent`.

    Attributes:
        name: Имя агента; попадает в имя графа и в трейсы Phoenix.
        system_prompt: Системный промпт агента (`USER`-слот перед `BASE` и `SUFFIX`).
        description: Для чего агент нужен; используется в UI и при ревью.
        provider: Имя профиля провайдера из `LLMConfig`; при `None` берётся
            `default_provider` (локальный сервинг).
        model_params: Переопределения профиля модели (`temperature`, `num_ctx`, ...).
        tools: Прикладные инструменты агента.
        capabilities: Набор способностей (планирование, VFS, skills, memory, HITL).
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
    #: Runtime-резолв промпта (например, продуктовая память) для трейсинга;
    #: в сериализацию спеки не входит.
    resolved_prompt_template: Any = Field(default=None, exclude=True, repr=False)


class PreActionReviewerSpec(AgentSpec):
    """Спека изолированного ревьюера предлагаемого действия до HITL.

    Ревьюер не публикуется как инструмент делегирования и собирается в
    отдельный граф `create_agent`: получает только собственный промпт,
    разрешённые read-only инструменты родителя и структурный `ReviewReport`.

    Attributes:
        description: Назначение ревьюера для трейсинга и документации.
        inherit_tools: Добавлять ли разрешённые инструменты родителя.
        inherit_tool_names: Allow-list имён инструментов родителя при
            `inherit_tools=True` (пустой кортеж — не наследовать ничего).
        middleware_profile: Профиль сборки middleware ревьюера.
    """

    description: str = Field(min_length=1)
    inherit_tools: bool = False
    inherit_tool_names: tuple[str, ...] = ()
    middleware_profile: SubAgentMiddlewareProfile = 'reviewer'

    @model_validator(mode='after')
    def _validate_inherited_tools(self) -> PreActionReviewerSpec:
        """Запретить write/interrupt-инструменты в allow-list наследования ревьюера."""
        validate_inherited_tool_names(self.inherit_tool_names, capabilities=self.capabilities)
        return self


class AsyncSubAgentSpec(AgentSpec):
    """Спека фонового воркера, исполняемого durable-запуском `app.runs`.

    Воркер не создаёт HITL, вложенных делегирований и не получает
    пользовательский MCP или продуктовые write-инструменты. Внутренний id
    воркера в реестре может содержать точку (`subagent.code_worker`), а
    инструменты фонового делегирования адресуют его коротким `agent_type`.

    Attributes:
        description: Обязательное описание для выбора типа задачи моделью.
        workspace_access: Правило записи воркера в workspace родителя.
        update_strategy: `interrupt` отменяет текущий запуск при уточнении,
            `enqueue` дорабатывает текущий и запускает новое поколение после.
        deadline_sec: Срок задачи по умолчанию для этого воркера.
        middleware_profile: Профиль сборки middleware воркера.
        sandbox_side_effect_tools: Явный allow-list side-effect инструментов,
            которым разрешено работать только внутри sandbox задачи (например,
            графики и экспорт в `/workspace/tasks/{task_id}`). Инструменты
            остаются в `capabilities.side_effect_tools` для ретраев, loop guard
            и HITL-политики; поле лишь не даёт валидатору спутать их с
            побочным write-инструментом.
    """

    name: str = Field(min_length=1, pattern=r'^[a-z0-9_\-\.]+$')
    description: str = Field(min_length=1)
    workspace_access: Literal['none', 'artifacts', 'exclusive'] = 'none'
    update_strategy: Literal['interrupt', 'enqueue'] = 'interrupt'
    deadline_sec: int = Field(default=900, gt=0)
    middleware_profile: SubAgentMiddlewareProfile = 'subagent'
    sandbox_side_effect_tools: tuple[str, ...] = ()

    @property
    def agent_type(self) -> str:
        """Короткое имя типа задачи без внутреннего префикса `subagent.`."""
        return self.name.removeprefix('subagent.')

    def _sandbox_side_effect_allowlist(self) -> frozenset[str]:
        """Проверить allow-list sandbox-only side-effect инструментов."""
        capabilities = self.capabilities
        allowed = set(self.sandbox_side_effect_tools)
        if any(not name.strip() for name in allowed):
            raise ValueError('sandbox_side_effect_tools не должен содержать пустые имена')
        if len(allowed) != len(self.sandbox_side_effect_tools):
            raise ValueError('sandbox_side_effect_tools не должен содержать дубли')
        unknown = allowed - set(capabilities.side_effect_tools)
        if unknown:
            raise ValueError(
                f'sandbox_side_effect_tools должен входить в capabilities.side_effect_tools: {sorted(unknown)}'
            )
        if allowed & set(capabilities.interrupt_on):
            raise ValueError('sandbox_side_effect_tools не может пересекаться с interrupt_on')
        return frozenset(allowed)

    @model_validator(mode='after')
    def _validate_async_worker(self) -> AsyncSubAgentSpec:
        """Запретить воркеру HITL, вложенность, MCP и write/async-инструменты."""
        capabilities = self.capabilities
        if capabilities.interrupt_on:
            raise ValueError('AsyncSubAgentSpec не допускает interrupt_on: воркер не создаёт HITL')
        if capabilities.async_subagents:
            raise ValueError('AsyncSubAgentSpec не допускает вложенных async-саб-агентов')
        if capabilities.allow_user_mcp:
            raise ValueError('AsyncSubAgentSpec требует allow_user_mcp=False')
        allowed_sandbox = self._sandbox_side_effect_allowlist()
        forbidden = (set(capabilities.side_effect_tools) | set(capabilities.interrupt_on)) - allowed_sandbox
        for tool in self.tools:
            tool_name = str(getattr(tool, 'name', '') or '')
            if not tool_name:
                continue
            if tool_name == 'task' or tool_name.startswith('task_') or tool_name.endswith('_async_task'):
                raise ValueError(f'AsyncSubAgentSpec не допускает инструмент делегирования {tool_name!r}')
            if tool_name in forbidden:
                raise ValueError(f'AsyncSubAgentSpec не допускает write-инструмент {tool_name!r}')
        return self


AgentCapabilities.model_rebuild()
AgentSpec.model_rebuild()
PreActionReviewerSpec.model_rebuild()
AsyncSubAgentSpec.model_rebuild()


class AgentRuntimeConfig(BaseAppConfig):
    """Runtime-настройки core-движка агентов (`config/agents.toml`, префикс `AGENT_`)."""

    model_config = BaseAppConfig.build_config(env_prefix='AGENT_')

    config_files: ClassVar[tuple[str, ...]] = ('config/agents.toml',)

    recursion_limit: int | None = Field(default=None, gt=0)
    default_provider: str | None = None
    tracing: bool = True
    critical_rubric_enabled: bool = False
    capture_prompt_in_metadata: bool = True
    stream_default: StreamMode = 'values'
    checkpoint_durability: CheckpointDurability = DEFAULT_CHECKPOINT_DURABILITY
    capabilities: CapabilityDefaults = CapabilityDefaults()

    @field_validator('checkpoint_durability', mode='before')
    @classmethod
    def _normalize_checkpoint_durability(cls, value: Any) -> Any:
        """Принять режим durability без учёта регистра; недопустимое значение — ошибка."""
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in CHECKPOINT_DURABILITY_MODES:
                return normalized
        allowed = ', '.join(CHECKPOINT_DURABILITY_MODES)
        raise ValueError(f'checkpoint_durability должен быть одним из {allowed}; получено {value!r}')

    def check_invariants(self) -> None:
        """Проверить согласованность runtime-настроек."""
        section = self.capabilities
        if section.summarization_keep >= section.summarization_trigger:
            raise ValueError(
                f'capabilities.summarization_keep={section.summarization_keep} должен быть меньше '
                f'capabilities.summarization_trigger={section.summarization_trigger}'
            )
        if section.summarization_keep_fraction >= section.summarization_trigger_fraction:
            raise ValueError(
                f'capabilities.summarization_keep_fraction={section.summarization_keep_fraction} должен быть меньше '
                f'capabilities.summarization_trigger_fraction={section.summarization_trigger_fraction}'
            )


def requires_sync_checkpoint(spec: AgentSpec) -> bool:
    """Требует ли спека синхронной записи checkpoint для async-делегирования.

    Воркер (`AsyncSubAgentSpec`) и родитель с непустым
    `capabilities.async_subagents` обязаны работать в режиме `sync`: иначе ACK
    доставки мог бы обогнать запись checkpoint, а повтор узла модели после
    падения создал бы вторую задачу с новым `tool_call_id`.
    """
    return isinstance(spec, AsyncSubAgentSpec) or bool(spec.capabilities.async_subagents)


def resolve_build_runtime(spec: AgentSpec, config: AgentRuntimeConfig | None) -> AgentRuntimeConfig:
    """Вернуть runtime сборки: async-спека при неявном конфиге получает `sync`.

    Глобальный дефолт durability остаётся `async`; явный `async`/`exit` в
    `config` не подменяется и отклоняется `ensure_checkpoint_durability`.
    """
    runtime = config or AgentRuntimeConfig.load()
    if config is None and requires_sync_checkpoint(spec) and runtime.checkpoint_durability != 'sync':
        return runtime.model_copy(update={'checkpoint_durability': 'sync'})
    return runtime


def ensure_checkpoint_durability(spec: AgentSpec, runtime: AgentRuntimeConfig) -> bool:
    """Проверить `sync` durability для async-агента и вернуть признак требования.

    Raises:
        ValueError: Агент с async-делегированием собран с `async`/`exit`.
    """
    requires_sync = requires_sync_checkpoint(spec)
    if requires_sync and runtime.checkpoint_durability != 'sync':
        raise ValueError(
            'агент с async-делегированием требует checkpoint_durability=sync; '
            f'получено {runtime.checkpoint_durability!r}'
        )
    return requires_sync
