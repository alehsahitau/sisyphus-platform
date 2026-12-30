"""DTO запуска и журнала событий для durable run core (этап S3).

Отделено от `EventEnvelope`: конверт описывает доставку UI, а `RunRecord`/`RunEventRecord`
описывают долговременное состояние (`app.runs` / `app.run_events`). Поля совпадают по смыслу,
но живут независимо: менять контракт доставки и схему хранения можно раздельно.

Зависимости: стандартная библиотека и `src.application.events` (перечисление статусов/типов).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.application.events import EVENT_SCHEMA_VERSION, EventKind, RunStatus, is_terminal_run_status

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.events import EventEnvelope


#: Машинные причины деградации, которые пишут продюсеры рантайма.
#: Новая причина добавляется здесь, в карте проекции и в обеих локалях.
DEGRADED_REASONS: frozenset[str] = frozenset(
    {
        'budget_finalize',
        'cost_budget',
        'history_write_failed',
        'model_call_limit',
        'required_tool_unavailable',
        'rubric_grader_error',
        'rubric_max_iterations',
        'step_budget',
        'stuck_loop',
        'subagent_step_budget',
        'time_budget',
        'token_budget',
        'tool_call_limit',
        'tool_error',
        'unconfirmed_write',
    }
)


@dataclass(frozen=True, slots=True)
class GearshiftRequest:
    """Запрос начального резолва CognitiveGearshift для приёма запуска.

    Attributes:
        run_id: Запуск, к бюджету которого относится вызов классификатора.
        prompt: Только пользовательский текст; история, пользовательские данные и секреты не входят.
        baseline_provider: Провайдер baseline-выбора до решения передач.
        baseline_model: Модель baseline-выбора до решения передач.
        baseline_reasoning: Уровень reasoning до решения передач.
        requested_model: Запрос пользователя по модели (`'auto'` для auto/best).
        requested_reasoning: Запрос пользователя по reasoning (`'auto'` или явный).
        requested_model_auto: Явный флаг auto-режима модели; при `None` выводится
            из `requested_model`.
        requested_reasoning_auto: Явный флаг auto-режима reasoning; при `None`
            выводится из `requested_reasoning`.
    """

    run_id: str
    prompt: str = ''
    baseline_provider: str = ''
    baseline_model: str = ''
    baseline_reasoning: str = ''
    requested_model: str = ''
    requested_reasoning: str = ''
    requested_model_auto: bool | None = None
    requested_reasoning_auto: bool | None = None

    def __post_init__(self) -> None:
        """Канонизировать auto-флаги и запрошенные значения для порта."""
        model_auto = self.requested_model_auto
        if model_auto is None:
            model_auto = self.requested_model.strip().lower() in {'auto', 'best'}
        reasoning_auto = self.requested_reasoning_auto
        if reasoning_auto is None:
            reasoning_auto = self.requested_reasoning.strip().lower() == 'auto'
        object.__setattr__(self, 'requested_model_auto', bool(model_auto))
        object.__setattr__(self, 'requested_reasoning_auto', bool(reasoning_auto))
        if not self.requested_model and model_auto:
            object.__setattr__(self, 'requested_model', 'auto')
        if not self.requested_reasoning and reasoning_auto:
            object.__setattr__(self, 'requested_reasoning', 'auto')


@dataclass(frozen=True, slots=True)
class GearshiftResolution:
    """Результат резолва CognitiveGearshift: resolved-модель/effort и передача.

    Attributes:
        gear: Выбранная передача (`''`, если машина передач не активна).
        provider: Resolved-провайдер после выбора маршрута передачи.
        model: Resolved-модель после выбора маршрута передачи.
        reasoning: Resolved-уровень reasoning (effort передачи или baseline).
        fallback: `True`, если сработал fail-open откат на baseline.
        reason: Машинная причина решения (`resolved`, `disabled`, отказ статуса).
        score: Оценка сложности `Score` в `[0, 2]` при успехе.
        backend: Имя backend классификатора при вызове.
        duration_ms: Длительность резолва/классификатора, миллисекунды.
        error_type: Тип сбоя без текста промпта.
    """

    gear: str = ''
    provider: str = ''
    model: str = ''
    reasoning: str = ''
    fallback: bool = False
    reason: str = ''
    score: float | None = None
    backend: str = ''
    duration_ms: float = 0.0
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class RunRecord:
    """Долговременное состояние запуска (`app.runs`).

    Attributes:
        run_id: Идентификатор запуска (владелец последовательности событий).
        conversation_id: Пользовательский разговор.
        thread_id: Контекст исполнения графа LangGraph.
        user_id: Владелец запуска.
        agent_id: Разрешённый сервером агент.
        provider: Выбранный профиль провайдера (пусто — провайдер по умолчанию).
        model: Разрешённая эффективная модель (не `'auto'`); пусто — профиль по умолчанию.
        reasoning: Разрешённый эффективный уровень reasoning (не пользовательский
            `'auto'`-пикер; значение `'auto'` означает профиль по умолчанию).
        requested_model: Что выбрал пользователь: `'auto'` для auto/best либо
            разрешённая явная модель.
        requested_reasoning: Что выбрал пользователь: `'auto'` либо явный уровень.
        gearshift_gear: Передача CognitiveGearshift на старте (`low`/`standard`/`high`
            либо пусто — машина передач не активна: флаг выключен, не auto или fallback).
        goal_id: Цель, в рамках которой выпущен запуск; пусто — обычный ход.
        execution_class: Класс исполнения (`interactive`/`goal`/`watch`).
        required_credentials: Несекретные имена ключей, которые клиент должен
            уметь предъявить на resume (`llm:<provider>`, `mcp:<server>`);
            значения не хранятся.
        status: Текущий статус (`RunStatus`).
        idempotency_key: Ключ повтора команды (уникален в рамках разговора).
        attempt: Номер попытки исполнения (инкремент при claim).
        resume_count: Сколько checkpoint-resume попыток уже израсходовано.
        leased_by: Идентификатор worker'а, удерживающего lease.
        lease_expires_at: Момент истечения lease.
        cancel_requested_at: Время запроса отмены (кооперативная остановка).
        steer_requested_at: Время запроса «доставить очередь сейчас» (прерывание хода).
        last_seq: Последний сохранённый `seq` журнала (`-1`, если событий нет).
        resume_payload: Решения HITL для `Command(resume=...)`; `None`, если запуск не возобновляется.
        error_code: Код типизированной ошибки для терминальных неуспехов.
        error_message: Безопасное для показа сообщение об ошибке.
        created_at: Время приёма команды.
        updated_at: Время последнего изменения записи.
        started_at: Время фактического старта исполнения.
        finished_at: Время терминального статуса.
        trace_id: 32-hex trace id активного OTel-спана запуска для внешней
            аннотации оценки; `None`, если трейса нет. В публичный API не входит.
        trace_parent: W3C traceparent accept-спана (`00-<32hex>-<16hex>-<2hex>`)
            для связи worker-спанов с трейсом UI; `None`, если трейсинга не было.
        claim_latency_ms: Длительность операции claim текущей попытки в
            миллисекундах; заполняется координатором в памяти, в БД не хранится.
    """

    run_id: str
    conversation_id: str
    thread_id: str
    user_id: str
    agent_id: str
    status: RunStatus = RunStatus.ACCEPTED
    provider: str = ''
    model: str = ''
    reasoning: str = ''
    goal_id: str = ''
    execution_class: str = 'interactive'
    required_credentials: tuple[str, ...] = ()
    idempotency_key: str | None = None
    attempt: int = 0
    resume_count: int = 0
    leased_by: str | None = None
    lease_expires_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    steer_requested_at: datetime | None = None
    last_seq: int = -1
    resume_payload: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    trace_id: str | None = None
    trace_parent: str | None = None
    requested_model: str = ''
    requested_reasoning: str = ''
    gearshift_gear: str = ''
    claim_latency_ms: int | None = field(default=None, compare=False, repr=False)

    @property
    def is_terminal(self) -> bool:
        """Вернуть `True`, если запуск больше не будет выполняться."""
        return is_terminal_run_status(self.status)


@dataclass(frozen=True, slots=True)
class QueuedRunMessage:
    """Сообщение пользователя, ждущее доставки в граф активного запуска.

    Attributes:
        message_id: Идентификатор сообщения; он же id `HumanMessage` в графе,
            поэтому повторная доставка не создаёт дубль.
        run_id: Запуск, в контекст которого попадёт сообщение.
        conversation_id: Разговор (для проверки владельца и истории).
        user_id: Автор сообщения.
        content: Текст; PII, в логи не попадает.
        created_at: Время постановки в очередь.
    """

    message_id: str
    run_id: str
    conversation_id: str
    user_id: str
    content: str
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunLease:
    """Право записи в запуск, выданное `claim`.

    `attempt` отличает текущую попытку исполнения от протухшей: worker, чей
    `attempt` уже не совпадает, не должен ни писать события, ни финализировать
    запуск. Без этого lease защищает только от одновременного claim, но не от
    записей старого процесса после перехвата.

    Attributes:
        run_id: Запуск, которым владеет попытка.
        worker_id: Процесс-исполнитель.
        attempt: Номер попытки из `app.runs.attempt`.
    """

    run_id: str
    worker_id: str
    attempt: int


@dataclass(frozen=True, slots=True)
class RunEventRecord:
    """Сохранённое application-событие запуска (`app.run_events`).

    Attributes:
        run_id: Запуск, которому принадлежит событие.
        seq: Монотонный номер внутри запуска.
        event_id: Уникальный идентификатор события (дедупликация).
        kind: Тип события из каталога.
        payload: Машинный payload (без объектов рантайма и PII).
        schema_version: Версия схемы конверта.
    """

    run_id: str
    seq: int
    event_id: str
    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = EVENT_SCHEMA_VERSION

    @classmethod
    def from_envelope(cls, envelope: EventEnvelope) -> RunEventRecord:
        """Собрать запись журнала из конверта доставки.

        Args:
            envelope: Событие прикладного слоя.

        Returns:
            Запись для сохранения в журнале запуска.
        """
        return cls(
            run_id=envelope.run_id,
            seq=envelope.seq,
            event_id=envelope.event_id,
            kind=envelope.kind,
            payload=dict(envelope.payload),
            schema_version=envelope.schema_version,
        )


@dataclass(frozen=True, slots=True)
class ResumePlan:
    """Решения завершённого HITL-batch'а, готовые к безопасному resume.

    Attributes:
        run_id: Запуск в `awaiting_decision`.
        conversation_id: Разговор для перехода в чат после продолжения.
        decisions: Payload `Command(resume=...)` в порядке `action_index`.
    """

    run_id: str
    conversation_id: str
    decisions: tuple[dict[str, str], ...]


@dataclass(frozen=True, slots=True)
class RunSnapshot:
    """Согласованный снимок запуска и его событий.

    Клиент получает `run` + `events` и продолжает чтение с `after_seq=next_seq`, поэтому
    разрыв между снимком и подпиской не приводит к потере или дублю событий.

    Attributes:
        run: Актуальное состояние запуска.
        events: События с `seq > after_seq` (в порядке возрастания).
        next_seq: Курсор последнего включённого события (`after_seq`, если событий нет).
    """

    run: RunRecord
    events: tuple[RunEventRecord, ...]
    next_seq: int


@dataclass(frozen=True, slots=True)
class TerminalRun:
    """Последний терминальный запуск разговора и его `run.terminal`.

    Статус лежит в `app.runs`, а причина (`error.message`, `degraded_reason`) —
    только в payload события. Оба источника нужны, чтобы после reload UI
    показывал фактический исход, а не «простаивает».

    Attributes:
        run: Запись `app.runs` с терминальным статусом.
        event: Последнее событие `run.terminal` запуска (`None`, если журнал
            старше события или очищен retention'ом).
    """

    run: RunRecord
    event: RunEventRecord | None


@dataclass(frozen=True, slots=True)
class ConversationRunState:
    """Состояние запуска разговора для восстановления экрана чата.

    Ровно одно из полей заполнено: активный запуск (replay журнала и follow)
    либо последний терминальный (статус и причина без повторного ответа).

    Attributes:
        active: Активный запуск с журналом, если он есть.
        terminal: Последний терминальный запуск, если активного нет.
    """

    active: RunSnapshot | None = None
    terminal: TerminalRun | None = None


@dataclass(frozen=True, slots=True)
class RunMetrics:
    """Метрики завершённого запуска (`app.run_metrics`).

    Отделены от `app.runs`: горячая таблица статусов не разрастается, а агрегаты
    «стоимость на принятый результат» считаются без парсинга JSONB-событий.

    Attributes:
        run_id: Идентификатор запуска.
        agent_id: Агент, исполнявший запуск.
        status: Терминальный статус (`completed`, `degraded`, ...).
        provider: Провайдер модели (если executor его сообщил).
        model: Имя модели (если executor его сообщило).
        input_tokens: Входные токены по usage-метаданным.
        output_tokens: Выходные токены.
        total_tokens: Суммарные токены.
        cache_read_tokens: Входные токены, прочитанные из prompt-кэша.
        cache_creation_tokens: Входные токены, записанные в prompt-кэш.
        cost_usd: Стоимость по тарифу `config/llm.toml` (`None`, если тарифа нет).
        degraded_reason: Машинная причина деградации (`budget_finalize`, ...).
        queue_wait_ms: Ожидание в очереди от приёма до claim.
        first_token_ms: Время до первого видимого токена ответа.
        tool_calls: Число вызовов инструментов за запуск.
        tool_failures: Число вызовов с исходом `error`.
        claim_latency_ms: Длительность операции claim, миллисекунды.
        finalize_ms: Длительность подготовки финальной транзакции, миллисекунды.
        checkpoint_ms: Длительность записи checkpoint; `None` — не измерялось.
        checkpoint_bytes: Размер checkpoint-хранилища треда на момент финала;
            `None` — не измерялось.
    """

    run_id: str
    agent_id: str
    status: RunStatus
    provider: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float | None = None
    degraded_reason: str | None = None
    queue_wait_ms: int = 0
    first_token_ms: int | None = None
    tool_calls: int = 0
    tool_failures: int = 0
    claim_latency_ms: int = 0
    finalize_ms: int = 0
    checkpoint_ms: int | None = None
    checkpoint_bytes: int | None = None

    @property
    def cache_hit_ratio(self) -> float:
        """Вернуть долю кэшированного входа `cache_read_tokens / max(1, input_tokens)`."""
        return self.cache_read_tokens / max(1, self.input_tokens)

    @classmethod
    def from_terminal_payload(  # noqa: PLR0913 - контракт метрик собран из именованных полей
        cls,
        *,
        run_id: str,
        agent_id: str,
        status: RunStatus,
        payload: dict[str, Any],
        queue_wait_ms: int = 0,
        claim_latency_ms: int | None = None,
        finalize_ms: int | None = None,
        checkpoint_ms: int | None = None,
        checkpoint_bytes: int | None = None,
    ) -> RunMetrics:
        """Собрать метрики из `run.terminal` payload (usage/cost/причина/латентность)."""
        usage = payload.get('usage')
        usage_map = usage if isinstance(usage, dict) else {}
        metrics = payload.get('metrics')
        metrics_map = metrics if isinstance(metrics, dict) else {}
        cost = usage_map.get('cost_usd')
        return cls(
            run_id=run_id,
            agent_id=agent_id,
            status=status,
            provider=_optional_str(payload.get('provider')),
            model=_optional_str(payload.get('model')),
            input_tokens=_int(usage_map.get('input_tokens')),
            output_tokens=_int(usage_map.get('output_tokens')),
            total_tokens=_int(usage_map.get('total_tokens')),
            cache_read_tokens=_cache_tokens(usage_map, read=True),
            cache_creation_tokens=_cache_tokens(usage_map, read=False),
            cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
            degraded_reason=_optional_str(payload.get('degraded_reason')),
            queue_wait_ms=max(0, queue_wait_ms),
            first_token_ms=_optional_int(metrics_map.get('first_token_ms')),
            tool_calls=_int(metrics_map.get('tool_calls')),
            tool_failures=_int(metrics_map.get('tool_failures')),
            claim_latency_ms=max(
                0,
                claim_latency_ms if claim_latency_ms is not None else _int(metrics_map.get('claim_latency_ms')),
            ),
            finalize_ms=max(
                0,
                finalize_ms if finalize_ms is not None else _int(metrics_map.get('finalize_ms')),
            ),
            checkpoint_ms=(
                max(0, checkpoint_ms) if checkpoint_ms is not None else _optional_int(metrics_map.get('checkpoint_ms'))
            ),
            checkpoint_bytes=(
                max(0, checkpoint_bytes)
                if checkpoint_bytes is not None
                else _optional_int(metrics_map.get('checkpoint_bytes'))
            ),
        )


def _optional_str(value: object) -> str | None:
    """Привести необязательное значение к строке, сохранив `None`."""
    if value is None or value == '':
        return None
    return str(value)


def _int(value: object) -> int:
    """Безопасно привести значение к неотрицательному int."""
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return max(0, int(value))
    except TypeError, ValueError, OverflowError:
        return 0
    return 0


def _optional_int(value: object) -> int | None:
    """Привести значение к неотрицательному int или вернуть `None`."""
    if value is None or value == '':
        return None
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float, str)):
            return max(0, int(value))
    except TypeError, ValueError, OverflowError:
        return None
    return None


def _cache_tokens(usage: dict[str, Any], *, read: bool) -> int:
    """Извлечь cache-токены из нормализованного usage или вложенных деталей провайдера."""
    direct_key = 'cache_read_tokens' if read else 'cache_creation_tokens'
    generic_key = 'cache_read' if read else 'cache_creation'
    value = _int(usage.get(direct_key))
    if value:
        return value
    value = _int(usage.get(generic_key))
    if value:
        return value
    details = usage.get('input_token_details')
    if not isinstance(details, dict):
        return 0
    for name, raw in details.items():
        normalized = str(name).lower()
        if normalized == generic_key or normalized.endswith(f'_{generic_key}'):
            value += _int(raw)
    if not read and value == 0:
        value = _int(details.get('ephemeral_5m_input_tokens')) + _int(details.get('ephemeral_1h_input_tokens'))
    return value


__all__ = [
    'DEGRADED_REASONS',
    'GearshiftRequest',
    'GearshiftResolution',
    'ResumePlan',
    'RunEventRecord',
    'RunLease',
    'RunMetrics',
    'RunRecord',
    'RunSnapshot',
]
