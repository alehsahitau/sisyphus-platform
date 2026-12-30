"""Проекция потока LangGraph в события каталога.

Здесь живёт состояние одного хода глазами стрима: накопленный текст, `todos`,
usage, исходы вызовов инструментов и мост событий субагента. Модуль отдельный,
потому что проекция читает только чанки и не знает ни о портах, ни о HITL-политике
исполнителя.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from time import perf_counter
from typing import TYPE_CHECKING, Any

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.harness import THINK_TOOL_NAME
from src.agent_core.state_projection import extract_latest_ai_text, extract_todos_from_state
from src.application.citations import (
    CITATION_KIND_PRIORITY,
    MAX_CITATION_CANDIDATES,
    CitationCandidate,
    citation_candidates_from_tool_result,
)
from src.application.events import (
    EventKind,
    MessageDeltaPayload,
    ReasoningDeltaPayload,
    RuntimeEvent,
    TodosUpdatedPayload,
)
from src.application.shared.envelope import ENVELOPE_KEYS, ERROR_ENVELOPE_KEYS
from src.application.tool_events import (
    MAX_RESULT_PREVIEW,
    answer_caveat,
    tool_affects,
    tool_detail_payload,
    tool_result_payload,
    tool_start_payload,
)
from src.infrastructure.agent_runtime.budget import _tool_outcome
from src.infrastructure.agent_runtime.context_snapshot import (
    build_context_snapshot_payload,
    is_summarization_message_obj,
    is_summarization_stream_chunk,
)
from src.infrastructure.agent_runtime.stream_helpers import _chunk_reasoning, _chunk_text, _payload_messages
from src.infrastructure.agent_runtime.turn_boundary import (
    TURN_MARKER_PREFIX,
    current_run_start_index as _current_run_start_index,
    turn_marker_id,
)
from src.infrastructure.agent_runtime.usage import (
    LatestContextUsage,
    is_generated_message_id,
    message_dedup_key,
    message_usage_map,
    optional_usage_cache_read_tokens,
    optional_usage_input_tokens,
    usage_cache_tokens,
    usage_tokens,
)
from src.infrastructure.logging import get_logger
from src.infrastructure.masking import get_masker

if TYPE_CHECKING:
    from src.agent_core.agents.middlewares.compaction_control import ManualCompactionOutcome
    from src.infrastructure.agent_runtime.usage import UsageLedger

# Проекция пишет в канал исполнителя: один ход остаётся одним потоком структурных
# логов, и фильтры по `agent_runtime.executor` продолжают видеть его целиком.
_log = get_logger('src.infrastructure.agent_runtime.executor')

#: Инструменты рантайма, у которых уже есть собственное событие: план.
#: Показывать их как действия человека бессмысленно — они не меняют внешний мир.
#: `think` не внутренний шум: его заметка уходит в `reasoning.delta`.
_INTERNAL_TOOLS = frozenset({'write_todos'})

#: HITL-инструменты не получают `tool.detail`: их аргументы/результат живут в
#: `app.proposals` с собственным ACL. Префикс закрывает статические propose_*,
#: `hitl_tools` — динамические MCP write-инструменты из `interrupt_on`.
_DETAIL_EXCLUDED_PREFIXES: tuple[str, ...] = ('propose_',)
_DETAIL_EXCLUDED_TOOLS: frozenset[str] = frozenset({'write_todos', 'think'})

#: Терминальные коды ошибок инструмента, при которых run нельзя считать `completed`.
_TERMINAL_GOAL_CODES: frozenset[str] = frozenset({'unknown_outcome', 'version_conflict', 'forbidden'})

#: Закрытый набор ключей ACI-envelope: лишние поля в результате инструмента
#: не дают кандидатов citations.
_ALLOWED_ENVELOPE_KEYS: frozenset[str] = frozenset((*ENVELOPE_KEYS, *ERROR_ENVELOPE_KEYS))

__all__ = [
    'TURN_MARKER_PREFIX',
    '_ProjectionAccumulator',
    '_pump_graph_stream',
    'turn_marker_id',
]


@dataclass(slots=True)
class _ProjectionAccumulator:
    """Накопитель проекций состояния: текст, `todos`, usage и digest инструментов."""

    last_text: str = ''
    streamed_text: str = ''
    last_todos: tuple[tuple[str, str, str | None], ...] | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    model_call_count: int = 0
    tool_call_count: int = 0
    tool_failure_count: int = 0
    first_token_sec: float | None = None
    required_tools: frozenset[str] = frozenset()
    side_effect_tools: frozenset[str] = frozenset()
    prime_existing: bool = False
    run_prompt: str = ''
    turn_prompt: str = ''
    turn_marker: str = ''
    hitl_tools: frozenset[str] = frozenset()
    provider: str = ''
    model_name: str = ''
    context_window: int | None = None
    usage_ledger: UsageLedger | None = None
    _primed: bool = field(default=False, init=False)
    _latest_context: LatestContextUsage | None = field(default=None, init=False)
    _seen_messages: set[Any] = field(default_factory=set, init=False)
    _seen_usage: set[Any] = field(default_factory=set, init=False)
    _seen_tool_calls: set[str] = field(default_factory=set, init=False)
    _tool_outcomes: dict[str, tuple[str, str]] = field(default_factory=dict, init=False)
    _started_tools: dict[str, tuple[str, float]] = field(default_factory=dict, init=False)
    _tool_args: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _finished_tools: set[str] = field(default_factory=set, init=False)
    _caveat_items: list[tuple[str, str]] = field(default_factory=list, init=False)
    _attempts: dict[str, int] = field(default_factory=dict, init=False)
    _think_emitted: dict[str, str] = field(default_factory=dict, init=False)
    _generated_call_open: bool = field(default=False, init=False)
    _generated_call_text: str = field(default='', init=False)
    _citation_candidates: list[CitationCandidate] = field(default_factory=list, init=False)
    _citation_candidate_keys: set[tuple[str, str]] = field(default_factory=set, init=False)
    _skipped_tool_messages: set[tuple[str, str]] = field(default_factory=set, init=False)
    pre_action_reviews: dict[str, dict[str, Any]] = field(default_factory=dict)

    def events_for(self, mode: str | None, payload: Any) -> list[RuntimeEvent]:
        """Превратить один чанк стрима в ноль или более событий."""
        self._collect_pre_action_reviews(payload)
        if is_summarization_stream_chunk(mode, payload):
            # Служебный вызов суммаризации не должен утекать в ответ/рассуждения
            # пользователя и подменять последнюю оценку окна корневой модели.
            return []
        self._collect_usage(payload, mode=mode)
        if self.prime_existing and mode == 'values' and not self._primed:
            # Возобновлённый граф присылает всю историю сообщений: её нельзя
            # выдавать за новые действия, но прежние сбои должны попасть в оговорку.
            self._prime(payload)
        tool_events = self._collect_tool_events(payload)
        if mode == 'messages':
            reasoning = _chunk_reasoning(payload)
            if reasoning:
                reasoning_payload: ReasoningDeltaPayload = {'text': reasoning}
                tool_events.append(RuntimeEvent(EventKind.REASONING_DELTA, dict(reasoning_payload)))
            delta = _chunk_text(payload)
            if delta:
                self.streamed_text += delta
                delta_payload: MessageDeltaPayload = {'text': delta}
                tool_events.append(RuntimeEvent(EventKind.MESSAGE_DELTA, dict(delta_payload)))
            return tool_events

        events: list[RuntimeEvent] = list(tool_events)
        todos = extract_todos_from_state(payload)
        if todos:
            snapshot = tuple(
                (str(item.get('content', '')), str(item.get('status', '')), item.get('forId')) for item in todos
            )
            if snapshot != self.last_todos:
                self.last_todos = snapshot
                todos_payload: TodosUpdatedPayload = {'todos': todos}
                events.append(RuntimeEvent(EventKind.TODOS_UPDATED, dict(todos_payload)))

        text = extract_latest_ai_text(payload)
        if text:
            self.last_text = text
        return events

    def note_first_token(self, events: Sequence[Any], *, started: float) -> None:
        """Зафиксировать время первого видимого токена ответа (если ещё не было)."""
        if self.first_token_sec is not None:
            return
        if any(getattr(event, 'kind', None) == EventKind.MESSAGE_DELTA for event in events):
            self.first_token_sec = max(0.0, perf_counter() - started)

    def sync_usage(self) -> None:
        """Перенести totals ledger'а в accumulator после добавлений субагентов."""
        if self.usage_ledger is None:
            return
        self.input_tokens = self.usage_ledger.input_tokens
        self.output_tokens = self.usage_ledger.output_tokens
        self.total_tokens = self.usage_ledger.total_tokens
        self.cache_read_tokens = self.usage_ledger.cache_read_tokens
        self.cache_creation_tokens = self.usage_ledger.cache_creation_tokens

    def cost_tokens(self) -> tuple[int, int]:
        """Вернуть входные/выходные токены родителя для расчёта его стоимости."""
        if self.usage_ledger is not None:
            return self.usage_ledger.root_input_tokens, self.usage_ledger.root_output_tokens
        return self.input_tokens, self.output_tokens

    def usage_payload(self) -> dict[str, int] | None:
        """Вернуть накопленный usage в виде, пригодном для события/лога."""
        self.sync_usage()
        if not self.total_tokens:
            return None
        payload = {
            'input_tokens': self.input_tokens,
            'output_tokens': self.output_tokens,
            'total_tokens': self.total_tokens,
        }
        if self.cache_read_tokens:
            payload['cache_read_tokens'] = self.cache_read_tokens
        if self.cache_creation_tokens:
            payload['cache_creation_tokens'] = self.cache_creation_tokens
        return payload

    def _collect_pre_action_reviews(self, payload: Any) -> None:
        """Запомнить вердикты предварительного ревью из state/updates."""
        values = [payload, *payload.values()] if isinstance(payload, Mapping) else []
        for source in values:
            reviews = source.get('pre_action_reviews') if isinstance(source, Mapping) else None
            if isinstance(reviews, Mapping):
                self.pre_action_reviews.update(
                    {str(key): dict(record) for key, record in reviews.items() if isinstance(record, Mapping)}
                )

    def context_snapshot_payload(
        self,
        *,
        compaction: ManualCompactionOutcome | None = None,
    ) -> dict[str, Any] | None:
        """Собрать снимок последнего окна контекста отдельно от суммарного `usage`."""
        latest = self.usage_ledger.latest_root_context if self.usage_ledger is not None else self._latest_context
        return build_context_snapshot_payload(
            latest=latest,
            provider=self.provider,
            model_name=self.model_name,
            context_window=self.context_window,
            compaction=compaction,
        )

    def _collect_usage(self, payload: Any, *, mode: str | None = None) -> None:
        """Сложить usage-метаданные без двойного счёта.

        Usage может прийти только в последнем чанке с тем же `message.id`, а
        дедупликация сообщений и дедупликация usage — разные вещи. Иначе первый
        чанк «закрывает» id, и финальный usage теряется. Привязанный ledger сам
        владеет дедупликацией и бакетами `(provider, model)`.
        """
        for message in _payload_messages(payload):
            usage = message_usage_map(message) or {}
            key = message_dedup_key(message, usage)
            first_seen = key not in self._seen_messages
            if first_seen:
                self._seen_messages.add(key)
                self._collect_tool_outcome(message)
                for call in getattr(message, 'tool_calls', None) or ():
                    self._log_tool_digest(call)
            self._register_model_call(message, mode=mode, first_seen=first_seen)

            tokens = usage_tokens(usage)
            if tokens is None:
                continue
            if self.usage_ledger is not None:
                self.usage_ledger.record_message(
                    message,
                    provider=self.provider,
                    model=self.model_name,
                    scope='root',
                )
                self.sync_usage()
                continue
            if key in self._seen_usage:
                continue
            self._seen_usage.add(key)
            input_tokens, output_tokens, total = tokens
            cache_read, cache_creation = usage_cache_tokens(usage)
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens
            self.total_tokens += total
            self.cache_read_tokens += cache_read
            self.cache_creation_tokens += cache_creation
            if not is_summarization_message_obj(message):
                reliable_input = optional_usage_input_tokens(usage)
                reliable_cache_read = optional_usage_cache_read_tokens(usage)
                if reliable_input is not None or reliable_cache_read is not None:
                    self._latest_context = LatestContextUsage(
                        input_tokens=reliable_input,
                        cache_read_tokens=reliable_cache_read,
                        provider=self.provider,
                        model=self.model_name,
                    )

    def _register_model_call(self, message: Any, *, mode: str | None, first_seen: bool) -> None:  # noqa: PLR0911 - явные ветки классификации
        """Посчитать вызов модели один раз на потоковый ответ.

        Сгенерированный `lc_<uuid>` не переносится со стрима в снимок, поэтому
        один ответ считается по группе: продолжение текста или дельта-чанки не
        дают нового вызова, а смена ответа после границы — даёт.
        """
        message_type = str(getattr(message, 'type', None) or '')
        is_ai = message_type in {'ai', 'AIMessageChunk'}
        if not is_ai:
            self._generated_call_open = False
            self._generated_call_text = ''
            return
        content = _tool_content_text(getattr(message, 'content', ''))
        message_id = getattr(message, 'id', None)
        stable_id = isinstance(message_id, str) and bool(message_id) and not is_generated_message_id(message_id)
        if stable_id:
            if first_seen and not (self._generated_call_open and _text_continues(self._generated_call_text, content)):
                self.model_call_count += 1
            self._generated_call_open = False
            self._generated_call_text = ''
            return
        if not self._generated_call_open:
            if not first_seen:
                return
            self.model_call_count += 1
            self._generated_call_open = True
            self._generated_call_text = content
            return
        if not first_seen:
            return
        if mode == 'messages' and message_type != 'ai':
            self._generated_call_text = _merge_stream_text(self._generated_call_text, content)
            return
        if _text_continues(self._generated_call_text, content):
            self._generated_call_text = _merge_stream_text(self._generated_call_text, content)
            return
        self.model_call_count += 1
        self._generated_call_text = content

    def last_tool_name(self) -> str:
        """Вернуть имя последнего запущенного инструмента (пусто, если вызовов не было)."""
        for call_id in reversed(self._started_tools):
            return self._started_tools[call_id][0]
        return ''

    def last_tool_args_digest(self) -> str:
        """Вернуть digest аргументов последнего инструмента (первые 16 hex).

        Аргументы не логируются и не попадают в событие: только digest, по
        которому можно отличить повтор от вариации без раскрытия payload.
        """
        for call_id in reversed(self._started_tools):
            args = self._tool_args.get(call_id)
            if args is None:
                return ''
            canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
            return hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]
        return ''

    def last_subagent(self) -> str:
        """Вернуть пустую строку: синхронное делегирование удалено, поле сохранено для схемы диагностики."""
        return ''

    @staticmethod
    def _envelope(message: Any) -> Mapping[str, Any] | None:
        """Разобрать JSON-конверт инструмента из содержимого сообщения."""
        content = getattr(message, 'content', '')
        if isinstance(content, Mapping):
            return content
        if not isinstance(content, str):
            return None
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError) as exc:
            # Не-JSON контент инструмента штатен, поэтому только DEBUG:
            # WARNING шумел бы на обычных текстовых результатах.
            _log.debug(
                'проекция: контент инструмента не JSON',
                extra={
                    'error_type': type(exc).__name__,
                    'message_type': str(getattr(message, 'type', '') or ''),
                    'tool': str(getattr(message, 'name', '') or ''),
                },
            )
            return None
        return parsed if isinstance(parsed, Mapping) else None

    @staticmethod
    def _candidate_envelope(message: Any) -> Mapping[str, Any] | None:
        """Вернуть envelope только с закрытым набором полей ACI-контракта."""
        envelope = _ProjectionAccumulator._envelope(message)
        if envelope is None or not set(envelope) <= _ALLOWED_ENVELOPE_KEYS:
            return None
        return envelope

    @staticmethod
    def _tool_status(message: Any) -> tuple[str, str]:
        """Вернуть статус и код ошибки из конверта инструмента."""
        payload = _ProjectionAccumulator._envelope(message)
        status = str(payload.get('status') or '') if payload else ''
        if not status:
            status = str(getattr(message, 'status', '') or '')
        code = str(payload.get('error_code') or '') if payload else ''
        return status, code

    def _collect_tool_events(self, payload: Any) -> list[RuntimeEvent]:  # noqa: C901, PLR0912, PLR0915 - линейный разбор чанка с явными ветками
        """Собрать события вызовов инструментов из сообщений чанка.

        Событие начала берётся из `tool_calls` модели, завершения — из `ToolMessage`.
        Сопоставление идёт по `call_id`, поэтому параллельные вызовы одного
        инструмента не склеиваются. `ToolMessage` без зарегистрированного в
        `_started_tools` вызова или с чужим `name` — подделка: tool-события,
        кандидаты citations и оговорки из неё не появляются.
        Сообщения до границы текущего запуска — история прошлых ходов в
        checkpoint — не эмитят события и не дают citations повторно.
        """
        events: list[RuntimeEvent] = []
        messages = _payload_messages(payload)
        start = _current_run_start_index(
            messages,
            run_prompt=self.run_prompt,
            turn_prompt=self.turn_prompt,
            turn_marker=self.turn_marker,
        )
        for index, message in enumerate(messages):
            if index < start:
                continue
            for call in getattr(message, 'tool_calls', None) or ():
                if not isinstance(call, Mapping):
                    continue
                call_id = str(call.get('id') or '')
                name = str(call.get('name') or '')
                args = call.get('args')
                if call_id and isinstance(args, Mapping) and args:
                    # Аргументы приходят по частям: последний непустой снапшот —
                    # самый полный. Не снимаем превью с первого чанка.
                    self._tool_args[call_id] = dict(args)
                if name == THINK_TOOL_NAME:
                    think_event = self._think_reasoning_event(call_id, args)
                    if think_event is not None:
                        events.append(think_event)
                    continue
                if not call_id or not name or name in _INTERNAL_TOOLS or call_id in self._started_tools:
                    continue
                self._started_tools[call_id] = (name, perf_counter())
                self.tool_call_count += 1
                events.append(RuntimeEvent(EventKind.TOOL_START, tool_start_payload(call_id=call_id, tool=name)))

            if getattr(message, 'type', None) != 'tool':
                continue
            call_id = str(getattr(message, 'tool_call_id', '') or '')
            if not call_id or call_id in self._finished_tools:
                continue
            registered = self._started_tools.get(call_id)
            if registered is None:
                self._skip_tool_message(call_id, 'unregistered_call_id')
                continue
            started_name, started_at = registered
            name = str(getattr(message, 'name', '') or '')
            if name and name != started_name:
                self._skip_tool_message(call_id, 'name_mismatch')
                continue
            self._finished_tools.add(call_id)
            duration_ms = int((perf_counter() - started_at) * 1000)
            tool = started_name
            if tool in _INTERNAL_TOOLS or tool == THINK_TOOL_NAME:
                continue
            status, code = self._tool_status(message)
            outcome = _tool_outcome(status, code)
            if outcome == 'error':
                self.tool_failure_count += 1
            kind = EventKind.TOOL_ERROR if outcome == 'error' else EventKind.TOOL_RESULT
            result_payload = tool_result_payload(
                call_id=call_id,
                tool=tool,
                outcome=outcome,
                duration_ms=duration_ms,
                error_code=code,
                attempt=max(1, self._attempts.get(call_id, 1)),
            )
            self._caveat_items.append((outcome, str(result_payload.get('affects') or '')))
            events.append(RuntimeEvent(kind, result_payload))
            detail = self._tool_detail_event(tool, call_id, message)
            if detail is not None:
                events.append(detail)
            if outcome == 'ok':
                envelope = self._candidate_envelope(message)
                for citation_candidate in citation_candidates_from_tool_result(tool=tool, envelope=envelope):
                    self._queue_citation_candidate(citation_candidate)
        return events

    def _skip_tool_message(self, call_id: str, reason: str) -> None:
        """Отклонить неподтверждённый `ToolMessage`, не раскрывая его данные в логе.

        Повторные снимки checkpoint содержат то же сообщение снова; дедупликация
        по digest id не даёт превратить один поддельный результат в поток
        предупреждений. В лог идут только причина и факт пропуска.
        """
        digest = hashlib.sha256(call_id.encode('utf-8', 'replace')).hexdigest()[:16]
        key = (digest, reason)
        if key in self._skipped_tool_messages:
            return
        self._skipped_tool_messages.add(key)
        _log.warning('tool-сообщение пропущено', extra={'reason': reason})

    def _queue_citation_candidate(self, candidate: CitationCandidate) -> None:
        """Запомнить кандидата citation; слабые виды вытесняются последними."""
        key = (candidate.kind, candidate.ref)
        if key in self._citation_candidate_keys:
            return
        if len(self._citation_candidates) >= MAX_CITATION_CANDIDATES:
            priority = CITATION_KIND_PRIORITY.get(candidate.kind, len(CITATION_KIND_PRIORITY))
            weakest_index = max(
                range(len(self._citation_candidates)),
                key=lambda index: CITATION_KIND_PRIORITY.get(
                    self._citation_candidates[index].kind, len(CITATION_KIND_PRIORITY)
                ),
            )
            weakest = self._citation_candidates[weakest_index]
            weakest_priority = CITATION_KIND_PRIORITY.get(weakest.kind, len(CITATION_KIND_PRIORITY))
            if priority >= weakest_priority:
                return
            self._citation_candidate_keys.discard((weakest.kind, weakest.ref))
            self._citation_candidates.pop(weakest_index)
        self._citation_candidate_keys.add(key)
        self._citation_candidates.append(candidate)

    def take_citation_candidates(self) -> tuple[CitationCandidate, ...]:
        """Забрать кандидатов citations после успешных allowlist-результатов."""
        candidates = tuple(self._citation_candidates)
        self._citation_candidates.clear()
        return candidates

    def _think_reasoning_event(self, call_id: str, args: Any) -> RuntimeEvent | None:
        """Собрать `reasoning.delta` из заметки `think`, отдавая только прирост.

        Аргументы вызова могут приходить повторными снапшотами: уже выданный
        префикс не эмитится заново, иначе в ленте появились бы дубли мысли.
        """
        if not call_id or not isinstance(args, Mapping):
            return None
        thought = str(args.get('thought') or '')
        if not thought:
            return None
        emitted = self._think_emitted.get(call_id, '')
        if emitted:
            if not thought.startswith(emitted):
                return None
            delta = thought[len(emitted) :]
        else:
            delta = thought
        if not delta:
            return None
        self._think_emitted[call_id] = thought
        payload: ReasoningDeltaPayload = {'text': delta}
        return RuntimeEvent(EventKind.REASONING_DELTA, dict(payload))

    def _tool_detail_event(self, tool: str, call_id: str, message: Any) -> RuntimeEvent | None:
        """Собрать маскированное превью вызова, если инструмент не HITL."""
        if tool in _DETAIL_EXCLUDED_TOOLS or tool in self.hitl_tools:
            return None
        if any(tool.startswith(prefix) for prefix in _DETAIL_EXCLUDED_PREFIXES):
            return None
        args = self._tool_args.get(call_id, {})
        # Сначала ограничиваем объём, затем маскируем: большой веб-результат не
        # должен прогоняться через все regex-правила целиком.
        status, _code = self._tool_status(message)
        result_text = (
            '' if status == 'error' else _tool_content_text(getattr(message, 'content', ''))[: MAX_RESULT_PREVIEW + 1]
        )
        masker = get_masker()
        try:
            args_text = json.dumps(masker.mask_any(args), ensure_ascii=False, default=str, indent=2, sort_keys=True)
            preview_format = 'json'
        except (TypeError, ValueError) as exc:
            # Текстовый fallback сохраняет превью, поэтому это диагностика,
            # а не ошибка сценария; исходные аргументы в лог не попадают.
            _log.debug(
                'проекция: аргументы инструмента не сериализуются в JSON',
                extra={'tool': tool, 'error_type': type(exc).__name__},
            )
            args_text = masker.mask(str(args))
            preview_format = 'text'
        return RuntimeEvent(
            EventKind.TOOL_DETAIL,
            tool_detail_payload(
                call_id=call_id,
                tool=tool,
                args_preview=args_text,
                result_preview=masker.mask(result_text),
                preview_format=preview_format,
            ),
        )

    def _prime(self, payload: Any) -> None:  # noqa: C901, PLR0912 - линейный разбор истории checkpoint с границей запуска
        """Запомнить историю вызовов без эмиссии событий.

        Учитывается только текущий запуск/сегмент: сообщения до серверной
        границы хода (`turn_marker`/`run_prompt`/`turn_prompt`) не попадают ни
        в счётчики, ни в оговорки, ни в кандидаты citations. `ToolMessage`
        принимается только для зарегистрированного в `_started_tools` вызова
        с совпадающим именем — подделка не восстанавливает события и ссылки.
        """
        self._primed = True
        messages = _payload_messages(payload)
        citation_start = _current_run_start_index(
            messages,
            run_prompt=self.run_prompt,
            turn_prompt=self.turn_prompt,
            turn_marker=self.turn_marker,
        )
        for index, message in enumerate(messages):
            if index < citation_start:
                continue
            for call in getattr(message, 'tool_calls', None) or ():
                if not isinstance(call, Mapping):
                    continue
                call_id = str(call.get('id') or '')
                name = str(call.get('name') or '')
                if name == THINK_TOOL_NAME:
                    args = call.get('args')
                    if call_id and isinstance(args, Mapping):
                        self._think_emitted.setdefault(call_id, str(args.get('thought') or ''))
                    continue
                if not call_id or not name or name in _INTERNAL_TOOLS:
                    continue
                self._started_tools.setdefault(call_id, (name, perf_counter()))
            if getattr(message, 'type', None) != 'tool':
                continue
            call_id = str(getattr(message, 'tool_call_id', '') or '')
            if not call_id or call_id in self._finished_tools:
                continue
            registered = self._started_tools.get(call_id)
            if registered is None:
                self._skip_tool_message(call_id, 'unregistered_call_id')
                continue
            name, _started_at = registered
            message_name = str(getattr(message, 'name', '') or '')
            if message_name and message_name != name:
                self._skip_tool_message(call_id, 'name_mismatch')
                continue
            self._finished_tools.add(call_id)
            status, code = self._tool_status(message)
            outcome = _tool_outcome(status, code)
            self._caveat_items.append((outcome, tool_affects(name)))
            if outcome == 'ok':
                envelope = self._candidate_envelope(message)
                for candidate in citation_candidates_from_tool_result(tool=name, envelope=envelope):
                    self._queue_citation_candidate(candidate)

    def note_attempts(self, records: Any) -> None:
        """Запомнить максимальный номер попытки для каждого вызова."""
        for record in records:
            call_id = str(getattr(record, 'call_id', '') or '')
            attempt = int(getattr(record, 'attempt', 1) or 1)
            if call_id and attempt > self._attempts.get(call_id, 0):
                self._attempts[call_id] = attempt

    def caveat_text(self) -> str:
        """Оговорка к ответу: завершённые вызовы и незакрытые попытки."""
        items = list(self._caveat_items)
        for call_id, (name, _) in self._started_tools.items():
            if call_id in self._finished_tools:
                continue
            items.append(('unknown', tool_affects(name)))
        return answer_caveat(items)

    def _goal_tools(self) -> frozenset[str]:
        """Инструменты, сбой которых означает недостигнутую цель.

        Продуктовый набор приходит из composition root (`TOOL_CRITICALITY` вида
        `side-effect`), а `hitl_tools` добавляет динамические write-инструменты
        MCP, объявленные в `interrupt_on` только на конкретном графе.
        """
        return self.side_effect_tools | self.hitl_tools

    def _collect_tool_outcome(self, message: Any) -> None:
        """Запомнить последний результат инструмента (required-проверки и goal-predicate)."""
        if getattr(message, 'type', None) != 'tool':
            return
        name = str(getattr(message, 'name', '') or '')
        if name not in self._goal_tools() and name not in self.required_tools:
            return
        status, code = self._tool_status(message)
        self._tool_outcomes[name] = (status, code)

    def apply_goal_predicate(self) -> None:
        """Пометить run как `degraded`, если обязательная или side-effect проверка не удалась.

        Оценивается **последний** результат по имени инструмента: успешный повтор
        после сбоя закрывает проблему, а окончательный сбой — нет.
        """
        for name in self.required_tools:
            status, code = self._tool_outcomes.get(name, ('', ''))
            # Required-инструмент не отработал: результат неполный, даже если модель
            # сумела сформулировать ответ. `partial` в контракте статусов нет,
            # поэтому честный статус — `degraded(required_tool_unavailable)`.
            if code or status in {'error', 'unavailable', 'denied'}:
                mark_degraded('required_tool_unavailable')
        for name in self._goal_tools():
            _, code = self._tool_outcomes.get(name, ('', ''))
            if code in _TERMINAL_GOAL_CODES:
                mark_degraded('unconfirmed_write' if code == 'unknown_outcome' else 'tool_error')

    def _log_tool_digest(self, call: Mapping[str, Any]) -> bool:
        """Залогировать имя инструмента и digest аргументов без payload.

        Returns:
            `True`, если вызов встретился впервые (нужен для счётчика tool-calls).
        """
        name = str(call.get('name') or 'unknown_tool')
        args = call.get('args')
        canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str) if args is not None else ''
        digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]
        key = str(call.get('id') or f'{name}:{digest}')
        if key in self._seen_tool_calls:
            return False
        self._seen_tool_calls.add(key)
        _log.debug(
            'вызов инструмента моделью',
            extra={
                'tool': name,
                'args_digest': digest,
                'args_keys': sorted(args) if isinstance(args, Mapping) else [],
            },
        )
        return True


def _text_continues(previous: str, current: str) -> bool:
    """Проверить, продолжает ли текущий текст уже открытый потоковый ответ."""
    if current == previous or not previous or not current:
        return True
    return current.startswith(previous) or previous.startswith(current)


def _merge_stream_text(previous: str, current: str) -> str:
    """Обновить накопленный текст ответа снимком или дельта-чанком."""
    if current.startswith(previous):
        return current
    if previous.startswith(current):
        return previous
    return previous + current


def _tool_content_text(content: Any) -> str:
    """Привести `ToolMessage.content` к тексту для превью."""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                parts.append(json.dumps(dict(item), ensure_ascii=False, default=str))
            else:
                parts.append(str(item))
        return '\n'.join(parts)
    return str(content)


async def _pump_graph_stream(stream: Any, queue: asyncio.Queue[tuple[str, Any]]) -> None:
    """Переложить графовый стрим в очередь, чтобы interrupt закрывал его до барьера"""
    try:
        async for chunk in stream:
            queue.put_nowait(('chunk', chunk))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - тип исключения переносится в основной цикл
        # KeyboardInterrupt/SystemExit не становятся сбоем запуска: процесс
        # останавливается, и worker не должен записать run как failed.
        queue.put_nowait(('error', exc))
    finally:
        queue.put_nowait(('end', None))
