"""Фабрика `SummarizationMiddleware` из `deepagents` для управления окном контекста.

`create_deep_agent()` по умолчанию ставит суммаризатор с `.name ==
'SummarizationMiddleware'`. Переданный экземпляр заменяет встроенный по этому
имени на месте, поэтому история выгружается в тот же backend, что и файлы агента.

Поверх штатного offload/media-механизма добавлены:
    * детерминированный `[ANCHOR_INDEX]` из сжимаемой части истории;
    * структурированный блок `[SESSION_SUMMARY]` и честный `[RECOVERY_HINT]`;
    * `tail_mode='lean'` — ограничение дословного хвоста и стабы старых
      `ToolMessage` без потери media-ссылок;
    * тихий pre-compaction `memoryFlush` через порт `MemoryFlushPort`;
    * опциональный `prepare_ahead` — фоновый черновик сводки с проверкой
      неизменности диапазона сообщений.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import re
import threading
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from deepagents.middleware.summarization import (
    DEEPAGENTS_DEFAULT_SUMMARY_PROMPT,
    SUMMARIZATION_EVENT_KEY,
    SummarizationMiddleware,
    _is_context_overflow,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.agents.middlewares.anchor_index import AnchorIndex, extract_anchor_index
from src.agent_core.agents.middlewares.context_budget import (
    lean_tail_token_limit,
    profile_max_input_tokens,
)
from src.agent_core.agents.middlewares.manual_compaction import (
    MANUAL_FOCUS_VAR,
    apply_focus_to_agent_prompt_call,
    atry_manual_compaction,
    extract_directive_for_request,
    install_focus_prompt_hook,
    try_manual_compaction,
)
from src.agent_core.agents.middlewares.memory_flush import (
    MemoryFlushPort,
    MemoryFlushRequest,
    build_memory_flush_note,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain.agents.middleware import ClearToolUsesEdit
    from langchain.agents.middleware.context_editing import TokenCounter
    from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
    from langchain_core.language_models import BaseChatModel

    from src.agent_core.agents.settings import TailMode

__all__ = [
    'DEFAULT_COMPACTION_SUMMARY_PROMPT',
    'RECOVERY_HINT_TEXT',
    'SUMMARIZATION_EVENT_KEY',
    'ContextEditSummarizationMiddleware',
    'SummarizationMiddleware',
    'SummarizationWindowSpec',
    'create_summarization_middleware',
    'format_compaction_summary',
    'model_max_input_tokens',
]

_log = get_logger(__name__)

type SummarizationWindowSpec = (
    tuple[Literal['messages'], int] | tuple[Literal['tokens'], int] | tuple[Literal['fraction'], float]
)

#: Текстовые маркеры блоков итоговой сводки сжатия.
ANCHOR_INDEX_HEADER = '[ANCHOR_INDEX]'
SESSION_SUMMARY_HEADER = '[SESSION_SUMMARY]'
RECOVERY_HINT_HEADER = '[RECOVERY_HINT]'

RECOVERY_HINT_TEXT = (
    'Детали сжатых ходов остались в истории сообщений и, если выгрузка удалась, '
    'в файле истории, указанном в сообщении сводки. Для поиска диалогов по названию '
    'доступен `session_search`; он не ищет по содержимому сообщений.'
)

_SESSION_SUMMARY_INSTRUCTIONS = """<instructions>
The conversation history below will be replaced with the context you extract in this step.
You want to ensure that you don't repeat any actions you've already completed, so the context
you extract from the conversation history should be focused on the most important information
to your overall goal.

You should structure your summary using the following sections. Each section acts as a checklist -
you must populate it with relevant information or explicitly state "None" if there is nothing to report:

## Цель
What is the user's primary goal or request? What overall task are you trying to accomplish?

## Решения
Important decisions, conclusions, strategies, and the reasoning behind them. Document rejected
options and why they were not pursued.

## Открытые вопросы
What remains unresolved or needs confirmation from the user or another tool?

## Мутации
What artifacts, files, or state were created, modified, or accessed during this conversation?
List specific paths/identifiers and briefly describe each change.
</instructions>"""

_INSTRUCTIONS_PATTERN = re.compile(r'<instructions>.*?</instructions>', re.DOTALL)


def _build_default_summary_prompt() -> str:
    """Собрать дефолтный промпт сводки с требуемыми разделами и media-блоком.

    `DEEPAGENTS_DEFAULT_SUMMARY_PROMPT` несёт media-reference addendum и
    контрактный маркер `<messages>`; заменяется только содержимое
    `<instructions>...</instructions>`, остальная часть сохраняется без копии.
    """
    match = _INSTRUCTIONS_PATTERN.search(DEEPAGENTS_DEFAULT_SUMMARY_PROMPT)
    if match is None:
        return DEEPAGENTS_DEFAULT_SUMMARY_PROMPT
    return (
        DEEPAGENTS_DEFAULT_SUMMARY_PROMPT[: match.start()]
        + _SESSION_SUMMARY_INSTRUCTIONS
        + DEEPAGENTS_DEFAULT_SUMMARY_PROMPT[match.end() :]
    )


DEFAULT_COMPACTION_SUMMARY_PROMPT = _build_default_summary_prompt()

#: Максимум записей LRU-кэша черновиков `prepare_ahead` (по `(user_id, thread_id)`).
_MAX_PREPARE_AHEAD_ENTRIES = 64
#: Максимум одновременно работающих фоновых задач `prepare_ahead`.
_MAX_PREPARE_AHEAD_TASKS = 4
#: Максимум записей LRU-памяти уже сработавших `memoryFlush`.
_MAX_FLUSH_MARKS = 256
#: Доля порога суммаризации, при которой допустима фоновая подготовка черновика.
_PREPARE_AHEAD_FACTOR = 0.85
#: Префикс стаба старого результата инструмента в `lean`-хвосте.
_COLLAPSED_TOOL_PREFIX = '[tool_result collapsed:'
#: Длина пары `(kind, value)` normalизованного trigger.
_TRIGGER_ARITY = 2

DEFAULT_MEMORY_FLUSH_LEAD_FRACTION = 0.05


def model_max_input_tokens(model: BaseChatModel | None) -> int | None:
    """Вернуть `profile['max_input_tokens']`, если профиль задаёт целое число токенов."""
    return profile_max_input_tokens(model)


def format_compaction_summary(*, anchors: AnchorIndex | str, summary: str) -> str:
    """Собрать итоговый текст сводки из трёх блоков и честного recovery hint.

    Args:
        anchors: Готовый `AnchorIndex` (или уже отрендеренный блок).
        summary: Текст LLM-сводки (цель, решения, открытые вопросы, мутации).

    Returns:
        Текст для `_build_new_messages_with_path` с `[ANCHOR_INDEX]`,
        `[SESSION_SUMMARY]` и `[RECOVERY_HINT]`; якоря не перефразируются.
    """
    anchor_block = anchors.render_block() if isinstance(anchors, AnchorIndex) else anchors
    body = summary.strip() if isinstance(summary, str) else ''
    if not body:
        body = 'Нет данных.'
    return f'{anchor_block}\n\n{SESSION_SUMMARY_HEADER}\n{body}\n\n{RECOVERY_HINT_HEADER}\n{RECOVERY_HINT_TEXT}'


@dataclass(frozen=True, slots=True)
class _PrepareEntry:
    """Состояние фонового черновика для одного `(user_id, thread_id)`."""

    fingerprint: str
    status: Literal['pending', 'ready', 'failed']
    text: str | None = None


class ContextEditSummarizationMiddleware(SummarizationMiddleware):
    """Суммаризатор с очисткой tool results, AnchorIndex, lean-хвостом и flush.

    Наследует state-схему `deepagents`, поэтому `_summarization_event`,
    offload истории и media-механика остаются штатными. В `lean`-режиме
    дословный хвост ограничивается токенным бюджетом, но последние
    `min_tail_user_messages` реальных `HumanMessage` не теряются; старые
    `ToolMessage` внутри хвоста заменяются однострочным стабом.
    """

    excluded_as = SummarizationMiddleware

    def __init__(  # noqa: PLR0913 - явный DI параметров сжатия и flush
        self,
        model: BaseChatModel | str,
        *,
        backend: BackendProtocol,
        clear_tool_uses_edit: ClearToolUsesEdit | None = None,
        tail_mode: TailMode = 'lean',
        min_tail_user_messages: int = 2,
        context_window: int | None = None,
        memory_flush: MemoryFlushPort | None = None,
        memory_flush_enabled: bool = True,
        memory_flush_trigger: SummarizationWindowSpec | None = None,
        memory_flush_lead_fraction: float = DEFAULT_MEMORY_FLUSH_LEAD_FRACTION,
        prepare_ahead_enabled: bool = False,
        prepare_ahead_threshold: SummarizationWindowSpec | None = None,
        context_provider: Callable[[], Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        """Собрать суммаризатор с очисткой результатов до проверки порога."""
        super().__init__(model, backend=backend, **kwargs)
        if tail_mode not in {'lean', 'legacy'}:
            raise ValueError(f'tail_mode должен быть lean или legacy; получено {tail_mode!r}')
        if min_tail_user_messages < 1:
            raise ValueError('min_tail_user_messages должен быть не меньше 1')
        if context_window is not None and context_window <= 0:
            raise ValueError('context_window должен быть положительным')
        self._clear_tool_uses_edit = clear_tool_uses_edit
        self._tail_mode: TailMode = tail_mode
        self._min_tail_user_messages = min_tail_user_messages
        self._context_window = context_window if context_window is not None else self._get_profile_limits()
        self._tail_token_limit = lean_tail_token_limit(self._context_window)
        self._memory_flush = memory_flush
        self._memory_flush_enabled = memory_flush_enabled
        self._memory_flush_trigger = memory_flush_trigger or self._derive_memory_flush_trigger(
            memory_flush_lead_fraction
        )
        self._prepare_ahead_enabled = prepare_ahead_enabled
        self._prepare_ahead_threshold = prepare_ahead_threshold or self._derive_trigger_threshold(_PREPARE_AHEAD_FACTOR)
        self._context_provider = context_provider or _runtime_configurable
        self._flush_marks: OrderedDict[str, None] = OrderedDict()
        self._applied_manual_requests: OrderedDict[str, None] = OrderedDict()
        self._prepare_entries: OrderedDict[tuple[str, str], _PrepareEntry] = OrderedDict()
        self._prepare_tasks: set[asyncio.Task[Any]] = set()
        self._cache_lock = threading.Lock()
        install_focus_prompt_hook(self)

    @property
    def name(self) -> str:
        """Вернуть публичный слот `SummarizationMiddleware` для замены core."""
        return 'SummarizationMiddleware'

    @property
    def tail_mode(self) -> TailMode:
        """Режим дословного хвоста (для диагностики/тестов)."""
        return self._tail_mode

    @property
    def tail_token_limit(self) -> int:
        """Токенный предел `lean`-хвоста для эффективного окна модели."""
        return self._tail_token_limit

    def _edited_request(self, request: ModelRequest[Any]) -> ModelRequest[Any] | None:
        """Вернуть request после очистки, если она опускает токены ниже порога."""
        if self._clear_tool_uses_edit is None:
            return None
        effective = self._get_effective_messages(request)
        total = self._count_tokens(effective, request.system_message, request.tools)
        if not self._should_summarize(effective, total):
            return None
        edited = deepcopy(list(effective))
        self._clear_tool_uses_edit.apply(edited, count_tokens=self.token_counter)
        edited_total = self._count_tokens(edited, request.system_message, request.tools)
        if self._should_summarize(edited, edited_total):
            return None
        return request.override(messages=edited)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        """Обработать ручной `/compact`, очистку tool results и штатную суммаризацию."""
        directive = extract_directive_for_request(self, request)
        if directive is not None:
            manual = try_manual_compaction(self, request, handler, directive)
            if manual is not None:
                return manual
        edited = self._edited_request(request)
        if edited is None:
            return super().wrap_model_call(request, handler)
        try:
            return handler(edited)
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            return super().wrap_model_call(request, handler)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        """Асинхронный twin: ручной `/compact`, flush/prepare-ahead, очистка/суммаризация."""
        directive = extract_directive_for_request(self, request)
        if directive is not None:
            manual = await atry_manual_compaction(self, request, handler, directive)
            if manual is not None:
                return manual
        effective = self._get_effective_messages(request)
        total_tokens = self._count_tokens(effective, request.system_message, request.tools)
        await self._maybe_flush_memory(effective, total_tokens)
        self._maybe_schedule_prepare_ahead(effective, total_tokens)
        edited = self._edited_request(request)
        if edited is None:
            return await super().awrap_model_call(request, handler)
        try:
            return await handler(edited)
        except Exception as exc:
            if not _is_context_overflow(exc):
                raise
            return await super().awrap_model_call(request, handler)

    def _agent_prompt_summary_call(self) -> tuple[ModelRequest[Any], Callable[[ModelRequest[Any]], Any]] | None:
        """Добавить изолированный фокус к agent-prompt reuse сводке с проверкой бюджета."""
        return apply_focus_to_agent_prompt_call(self, super()._agent_prompt_summary_call())

    # --- AnchorIndex + структурированная сводка ---

    def _create_summary(self, messages_to_summarize: list[Any]) -> str:
        """Сгенерировать сводку с детерминированным AnchorIndex и тремя блоками."""
        cached = self._take_prepared_summary(messages_to_summarize)
        if cached is not None:
            return cached
        raw = super()._create_summary(messages_to_summarize)
        return self._compose_summary(messages_to_summarize, raw)

    async def _acreate_summary(self, messages_to_summarize: list[Any]) -> str:
        """Асинхронный twin: переиспользовать готовый черновик или сгенерировать сводку."""
        cached = self._take_prepared_summary(messages_to_summarize)
        if cached is not None:
            return cached
        raw = await super()._acreate_summary(messages_to_summarize)
        return self._compose_summary(messages_to_summarize, raw)

    def _compose_summary(self, messages: Sequence[Any], raw_summary: str) -> str:
        """Вставить детерминированный AnchorIndex и обязательные блоки вокруг LLM-текста."""
        anchors = extract_anchor_index(messages)
        return format_compaction_summary(anchors=anchors, summary=raw_summary)

    # --- Tail mode ---

    def _determine_cutoff_index(self, messages: list[Any]) -> int:
        """Выбрать cutoff с учётом `tail_mode='lean'` и минимального числа HumanMessage."""
        cutoff = super()._determine_cutoff_index(messages)
        if self._tail_mode != 'lean' or not messages:
            return cutoff
        return self._lean_cutoff(messages, cutoff)

    def _lean_cutoff(self, messages: list[Any], base_cutoff: int) -> int:
        """Ограничить хвост токенным бюджетом, сохранив последние реальные HumanMessage."""
        if len(messages) <= 1:
            return base_cutoff
        protected = self._protected_human_start(messages)
        cutoff = min(base_cutoff, protected) if protected is not None else base_cutoff
        upper = protected if protected is not None else len(messages) - 1
        upper = max(cutoff, min(upper, len(messages) - 1))
        if cutoff >= upper:
            return cutoff
        if self._tail_tokens(messages, cutoff) <= self._tail_token_limit:
            return cutoff
        candidate = self._find_lean_cutoff(messages, cutoff, upper, self._tail_token_limit)
        safe = self._lc_helper._find_safe_cutoff_point(messages, candidate)
        safe = max(safe, cutoff)
        if protected is not None:
            safe = min(safe, protected)
        return min(safe, len(messages) - 1)

    def _protected_human_start(self, messages: list[Any]) -> int | None:
        """Индекс самого раннего из последних `min_tail_user_messages` реальных людей.

        Сообщение с индексом 0 не защищается: иначе один длинный ход с
        единственным `HumanMessage` в начале навсегда запрещал бы сжатие.
        Последние реальные `HumanMessage` после первого сохраняются дословно
        даже сверх токенного бюджета `lean`-хвоста.
        """
        human_indices = [
            index for index, message in enumerate(messages) if _is_real_human_message(message) and index > 0
        ]
        if not human_indices:
            return None
        keep = min(self._min_tail_user_messages, len(human_indices))
        return human_indices[-keep]

    def _tail_tokens(self, messages: list[Any], start: int) -> int:
        """Посчитать токены суффикса `messages[start:]` без usage-масштабирования."""
        return int(self._lc_helper._partial_token_counter(messages[start:]))

    def _find_lean_cutoff(self, messages: list[Any], lower: int, upper: int, limit: int) -> int:
        """Бинарным поиском найти минимальный start в [lower, upper] с хвостом <= limit."""
        if self._tail_tokens(messages, upper) > limit:
            return upper
        lo, hi = lower, upper
        while lo < hi:
            mid = (lo + hi) // 2
            if self._tail_tokens(messages, mid) <= limit:
                hi = mid
            else:
                lo = mid + 1
        return lo

    def _partition_messages(
        self,
        conversation_messages: list[Any],
        cutoff_index: int,
    ) -> tuple[list[Any], list[Any]]:
        """Разделить историю и в `lean`-режиме сократить старые ToolMessage хвоста."""
        to_summarize, preserved = super()._partition_messages(conversation_messages, cutoff_index)
        if self._tail_mode == 'lean' and preserved:
            preserved = _stub_old_tool_messages(preserved)
        return to_summarize, preserved

    # --- Pre-compaction memoryFlush ---

    async def _maybe_flush_memory(
        self,
        messages: list[Any],
        total_tokens: int,
        *,
        force: bool = False,
    ) -> None:
        """Тихо записать неподтверждённые заметки в inbox перед сжатием.

        Срабатывает один раз на `(user_id, thread_id, run_id)` при достижении
        soft-порога (или безусловно при `force=True` для ручного `/compact`);
        выключенная память/ошибка порта не отменяют ход. Отметка ставится
        только после непустой заметки (пустой проход не расходует попытку);
        ошибка записи реальной заметки тоже не повторяется бесконечно.
        """
        if not self._memory_flush_enabled or self._memory_flush is None:
            return
        trigger = self._memory_flush_trigger
        if not force and (trigger is None or not _threshold_reached(messages, total_tokens, trigger)):
            return
        context = self._context_values()
        user_id = _clean_str(context.get('user_id'))
        if user_id is None:
            return
        run_id = _clean_str(context.get('run_id'))
        thread_id = _clean_str(context.get('thread_id'))
        key = _flush_mark_key(user_id, thread_id, run_id, messages)
        cutoff = self._determine_cutoff_index(messages)
        compactable = messages[:cutoff] if cutoff > 0 else messages[:-1]
        note = build_memory_flush_note(compactable, run_id=run_id)
        if not note:
            return
        if not self._mark_flush_once(key):
            return
        try:
            await self._memory_flush.flush(
                MemoryFlushRequest(user_id=user_id, note=note, run_id=run_id, thread_id=thread_id)
            )
        except Exception as exc:  # noqa: BLE001 - flush не должен ронять run
            _log.warning(
                'memory flush не выполнен',
                extra={
                    'event': 'memory_flush_failed',
                    'user_id': user_id,
                    'run_id': run_id,
                    'error_type': type(exc).__name__,
                },
            )

    def _mark_flush_once(self, key: str) -> bool:
        """Запомнить ключ flush в ограниченном LRU; `False` — уже выполнялся."""
        with self._cache_lock:
            if key in self._flush_marks:
                return False
            self._flush_marks[key] = None
            while len(self._flush_marks) > _MAX_FLUSH_MARKS:
                self._flush_marks.popitem(last=False)
            return True

    def _derive_memory_flush_trigger(self, lead_fraction: float) -> SummarizationWindowSpec | None:
        """Вывести soft-порог flush из trigger, если он не передан явно."""
        trigger = self._plain_trigger()
        if trigger is None:
            return None
        kind, value = trigger
        if kind == 'fraction':
            if self._context_window is None:
                return None
            soft = max(0.0, float(value) - lead_fraction)
            return ('tokens', max(1, int(self._context_window * soft))) if soft > 0 else None
        if kind not in {'messages', 'tokens'}:
            return None
        scaled = float(value) * max(0.0, 1.0 - lead_fraction)
        if scaled <= 0:
            return None
        threshold = max(1, int(scaled))
        return ('messages', threshold) if kind == 'messages' else ('tokens', threshold)

    def _derive_trigger_threshold(self, factor: float) -> SummarizationWindowSpec | None:
        """Вывести порог (например, 0.85*trigger) из настроенного trigger."""
        trigger = self._plain_trigger()
        if trigger is None:
            return None
        kind, value = trigger
        if kind == 'fraction':
            if self._context_window is None:
                return None
            return ('tokens', max(1, int(self._context_window * float(value) * factor)))
        if kind not in {'messages', 'tokens'}:
            return None
        threshold = max(1, int(float(value) * factor))
        return ('messages', threshold) if kind == 'messages' else ('tokens', threshold)

    def _plain_trigger(self) -> tuple[str, int | float] | None:
        """Нормализовать первый clause trigger к паре `(kind, value)`."""
        raw = getattr(self._lc_helper, 'trigger', None)
        if not isinstance(raw, tuple) or len(raw) != _TRIGGER_ARITY:
            return None
        kind, value = raw
        if kind in {'messages', 'tokens'} and isinstance(value, int) and not isinstance(value, bool):
            return (str(kind), value)
        if kind == 'fraction' and isinstance(value, (int, float)) and not isinstance(value, bool):
            return ('fraction', float(value))
        return None

    # --- Prepare ahead ---

    def _maybe_schedule_prepare_ahead(
        self,
        messages: list[Any],
        total_tokens: int,
    ) -> None:
        """Запустить фоновую подготовку черновика при достижении 0.85*trigger."""
        if (
            not self._prepare_ahead_enabled
            or self._prepare_ahead_threshold is None
            or not _threshold_reached(messages, total_tokens, self._prepare_ahead_threshold)
            or self._should_summarize(messages, total_tokens)
            or len(self._prepare_tasks) >= _MAX_PREPARE_AHEAD_TASKS
        ):
            return
        context = self._context_values()
        user_id = _clean_str(context.get('user_id'))
        thread_id = _clean_str(context.get('thread_id'))
        if user_id is None or thread_id is None:
            return
        truncated_messages, _ = self._truncate_args(messages, total_tokens)
        cutoff = self._determine_cutoff_index(truncated_messages)
        if cutoff <= 0:
            return
        prefix = list(truncated_messages[:cutoff])
        fingerprint = _range_fingerprint(prefix)
        if not self._mark_prepare_pending(user_id, thread_id, fingerprint):
            return
        try:
            task = asyncio.create_task(
                self._prepare_ahead(user_id, thread_id, fingerprint, prefix),
                context=contextvars.Context(),
                name='summarization-prepare-ahead',
            )
        except RuntimeError as exc:
            self._discard_prepare_pending(user_id, thread_id, fingerprint)
            _log.warning(
                'не удалось запустить подготовку черновика сводки',
                extra={'event': 'prepare_ahead_schedule_failed', 'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return
        self._prepare_tasks.add(task)
        task.add_done_callback(
            partial(
                self._on_prepare_done,
                user_id=user_id,
                thread_id=thread_id,
                fingerprint=fingerprint,
            )
        )

    def _mark_prepare_pending(
        self,
        user_id: str,
        thread_id: str,
        fingerprint: str,
    ) -> bool:
        """Зарезервировать слот черновика; `False`, если он уже готовится/готов/провален."""
        key = (user_id, thread_id)
        with self._cache_lock:
            existing = self._prepare_entries.get(key)
            if (
                existing is not None
                and existing.fingerprint == fingerprint
                and existing.status
                in {
                    'pending',
                    'ready',
                    'failed',
                }
            ):
                return False
            self._prepare_entries[key] = _PrepareEntry(fingerprint=fingerprint, status='pending')
            self._prepare_entries.move_to_end(key)
            while len(self._prepare_entries) > _MAX_PREPARE_AHEAD_ENTRIES:
                self._prepare_entries.popitem(last=False)
            return True

    async def _prepare_ahead(
        self,
        user_id: str,
        thread_id: str,
        fingerprint: str,
        prefix: list[Any],
    ) -> None:
        """Фоново подготовить сводку на модели суммаризации; ошибки не роняют run.

        Отдельного `auxiliary.compression`-механизма в репозитории нет, поэтому
        черновик готовится на модели суммаризации (fallback), без agent-prompt
        reuse и без изменения checkpoint state.
        """
        try:
            raw = await self._lc_helper._acreate_summary(prefix)
            text = self._compose_summary(prefix, raw)
        except Exception as exc:  # noqa: BLE001 - черновик опционален
            _log.warning(
                'подготовка черновика сводки не удалась',
                extra={'event': 'prepare_ahead_failed', 'user_id': user_id, 'error_type': type(exc).__name__},
            )
            self._finish_prepare(user_id, thread_id, fingerprint, status='failed', text=None)
            return
        self._finish_prepare(user_id, thread_id, fingerprint, status='ready', text=text)

    def _finish_prepare(
        self,
        user_id: str,
        thread_id: str,
        fingerprint: str,
        *,
        status: Literal['ready', 'failed'],
        text: str | None,
    ) -> None:
        """Сохранить результат задачи, только если ожидающий слот ещё актуален."""
        key = (user_id, thread_id)
        with self._cache_lock:
            current = self._prepare_entries.get(key)
            if current is None or current.status != 'pending' or current.fingerprint != fingerprint:
                return
            self._prepare_entries[key] = _PrepareEntry(fingerprint=fingerprint, status=status, text=text)
            self._prepare_entries.move_to_end(key)
            while len(self._prepare_entries) > _MAX_PREPARE_AHEAD_ENTRIES:
                self._prepare_entries.popitem(last=False)

    def _discard_prepare_pending(self, user_id: str, thread_id: str, fingerprint: str) -> None:
        """Снять ожидающий слот, если задача отменена/не запустилась."""
        key = (user_id, thread_id)
        with self._cache_lock:
            current = self._prepare_entries.get(key)
            if current is not None and current.status == 'pending' and current.fingerprint == fingerprint:
                self._prepare_entries.pop(key, None)

    def _on_prepare_done(
        self,
        task: asyncio.Task[Any],
        *,
        user_id: str,
        thread_id: str,
        fingerprint: str,
    ) -> None:
        """Убрать задачу из учёта и очистить слот при отмене/неожиданной ошибке."""
        self._prepare_tasks.discard(task)
        if task.cancelled():
            self._discard_prepare_pending(user_id, thread_id, fingerprint)
            return
        exc = task.exception()
        if exc is not None:
            _log.warning(
                'фоновая подготовка черновика сводки упала',
                extra={'event': 'prepare_ahead_failed', 'user_id': user_id, 'error_type': type(exc).__name__},
            )
            self._discard_prepare_pending(user_id, thread_id, fingerprint)

    def cancel_prepare_ahead(self) -> None:
        """Отменить незавершённые фоновые черновики (shutdown/cleanup)."""
        for task in list(self._prepare_tasks):
            task.cancel()

    def _take_prepared_summary(self, messages: Sequence[Any]) -> str | None:
        """Вернуть готовый черновик, только если диапазон не изменился и нет фокуса."""
        if MANUAL_FOCUS_VAR.get():
            return None
        context = self._context_values()
        user_id = _clean_str(context.get('user_id'))
        thread_id = _clean_str(context.get('thread_id'))
        if user_id is None or thread_id is None:
            return None
        key = (user_id, thread_id)
        fingerprint = _range_fingerprint(messages)
        with self._cache_lock:
            entry = self._prepare_entries.get(key)
            if entry is None:
                return None
            self._prepare_entries.pop(key, None)
            if entry.status == 'ready' and entry.fingerprint == fingerprint and entry.text:
                return entry.text
            return None

    def _context_values(self) -> Mapping[str, Any]:
        """Вернуть безопасный снимок `configurable` без исключений наружу."""
        try:
            values = self._context_provider()
        except Exception as exc:  # noqa: BLE001 - недоступный контекст не должен менять ход
            _log.debug('summarization: контекст запуска недоступен', extra={'error_type': type(exc).__name__})
            return {}
        return values if isinstance(values, Mapping) else {}


def _stub_old_tool_messages(preserved_messages: list[Any]) -> list[Any]:
    """Заменить старые `ToolMessage` хвоста однострочными стабами.

    Свежие результаты последнего вызова инструментов (по `tool_call_id`
    последнего `AIMessage.tool_calls`) и сообщения с media-ссылками остаются
    дословно; остальные `ToolMessage` получают имя инструмента и статус.
    """
    names_by_call = _tool_names_by_call(preserved_messages)
    keep_ids = _fresh_tool_call_ids(preserved_messages)
    last_tool_index = max(
        (index for index, message in enumerate(preserved_messages) if isinstance(message, ToolMessage)),
        default=-1,
    )
    result: list[Any] = []
    for index, message in enumerate(preserved_messages):
        if not isinstance(message, ToolMessage) or _has_media_reference(message):
            result.append(message)
            continue
        if last_tool_index == index and not keep_ids:
            result.append(message)
            continue
        call_id = message.tool_call_id
        if call_id and call_id in keep_ids:
            result.append(message)
            continue
        tool_name = (
            message.name if isinstance(message.name, str) and message.name else names_by_call.get(str(call_id or ''))
        ) or 'tool'
        status = 'error' if getattr(message, 'status', 'success') == 'error' else 'ok'
        stub = f'{_COLLAPSED_TOOL_PREFIX} {tool_name} status={status}]'
        result.append(message.model_copy(update={'content': stub}))
    return result


def _tool_names_by_call(messages: Sequence[Any]) -> dict[str, str]:
    """Собрать `tool_call_id -> tool name` из `AIMessage.tool_calls` хвоста."""
    names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls or ():
            if isinstance(call, Mapping):
                call_id = call.get('id')
                name = call.get('name')
                if isinstance(call_id, str) and isinstance(name, str) and call_id and name:
                    names[call_id] = name
    return names


def _fresh_tool_call_ids(messages: Sequence[Any]) -> set[str]:
    """Вернуть id вызовов последнего AI-сообщения с tool_calls (свежий блок результатов)."""
    for message in reversed(messages):
        if isinstance(message, AIMessage) and message.tool_calls:
            return {str(call.get('id')) for call in message.tool_calls if isinstance(call, Mapping) and call.get('id')}
    return set()


_MEDIA_MARKERS = ('<image ', '<audio ', '<video ', '<file url=')


def _has_media_reference(message: ToolMessage) -> bool:
    """Не сокращать результат, несущий media-блок или XML media-ссылку."""
    return _content_has_media(message.content)


def _content_has_media(content: Any) -> bool:
    """Рекурсивно найти media-блок/ссылку в строковом или блочном контенте."""
    if isinstance(content, str):
        return any(marker in content for marker in _MEDIA_MARKERS)
    if isinstance(content, (list, tuple)):
        return any(_content_has_media(block) for block in content)
    if isinstance(content, Mapping):
        if content.get('type') in {'image', 'audio', 'video', 'file', 'image_url'} or 'url' in content:
            return True
        return any(_content_has_media(value) for value in content.values())
    return False


def _is_real_human_message(message: Any) -> bool:
    """Отличить пользовательское сообщение от сводки/грейдера/синтетики."""
    if not isinstance(message, HumanMessage):
        return False
    additional = getattr(message, 'additional_kwargs', None)
    source = additional.get('lc_source') if isinstance(additional, Mapping) else None
    return source not in {'summarization', 'rubric_grader'}


def _range_fingerprint(messages: Sequence[Any]) -> str:
    """Стабильный SHA-256 отпечаток всего диапазона: id, роль, контент, tool-поля."""
    digest = hashlib.sha256()
    digest.update(f'{len(messages)}:'.encode('ascii'))
    for message in messages:
        encoded = json.dumps(
            _message_fingerprint_payload(message),
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
            default=str,
        ).encode('utf-8')
        digest.update(str(len(encoded)).encode('ascii'))
        digest.update(b':')
        digest.update(encoded)
        digest.update(b';')
    return digest.hexdigest()


def _message_fingerprint_payload(message: Any) -> dict[str, Any]:
    """Вернуть канонические поля сообщения для отпечатка диапазона."""
    if isinstance(message, Mapping):
        return {
            'id': message.get('id'),
            'role': message.get('role') or message.get('type'),
            'content': message.get('content'),
            'tool_calls': message.get('tool_calls'),
            'tool_call_id': message.get('tool_call_id'),
            'name': message.get('name'),
        }
    return {
        'id': getattr(message, 'id', None),
        'role': getattr(message, 'type', None) or type(message).__name__,
        'content': getattr(message, 'content', None),
        'tool_calls': getattr(message, 'tool_calls', None),
        'tool_call_id': getattr(message, 'tool_call_id', None),
        'name': getattr(message, 'name', None),
    }


def _threshold_reached(
    messages: Sequence[Any],
    total_tokens: int,
    trigger: SummarizationWindowSpec,
) -> bool:
    """Проверить достижение абсолютного порога (`tokens` или `messages`)."""
    kind, value = trigger
    if kind == 'tokens':
        return total_tokens >= int(value)
    if kind == 'messages':
        return len(messages) >= int(value)
    return False


def _clean_str(value: object) -> str | None:
    """Вернуть обрезанную непустую строку либо `None`."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _flush_mark_key(
    user_id: str,
    thread_id: str | None,
    run_id: str | None,
    messages: Sequence[Any],
) -> str:
    """Ключ однократного flush: run, иначе тред и длина/последний id истории."""
    if run_id:
        return f'{user_id}:{thread_id or "-"}:run:{run_id}'
    last_id = ''
    if messages:
        raw_id = getattr(messages[-1], 'id', None)
        last_id = raw_id if isinstance(raw_id, str) else ''
    return f'{user_id}:{thread_id or "-"}:msg:{len(messages)}:{last_id}'


def _runtime_configurable() -> Mapping[str, Any]:
    """Вернуть `configurable` активного графа LangGraph; вне графа — пусто."""
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - только на пути вызова модели
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) запуска нет
        return {}
    try:
        config = get_config()
    except Exception:  # noqa: BLE001 - вне графа (тесты middleware) запуска нет
        return {}
    if not isinstance(config, Mapping):
        return {}
    configurable = config.get('configurable')
    return configurable if isinstance(configurable, Mapping) else {}


def create_summarization_middleware(  # noqa: PLR0913 - явный DI суммаризатора
    model: BaseChatModel,
    *,
    backend: BackendProtocol,
    trigger: SummarizationWindowSpec = ('messages', 60),
    keep: SummarizationWindowSpec = ('messages', 20),
    trim_tokens_to_summarize: int | None = 4000,
    summary_prompt: str | None = None,
    truncate_args_settings: Mapping[str, Any] | None = None,
    token_counter: TokenCounter | None = None,
    clear_tool_uses_edit: ClearToolUsesEdit | None = None,
    tail_mode: TailMode = 'lean',
    min_tail_user_messages: int = 2,
    context_window: int | None = None,
    memory_flush: MemoryFlushPort | None = None,
    memory_flush_enabled: bool = True,
    memory_flush_trigger: SummarizationWindowSpec | None = None,
    memory_flush_lead_fraction: float = DEFAULT_MEMORY_FLUSH_LEAD_FRACTION,
    prepare_ahead_enabled: bool = False,
    prepare_ahead_threshold: SummarizationWindowSpec | None = None,
    context_provider: Callable[[], Mapping[str, Any]] | None = None,
) -> SummarizationMiddleware:
    """Создать суммаризатор с выгрузкой вытесненной истории в общий backend агента.

    Args:
        model: Модель, сжимающая историю диалога.
        backend: Тот же backend, что у графа агента; второй экземпляр не создаётся.
        trigger: Условие запуска суммаризации.
        keep: Сколько последних сообщений/токенов/доли окна оставлять без сжатия.
        trim_tokens_to_summarize: Лимит токенов старой истории, подаваемой в модель.
        summary_prompt: Кастомный промпт; при `None` используется промпт с
            разделами цель/решения/открытые вопросы/мутации и media-блоком.
        truncate_args_settings: Настройки укорачивания аргументов инструментов
            в старых сообщениях; `None` отключает укорачивание.
        token_counter: Общий usage-aware счётчик токенов; при `None` остаётся
            штатный счётчик `deepagents`.
        clear_tool_uses_edit: Очистка результатов инструментов перед проверкой
            порога суммаризации; при `None` порядок остаётся штатным.
        tail_mode: `lean` ограничивает дословный хвост и сокращает старые
            `ToolMessage`; `legacy` сохраняет прежнее поведение.
        min_tail_user_messages: Минимум последних реальных `HumanMessage`,
            сохраняемых дословно в `lean`-хвосте.
        context_window: Явное окно входа модели для расчёта lean-хвоста и
            производных порогов; приоритетнее `model.profile`.
        memory_flush: Порт тихого flush заметок в inbox; `None` отключает.
        memory_flush_enabled: Разрешить flush при наличии порта.
        memory_flush_trigger: Soft-порог flush; при `None` выводится из trigger.
        memory_flush_lead_fraction: Запас soft-порога от trigger (доля окна).
        prepare_ahead_enabled: Разрешить фоновый черновик сводки (дефолт выключен).
        prepare_ahead_threshold: Порог подготовки черновика; при `None` — 0.85*trigger.
        context_provider: Поставщик `configurable` запуска (для тестов/DI).

    Returns:
        Экземпляр `deepagents`-суммаризатора (`.name == 'SummarizationMiddleware'`).

    Raises:
        ValueError: Если `keep` в тех же единицах не меньше `trigger`.
    """
    if trigger[0] == keep[0] and keep[1] >= trigger[1]:
        raise ValueError(f'keep={keep} должен быть строго меньше trigger={trigger}')

    kwargs: dict[str, Any] = {
        'model': model,
        'backend': backend,
        'trigger': trigger,
        'keep': keep,
        'trim_tokens_to_summarize': trim_tokens_to_summarize,
        'summary_prompt': summary_prompt if summary_prompt is not None else DEFAULT_COMPACTION_SUMMARY_PROMPT,
    }
    if truncate_args_settings is not None:
        kwargs['truncate_args_settings'] = dict(truncate_args_settings)
    if token_counter is not None:
        kwargs['token_counter'] = token_counter
    return ContextEditSummarizationMiddleware(
        clear_tool_uses_edit=clear_tool_uses_edit,
        tail_mode=tail_mode,
        min_tail_user_messages=min_tail_user_messages,
        context_window=context_window,
        memory_flush=memory_flush,
        memory_flush_enabled=memory_flush_enabled,
        memory_flush_trigger=memory_flush_trigger,
        memory_flush_lead_fraction=memory_flush_lead_fraction,
        prepare_ahead_enabled=prepare_ahead_enabled,
        prepare_ahead_threshold=prepare_ahead_threshold,
        context_provider=context_provider,
        **kwargs,
    )
