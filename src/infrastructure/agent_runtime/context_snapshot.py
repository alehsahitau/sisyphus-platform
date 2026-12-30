"""Снимок окна контекста модели и разбор директивы `/compact` на границе executor'а.

Вынесено из `projection.py` и `executor.py`, чтобы расчёт последнего достоверного
контекста корневой модели, фильтрация служебных чанков суммаризации и снятие
заголовка `/compact [focus]` оставались компактными и независимыми.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import contextmanager
from itertools import count
from typing import TYPE_CHECKING, Any

from src.agent_core.agents.middlewares.compaction_control import (
    MANUAL_COMPACTION_CONFIG_KEY,
    bind_summary_usage_recorder,
    reset_summary_usage_recorder,
)
from src.application.runs.compaction import (
    CompactionOutcome,
    CompactionResult,
    ContextSnapshot,
    parse_compact_prompt,
)

if TYPE_CHECKING:
    from collections.abc import Generator

    from src.agent_core.agents.middlewares.compaction_control import ManualCompactionOutcome
    from src.infrastructure.agent_runtime.usage import LatestContextUsage, UsageLedger

__all__ = [
    'build_context_snapshot_payload',
    'is_summarization_message_obj',
    'is_summarization_stream_chunk',
    'prepare_manual_compaction_turn',
    'summary_usage_scope',
]


@contextmanager
def summary_usage_scope(
    usage_ledger: UsageLedger,
    *,
    provider: str,
    model_name: str,
) -> Generator[None]:
    """Привязать запись usage служебных вызовов суммаризации в `usage_ledger` запуска.

    Токены суммаризации попадают в общий `usage`, `cost_usd`, `max_total_tokens`
    и `max_cost_usd` запуска, но `source=('summarization', seq)` исключает их из
    `latest_root_context` (оценки окна корневой модели).
    """
    seq = count(1)

    def _record(message: Any, model_hint: str) -> None:
        usage_ledger.record_message(
            message,
            provider=provider,
            model=model_hint or model_name,
            scope='root',
            source=('summarization', next(seq)),
        )

    previous = bind_summary_usage_recorder(_record)
    try:
        yield
    finally:
        reset_summary_usage_recorder(previous)


def prepare_manual_compaction_turn(prompt: str, run_id: str) -> tuple[str, dict[str, Any] | None]:
    """Снять директиву `/compact [focus]` перед передачей хода модели.

    Returns:
        Пара `(effective_prompt, configurable_entry)`. Если директива отсутствует
        или передан одиночный `/compact` без тела хода, возвращается исходный
        `prompt` и `None` (одиночная команда обрабатывается в UI-draft).
    """
    parsed = parse_compact_prompt(prompt)
    if parsed.is_compact and not parsed.standalone:
        return parsed.body, {
            MANUAL_COMPACTION_CONFIG_KEY: {
                'request_id': run_id,
                'focus': parsed.focus,
            }
        }
    return prompt, None


_STREAM_CHUNK_PAIR_LEN = 2


def is_summarization_message_obj(message: Any) -> bool:
    """Служебное сообщение суммаризации (`lc_source == 'summarization'`)."""
    additional = getattr(message, 'additional_kwargs', None)
    return isinstance(additional, Mapping) and bool(additional.get('lc_source') == 'summarization')


def is_summarization_stream_chunk(mode: str | None, payload: Any) -> bool:
    """Отфильтровать потоковый чанк служебного вызова суммаризации.

    `SummarizationMiddleware` запускает суммаризатор с тегом
    `langsmith:nostream` и метаданными `lc_source='summarization'`. В режиме
    `messages` эти чанки не должны превращаться в `message.delta`,
    `reasoning.delta` или подменять последнюю оценку контекста корневой модели.
    """
    if mode != 'messages':
        return False
    message = payload
    metadata: Any = None
    if isinstance(payload, tuple) and len(payload) >= _STREAM_CHUNK_PAIR_LEN:
        message, metadata = payload[0], payload[1]
    if isinstance(metadata, Mapping):
        if metadata.get('lc_source') == 'summarization':
            return True
        tags = metadata.get('tags')
        if isinstance(tags, (list, tuple, set, frozenset)) and 'langsmith:nostream' in tags:
            return True
    return is_summarization_message_obj(message)


def _normalize_model_id(name: str) -> str:
    """Нормализовать имя модели (нижний регистр, без префикса `provider/`)."""
    cleaned = name.strip().lower()
    if '/' in cleaned:
        cleaned = cleaned.rsplit('/', 1)[-1]
    return cleaned


_MODEL_VERSION_SUFFIX_RE = re.compile(r'^(?:-(?:\d{8}|\d{4}-\d{2}-\d{2}|latest)|@[a-z0-9._-]+)$')


def _models_match(configured: str, actual: str) -> bool:
    """Проверить, относится ли фактический `model` ответа к той же модели.

    Провайдеры часто возвращают датированный/резолвленный идентификатор
    (`gpt-5-2026-04-01`, `claude-sonnet-4-20250514`, `gpt-5-latest`, `gpt-5@20260401`,
    `openai/gpt-5`) вместо короткого имени профиля: для них окно профиля валидно.
    Другая модель или вариант семейства (`gpt-5` vs `gpt-5-mini`, `claude-sonnet-4`
    vs `claude-sonnet-4-5`) даёт `False`, и окно честно помечается неизвестным.
    """
    cfg = _normalize_model_id(configured)
    act = _normalize_model_id(actual)
    if not cfg or not act or cfg == act:
        return True
    if act.startswith(cfg) and _MODEL_VERSION_SUFFIX_RE.match(act[len(cfg) :]):
        return True
    return bool(cfg.startswith(act) and _MODEL_VERSION_SUFFIX_RE.match(cfg[len(act) :]))


def build_context_snapshot_payload(
    *,
    latest: LatestContextUsage | None,
    provider: str,
    model_name: str,
    context_window: int | None,
    compaction: ManualCompactionOutcome | None = None,
) -> dict[str, Any] | None:
    """Собрать `run.terminal.context` отдельно от суммарного `usage`.

    Размер окна (`context_window`) прикладывается только для фактической модели
    последнего вызова: если модель сменилась fallback/gearshift-ом и её лимит
    нам неизвестен, окно честно остаётся `None` (неизвестно).
    """
    resolved_provider = (latest.provider if latest is not None and latest.provider else provider).strip()
    resolved_model = (latest.model if latest is not None and latest.model else model_name).strip()

    window: int | None = (
        context_window
        if isinstance(context_window, int) and not isinstance(context_window, bool) and context_window > 0
        else None
    )
    if window is not None and not _models_match(model_name, resolved_model):
        window = None

    compaction_dto = (
        CompactionResult(
            status=CompactionOutcome(compaction.status),
            messages_compacted=compaction.messages_compacted,
            focus_applied=compaction.focus_applied,
        )
        if compaction is not None
        else None
    )
    snapshot = ContextSnapshot(
        input_tokens=latest.input_tokens if latest is not None else None,
        context_window=window,
        cache_read_tokens=latest.cache_read_tokens if latest is not None else None,
        provider=resolved_provider,
        model=resolved_model,
        compaction=compaction_dto,
    )
    if not snapshot.has_any_data():
        return None
    return snapshot.to_payload()
