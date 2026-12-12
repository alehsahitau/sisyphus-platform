"""Read-only диагностика запуска для агента поддержки.

Сервис отвечает на один вопрос: «что случилось с запуском этого пользователя».
Он не отдаёт тексты диалога, prompt и аргументы инструментов — только
метаданные, которые уже опубликованы в `app.run_events` как телеметрия.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from src.application.events import EventKind, RunStatus

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort

__all__ = ['MAX_RECENT_RUNS', 'RunDiagnostics', 'SupportDiagnosticsService']

#: Сколько последних запусков показывать, когда `run_id` не указан.
MAX_RECENT_RUNS = 5

#: Терминальные статусы, которые интересны поддержке в первую очередь.
_FAILED_STATUSES = frozenset({RunStatus.FAILED, RunStatus.DEGRADED})

#: Виды событий, которые служат телеметрией, а не содержимым разговора.
_TELEMETRY_KINDS = frozenset(
    {
        EventKind.TOOL_START,
        EventKind.TOOL_RESULT,
        EventKind.TOOL_ERROR,
        EventKind.APPROVAL_REQUESTED,
        EventKind.DELEGATION_START,
        EventKind.RUN_TERMINAL,
    }
)


@dataclass(slots=True)
class RunDiagnostics:
    """Компактная сводка запуска без пользовательского содержимого."""

    run_id: str
    status: str
    agent_id: str
    provider: str = ''
    model: str = ''
    created_at: str = ''
    started_at: str = ''
    finished_at: str = ''
    duration_sec: float | None = None
    error_code: str = ''
    error_message: str = ''
    degraded_reason: str = ''
    usage: dict[str, int | float] = field(default_factory=dict)
    tool_starts: dict[str, int] = field(default_factory=dict)
    tool_errors: dict[str, int] = field(default_factory=dict)
    tool_results: dict[str, int] = field(default_factory=dict)
    approvals_requested: int = 0
    delegations: dict[str, int] = field(default_factory=dict)
    event_count: int = 0
    truncated: bool = False
    recent_runs: tuple[dict[str, str], ...] = ()

    def as_payload(self) -> dict[str, Any]:
        """Словарь для envelope инструмента: только явно перечисленные поля."""
        return {
            'run_id': self.run_id,
            'status': self.status,
            'agent_id': self.agent_id,
            'provider': self.provider,
            'model': self.model,
            'created_at': self.created_at,
            'started_at': self.started_at,
            'finished_at': self.finished_at,
            'duration_sec': self.duration_sec,
            'error_code': self.error_code,
            'error_message': self.error_message,
            'degraded_reason': self.degraded_reason,
            'usage': self.usage,
            'tool_starts': self.tool_starts,
            'tool_errors': self.tool_errors,
            'tool_results': self.tool_results,
            'approvals_requested': self.approvals_requested,
            'delegations': self.delegations,
            'event_count': self.event_count,
            'truncated': self.truncated,
            'recent_runs': [dict(item) for item in self.recent_runs],
        }


class SupportDiagnosticsService:
    """Сводка запуска с проверкой владельца."""

    def __init__(
        self,
        *,
        runs: RunRepositoryPort,
        events: RunEventStorePort,
        max_events: int = 500,
        recent_limit: int = 10,
    ) -> None:
        """Сохранить порты и пределы.

        Args:
            runs: Хранилище запусков.
            events: Журнал `app.run_events`.
            max_events: Сколько событий просматривать на один запуск.
            recent_limit: Сколько последних запусков читать для выбора.
        """
        self._runs = runs
        self._events = events
        self._max_events = max(1, int(max_events))
        self._recent_limit = max(1, int(recent_limit))

    async def for_user(
        self,
        *,
        user_id: str,
        run_id: str = '',
        current_run_id: str = '',
    ) -> RunDiagnostics | None:
        """Вернуть диагностику запуска пользователя или `None`.

        `None` означает «не найдено или не принадлежит пользователю»; вызывающий
        инструмент не должен различать эти случаи в ответе модели.

        Args:
            user_id: Проверенный principal.
            run_id: Запуск; пустой — последний подходящий запуск пользователя.
            current_run_id: Текущий support-run, который исключается из выбора.
        """
        if not user_id:
            return None
        if run_id:
            record = await self._runs.get(run_id)
            if record is None or record.user_id != user_id:
                return None
            return await self._summarize(record)

        records = await self._runs.list_for_user(user_id=user_id, limit=self._recent_limit)
        candidates = [record for record in records if record.run_id != current_run_id]
        if not candidates:
            return None
        preferred = next((record for record in candidates if record.status in _FAILED_STATUSES), candidates[0])
        summary = await self._summarize(preferred)
        summary.recent_runs = tuple(_recent(record) for record in candidates[:MAX_RECENT_RUNS])
        return summary

    async def _summarize(self, record: RunRecord) -> RunDiagnostics:
        """Собрать сводку по записи запуска и его журналу."""
        events = await self._events.list_after(run_id=record.run_id, after_seq=-1, limit=self._max_events)
        summary = RunDiagnostics(
            run_id=record.run_id,
            status=record.status.value,
            agent_id=record.agent_id,
            provider=record.provider,
            model=record.model,
            created_at=_iso(record.created_at),
            started_at=_iso(record.started_at),
            finished_at=_iso(record.finished_at),
            duration_sec=_duration(record),
            error_code=record.error_code or '',
            error_message=record.error_message or '',
            event_count=len(events),
            truncated=len(events) >= self._max_events,
        )
        starts: Counter[str] = Counter()
        errors: Counter[str] = Counter()
        results: Counter[str] = Counter()
        delegations: Counter[str] = Counter()
        for event in events:
            if event.kind not in _TELEMETRY_KINDS:
                continue
            payload: dict[str, Any] = event.payload or {}
            if event.kind is EventKind.TOOL_START:
                starts[str(payload.get('tool') or '')] += 1
            elif event.kind is EventKind.TOOL_RESULT:
                results[str(payload.get('tool') or '')] += 1
            elif event.kind is EventKind.TOOL_ERROR:
                errors[str(payload.get('error_code') or payload.get('tool') or '')] += 1
            elif event.kind is EventKind.APPROVAL_REQUESTED:
                summary.approvals_requested += 1
            elif event.kind is EventKind.DELEGATION_START:
                delegations[str(payload.get('subagent') or '')] += 1
            elif event.kind is EventKind.RUN_TERMINAL:
                _apply_terminal(summary, payload)
        summary.tool_starts = _counter_dict(starts)
        summary.tool_errors = _counter_dict(errors)
        summary.tool_results = _counter_dict(results)
        summary.delegations = _counter_dict(delegations)
        return summary


def _apply_terminal(summary: RunDiagnostics, payload: dict[str, Any]) -> None:
    """Перенести безопасные поля `run.terminal` без `final_text`."""
    error = payload.get('error')
    if isinstance(error, dict):
        summary.error_code = summary.error_code or str(error.get('code') or '')
        summary.error_message = summary.error_message or str(error.get('message') or '')
    summary.degraded_reason = str(payload.get('degraded_reason') or summary.degraded_reason)
    usage = payload.get('usage')
    if isinstance(usage, dict):
        summary.usage = {str(key): value for key, value in usage.items() if isinstance(value, int | float)}
    diagnostics = payload.get('diagnostics')
    if isinstance(diagnostics, dict):
        summary.error_code = summary.error_code or str(diagnostics.get('reason') or '')


def _recent(record: RunRecord) -> dict[str, str]:
    """Строка последнего запуска для выбора без раскрытия содержимого."""
    return {
        'run_id': record.run_id,
        'status': record.status.value,
        'agent_id': record.agent_id,
        'created_at': _iso(record.created_at),
        'error_code': record.error_code or '',
    }


def _counter_dict(counter: Counter[str]) -> dict[str, int]:
    """Отбросить пустые имена и отсортировать для стабильного ответа."""
    return {name: count for name, count in sorted(counter.items()) if name}


def _iso(value: datetime | None) -> str:
    """ISO-время или пустая строка."""
    return value.isoformat() if value is not None else ''


def _duration(record: RunRecord) -> float | None:
    """Длительность выполнения в секундах, если известны обе границы."""
    if record.started_at is None or record.finished_at is None:
        return None
    return max(0.0, (record.finished_at - record.started_at).total_seconds())
