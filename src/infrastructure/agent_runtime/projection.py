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
from src.agent_core.prompts import isolate_user_request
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
    ToolOutcome,
    answer_caveat,
    delegation_result_payload,
    delegation_start_payload,
    delegation_status_payload,
    tool_affects,
    tool_detail_payload,
    tool_result_payload,
    tool_start_payload,
)
from src.infrastructure.agent_runtime.budget import _delegation_final_status, _tool_outcome
from src.infrastructure.agent_runtime.stream_helpers import _chunk_reasoning, _chunk_text, _payload_messages
from src.infrastructure.agent_runtime.usage import (
    is_generated_message_id,
    message_dedup_key,
    message_usage_map,
    usage_cache_tokens,
    usage_tokens,
)
from src.infrastructure.logging import get_logger
from src.infrastructure.masking import get_masker

if TYPE_CHECKING:
    from src.infrastructure.agent_runtime.usage import UsageLedger

# Проекция пишет в канал исполнителя: один ход остаётся одним потоком структурных
# логов, и фильтры по `agent_runtime.executor` продолжают видеть его целиком.
_log = get_logger('src.infrastructure.agent_runtime.executor')

#: Инструменты рантайма, у которых уже есть собственное событие: план.
#: Показывать их как действия человека бессмысленно — они не меняют внешний мир.
#: `think` не внутренний шум: его заметка уходит в `reasoning.delta`.
_INTERNAL_TOOLS = frozenset({'write_todos'})

#: Вызов субагента: отдельное событие делегирования, а не строка действия.
#: Native-режим — `task`, tools-режим — `task_<name>` (суффикс = имя спеки).
_DELEGATION_TOOL = 'task'
_DELEGATION_TOOL_PREFIX = 'task_'

#: HITL-инструменты не получают `tool.detail`: их аргументы/результат живут в
#: `app.proposals` с собственным ACL. Префикс закрывает статические propose_*,
#: `hitl_tools` — динамические MCP write-инструменты из `interrupt_on`.
_DETAIL_EXCLUDED_PREFIXES: tuple[str, ...] = ('propose_',)
_DETAIL_EXCLUDED_TOOLS: frozenset[str] = frozenset({'task', 'write_todos', 'think'})

#: Терминальные коды ошибок инструмента, при которых run нельзя считать `completed`.
_TERMINAL_GOAL_CODES: frozenset[str] = frozenset({'unknown_outcome', 'version_conflict', 'forbidden'})

#: Закрытый набор ключей ACI-envelope: лишние поля в результате инструмента
#: не дают кандидатов citations.
_ALLOWED_ENVELOPE_KEYS: frozenset[str] = frozenset((*ENVELOPE_KEYS, *ERROR_ENVELOPE_KEYS))

#: Префикс серверного id стартового `HumanMessage` хода (строится из `run_id`
#: и переживает resume/steer/HITL в checkpoint).
TURN_MARKER_PREFIX = 'sisyphus:turn:'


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
    usage_ledger: UsageLedger | None = None
    _primed: bool = field(default=False, init=False)
    _seen_messages: set[Any] = field(default_factory=set, init=False)
    _seen_usage: set[Any] = field(default_factory=set, init=False)
    _seen_tool_calls: set[str] = field(default_factory=set, init=False)
    _tool_outcomes: dict[str, tuple[str, str]] = field(default_factory=dict, init=False)
    _started_tools: dict[str, tuple[str, float]] = field(default_factory=dict, init=False)
    _tool_args: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _finished_tools: set[str] = field(default_factory=set, init=False)
    _caveat_items: list[tuple[str, str]] = field(default_factory=list, init=False)
    _delegations: dict[str, str] = field(default_factory=dict, init=False)
    _delegation_inflight: set[str] = field(default_factory=set, init=False)
    _delegation_statuses: dict[str, str] = field(default_factory=dict, init=False)
    _interrupt_origin_subagent: str = field(default='', init=False)
    _attempts: dict[str, int] = field(default_factory=dict, init=False)
    _think_emitted: dict[str, str] = field(default_factory=dict, init=False)
    _generated_call_open: bool = field(default=False, init=False)
    _generated_call_text: str = field(default='', init=False)
    _citation_candidates: list[CitationCandidate] = field(default_factory=list, init=False)
    _citation_candidate_keys: set[tuple[str, str]] = field(default_factory=set, init=False)
    _skipped_tool_messages: set[tuple[str, str]] = field(default_factory=set, init=False)

    def events_for(self, mode: str | None, payload: Any) -> list[RuntimeEvent]:
        """Превратить один чанк стрима в ноль или более событий."""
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
        """Вернуть имя последнего делегированного субагента (пусто, если делегации не было)."""
        for subagent in reversed(self._delegations.values()):
            return subagent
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

    @staticmethod
    def _delegation_subagent(name: str, args: Any) -> str | None:
        """Вернуть имя субагента, если инструмент — делегация; иначе `None`.

        Native-режим передаёт имя аргументом `subagent_type`, tools-режим кодирует
        его в суффиксе `task_<name>`. Спека с кастомным `tool_name` без префикса
        делегацией не считается: проекция не получает список имён инструментов и
        не угадывает его по чужому аргументу.
        """
        if name == _DELEGATION_TOOL:
            return str(args.get('subagent_type') or '') if isinstance(args, Mapping) else ''
        if name.startswith(_DELEGATION_TOOL_PREFIX) and len(name) > len(_DELEGATION_TOOL_PREFIX):
            return name.removeprefix(_DELEGATION_TOOL_PREFIX)
        return None

    def begin_delegation(self, subagent: str) -> str | None:
        """Сопоставить запуск субагента с ещё не завершённым вызовом делегирования.

        Подходит и `task` (native), и `task_<name>` (tools): пара ищется по имени
        субагента, зарегистрированному при появлении вызова. Стрим субагента
        стартует после чанка с `tool_calls`, поэтому к этому моменту
        `delegation.start` уже зарегистрирован. Несколько одновременных вызовов
        одного субагента разбираются в порядке появления.
        """
        for call_id, name in self._delegations.items():
            if name != subagent or call_id in self._delegation_inflight or call_id in self._finished_tools:
                continue
            self._delegation_inflight.add(call_id)
            return call_id
        return None

    def note_interrupt_origin(self, subagent: str) -> None:
        """Запомнить субагента, инициировавшего ближайший HITL-interrupt.

        Вложенная делегация эмитит событие на каждом уровне; первым приходит
        самый глубокий субагент, и именно он владеет write-инструментом.
        """
        if subagent and not self._interrupt_origin_subagent:
            self._interrupt_origin_subagent = subagent

    def take_interrupt_origin(self) -> str:
        """Забрать запомненного субагента и очистить состояние для следующего interrupt'а."""
        origin = self._interrupt_origin_subagent
        self._interrupt_origin_subagent = ''
        return origin

    def delegation_status_event(self, *, call_id: str, subagent: str, status: str) -> RuntimeEvent | None:
        """Собрать `delegation.status`, если статус действительно меняется.

        Обёртка субагента и разбор `ToolMessage` могут сообщить один и тот же
        терминальный статус; дубликат в журнале не нужен.
        """
        if not call_id or self._delegation_statuses.get(call_id) == status:
            return None
        self._delegation_statuses[call_id] = status
        return RuntimeEvent(
            EventKind.DELEGATION_STATUS,
            delegation_status_payload(call_id=call_id, subagent=subagent, status=status),
        )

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
                subagent = self._delegation_subagent(name, args)
                if subagent is not None:
                    self._delegations[call_id] = subagent
                    events.append(
                        RuntimeEvent(
                            EventKind.DELEGATION_START,
                            delegation_start_payload(call_id=call_id, subagent=subagent),
                        )
                    )
                    status_event = self.delegation_status_event(call_id=call_id, subagent=subagent, status='running')
                    if status_event is not None:
                        events.append(status_event)
                    continue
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
            if call_id in self._delegations:
                status, code = self._tool_status(message)
                outcome: ToolOutcome = _tool_outcome(status, code)
                if outcome == 'error':
                    self.tool_failure_count += 1
                self._caveat_items.append((outcome, ''))
                subagent = self._delegations[call_id]
                status_event = self.delegation_status_event(
                    call_id=call_id,
                    subagent=subagent,
                    status=_delegation_final_status(outcome),
                )
                if status_event is not None:
                    events.append(status_event)
                events.append(
                    RuntimeEvent(
                        EventKind.DELEGATION_RESULT,
                        delegation_result_payload(
                            call_id=call_id,
                            subagent=subagent,
                            outcome=outcome,
                            duration_ms=duration_ms,
                            error_code=code,
                        ),
                    )
                )
                self._delegation_inflight.discard(call_id)
                continue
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
                subagent = self._delegation_subagent(name, call.get('args'))
                if subagent is not None:
                    self._delegations[call_id] = subagent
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
            affects = '' if call_id in self._delegations else tool_affects(name)
            self._caveat_items.append((outcome, affects))
            if outcome == 'ok':
                for candidate in citation_candidates_from_tool_result(
                    tool=name, envelope=self._candidate_envelope(message)
                ):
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


def _message_type(message: Any) -> str:
    """Тип сообщения LangChain/совместимого объекта."""
    return str(getattr(message, 'type', None) or '')


def _is_human_message(message: Any) -> bool:
    """Является ли сообщение пользовательским ходом."""
    return _message_type(message) in {'human', 'HumanMessage'}


def _is_final_ai_message(message: Any) -> bool:
    """Завершённый ответ ассистента: AI-сообщение без вызова инструментов."""
    return _message_type(message) in {'ai', 'AIMessage'} and not getattr(message, 'tool_calls', None)


def _message_text(message: Any) -> str:
    """Текст сообщения (строка или текстовые блоки) для сверки prompt."""
    content = getattr(message, 'content', '')
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get('type') in {None, 'text'}:
                parts.append(str(block.get('text', '')))
        return ''.join(parts)
    return ''


def turn_marker_id(run_id: str) -> str:
    """Вернуть серверный id стартового сообщения хода запуска (пусто без `run_id`)."""
    value = str(run_id or '').strip()
    return f'{TURN_MARKER_PREFIX}{value}' if value else ''


def _message_has_wrapped_turn_prompt(message: Any, wrapped_prompt: str) -> bool:
    """Содержит ли сообщение серверную обёртку исходного хода запуска."""
    text = _message_text(message)
    return text == wrapped_prompt or text.endswith(f'\n\n{wrapped_prompt}')


def _message_matches_turn_prompt(message: Any, turn_prompt: str) -> bool:
    """Совпадает ли текст сообщения с исходным ходом запуска (raw или обёрнутым)."""
    text = _message_text(message)
    if text == turn_prompt or text == turn_prompt.strip():
        return True
    return _message_has_wrapped_turn_prompt(message, isolate_user_request(turn_prompt))


def _current_run_start_index(  # noqa: C901, PLR0912 - явный порядок приоритета границ хода
    messages: Sequence[Any],
    *,
    run_prompt: str = '',
    turn_prompt: str = '',
    turn_marker: str = '',
) -> int:
    """Индекс первого сообщения текущего запуска в снимке `messages`.

    Границы в порядке силы:
        1. серверный маркер `HumanMessage.id` (`sisyphus:turn:<run_id>`),
           который переживает checkpoint-resume, HITL и steer без опоры на
           текст или наличие финального AI;
        2. собранный executor prompt (`run_prompt`) нового хода;
        3. исходный prompt запуска из `app.run_inputs` (`turn_prompt`) для
           старых checkpoint без маркера;
        4. legacy-эвристика «финальный AI + следующий Human»: последний
           завершённый ответ ассистента отделяет прошлый ход.

    Финальный AI текущего запуска в конце снимка границу не двигает, поэтому
    tool-результаты текущего хода не теряются.
    """
    if turn_marker:
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and getattr(message, 'id', None) == turn_marker:
                return index
    if run_prompt:
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and _message_text(message) == run_prompt:
                return index
    if turn_prompt:
        wrapped = isolate_user_request(turn_prompt)
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and _message_has_wrapped_turn_prompt(message, wrapped):
                return index
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if _is_human_message(message) and _message_matches_turn_prompt(message, turn_prompt):
                return index
    start = 0
    for index, message in enumerate(messages[:-1]):
        if _is_final_ai_message(message) and _is_human_message(messages[index + 1]):
            start = index + 1
    return start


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


class _DelegationStreamSink:
    """Приёмник обёртки субагента: кладёт её события в очередь запуска.

    Вызывается синхронно из графа в том же event loop, поэтому неблокирующая
    запись в очередь безопасна.
    """

    def __init__(self, queue: asyncio.Queue[tuple[str, Any]], accumulator: _ProjectionAccumulator) -> None:
        self._queue = queue
        self._accumulator = accumulator

    def begin(self, subagent: str) -> str | None:
        """Зарезервировать незавершённый вызов `task` для этого субагента."""
        return self._accumulator.begin_delegation(subagent)

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        """Передать сырое событие субагента основному циклу executor'а."""
        self._queue.put_nowait(('delegation', (kind, dict(payload))))


async def _pump_graph_stream(stream: Any, queue: asyncio.Queue[tuple[str, Any]]) -> None:
    """Переложить графовый стрим в общую очередь, не блокируя события субагента.

    Отдельная задача нужна, потому что `async for` по графу блокируется на всё
    время работы узла-субагента; без очереди его deltas пришли бы одним пакетом.
    """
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
