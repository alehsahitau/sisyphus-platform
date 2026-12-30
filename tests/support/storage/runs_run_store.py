"""In-memory реализации durable run core (`RunRepositoryPort`, `RunEventStorePort`).

Нужны для локального режима без PostgreSQL и для детерминированных тестов политики
claim/lease/reconcile. PostgreSQL-адаптер (`app.runs` / `app.run_events`) — следующий срез S3;
контракты портов от реализации не зависят.

Время всегда приходит снаружи (`now`), поэтому тесты не зависят от системных часов.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from src.application.conversations.visibility import (
    BACKGROUND_EXECUTION_CLASSES,
    USER_RUN_LIST_EXCLUDED_CLASSES,
)
from src.application.errors import (
    AccountDeletedError,
    BusyError,
    IdempotencyConflictError,
    InvalidCommandError,
    NotFoundError,
)
from src.application.events import (
    TERMINAL_RUN_STATUSES,
    TRANSIENT_EVENT_KINDS,
    EventFactory,
    EventKind,
    RunStatus,
    is_terminal_run_status,
)
from src.application.runs.dto import QueuedRunMessage, RunEventRecord, RunMetrics, RunSnapshot
from src.application.runs.policy import (
    ACTIVE_RUN_STATUSES,
    BUSY_CONVERSATION_MESSAGE,
    CHECKPOINT_RESUME_LIMIT,
    CHECKPOINT_RESUME_MARKER,
    CLAIM_INTERACTIVE_CLASSES,
    DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
    STALE_INPUT_AFTER,
    terminal_payload,
)
from src.application.runs.ports import RunHeartbeatStatus
from src.application.runs.queue import QUEUEABLE_RUN_STATUSES, queued_message_fingerprint
from src.infrastructure.logging import get_logger
from tests.support.storage._locks import ReentrantLock

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence

    from src.application.identity.ports import DeletionTombstonePort
    from src.application.runs.dto import RunLease, RunRecord
    from src.application.secrets.dto import RunSecretRef
    from tests.support.storage.conversations_history_store import InMemoryConversationRepository

_log = get_logger(__name__)


class ConversationTombstoneReader(Protocol):
    """Минимум истории, который нужен приёму запуска.

    Узкий протокол вместо импорта тестового хранилища истории: приёму нужен
    только факт удаления разговора, а не весь `ConversationRepositoryPort`.
    """

    async def is_deleted(self, conversation_id: str) -> bool:
        """Вернуть `True`, если разговор удалён владельцем."""
        ...


#: Терминальные статусы: после них запуск не исполняется.

#: Статусы, при которых lease снимается: терминальные и пауза на подтверждение.
_TERMINAL = TERMINAL_RUN_STATUSES
_RELEASE_LEASE = _TERMINAL | {RunStatus.AWAITING_DECISION}

#: Статусы, которые занимают разговор: один активный run на conversation.
_ACTIVE = ACTIVE_RUN_STATUSES

#: Статусы, из которых отмена/TTL могут закрыть запуск без владельца lease.
_OWNERLESS_FINALIZE = {RunStatus.ACCEPTED, RunStatus.AWAITING_DECISION}

#: Запуск без `created_at` считается самым старым; `run_id` — стабильный tie-breaker.
_EPOCH = datetime.min.replace(tzinfo=UTC)


def _created_key(run: RunRecord) -> tuple[bool, datetime, str]:
    """Ключ «свежий сверху», повторяющий `ORDER BY created_at DESC, run_id DESC`."""
    return (run.created_at is not None, run.created_at or _EPOCH, run.run_id)


def _claim_priority_key(
    run: RunRecord,
    *,
    now: datetime,
    background_age_boost_after_sec: float,
) -> tuple[int, datetime, str]:
    """Ключ приоритета claim-очереди: HITL → aged фон → интерактив → прочие → фон."""
    is_background = run.execution_class in BACKGROUND_EXECUTION_CLASSES
    created_at = run.created_at or _EPOCH
    if run.resume_payload is not None:
        priority = 0
    elif is_background and created_at < now - timedelta(seconds=max(float(background_age_boost_after_sec), 0.0)):
        priority = 1
    elif run.execution_class in CLAIM_INTERACTIVE_CLASSES:
        priority = 2
    elif is_background:
        priority = 4
    else:
        priority = 3
    return (priority, created_at, run.run_id)


class InMemoryRunRepository:
    """Хранилище запусков в памяти процесса с политикой lease."""

    def __init__(
        self,
        *,
        tombstones: DeletionTombstonePort | None = None,
        conversations: ConversationTombstoneReader | None = None,
        goal_conflict: Callable[[str, str], Awaitable[bool]] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Инициализировать пустое хранилище.

        Args:
            tombstones: Источник durable-признака удалённого аккаунта; при `None`
                приём не fencing-уётся (тесты без deletion-контура).
            conversations: Источник признака удалённого разговора; при `None`
                проверка не выполняется (тесты без контура удаления чата).
            goal_conflict: Проверка «разговор занят чужой целью»; при `None` не выполняется.
            id_factory: Генератор `event_id` для терминальных событий reconcile.
        """
        self._runs: dict[str, RunRecord] = {}
        self._inputs: dict[str, str] = {}
        self._input_times: dict[str, datetime] = {}
        self._secret_refs: dict[str, tuple[RunSecretRef, ...]] = {}
        self._fingerprints: dict[str, str] = {}
        self._tombstones = tombstones
        self._conversations = conversations
        self._goal_conflict = goal_conflict
        self._events: InMemoryRunEventStore | None = None
        self._id_factory = id_factory or (lambda: uuid4().hex)
        #: Метрики статусных переходов reconcile (аналог `app.run_metrics`).
        self.metrics: dict[str, RunMetrics] = {}
        self._lock = ReentrantLock()

    def attach_events(self, events: InMemoryRunEventStore) -> None:
        """Подключить журнал, чтобы reconcile писал `run.terminal` и метрику."""
        self._events = events

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[None]:
        """Откатить изменения при исключении, сохранив их при успешном выходе.

        Снимок берётся целиком: приём пишет запуск, вход и секреты, и частичное
        восстановление оставило бы несогласованные строки. Lock удерживается на
        всё тело, поэтому параллельный приём другой беседы не попадёт в окно.
        """
        async with self._lock:
            runs_snapshot = dict(self._runs)
            inputs_snapshot = dict(self._inputs)
            input_times_snapshot = dict(self._input_times)
            refs_snapshot = dict(self._secret_refs)
            fingerprints_snapshot = dict(self._fingerprints)
            metrics_snapshot = dict(self.metrics)
            succeeded = False
            try:
                yield
                succeeded = True
            finally:
                if not succeeded:
                    self._runs.clear()
                    self._runs.update(runs_snapshot)
                    self._inputs.clear()
                    self._inputs.update(inputs_snapshot)
                    self._input_times.clear()
                    self._input_times.update(input_times_snapshot)
                    self._secret_refs.clear()
                    self._secret_refs.update(refs_snapshot)
                    self._fingerprints.clear()
                    self._fingerprints.update(fingerprints_snapshot)
                    self.metrics.clear()
                    self.metrics.update(metrics_snapshot)

    async def create(self, run: RunRecord) -> RunRecord:
        """Сохранить запуск; повтор с тем же `idempotency_key` возвращает существующий."""
        async with self._lock:
            if run.idempotency_key is not None:
                for existing in self._runs.values():
                    if (
                        existing.conversation_id == run.conversation_id
                        and existing.idempotency_key == run.idempotency_key
                    ):
                        return existing
            if any(
                existing.conversation_id == run.conversation_id and existing.status in _ACTIVE
                for existing in self._runs.values()
            ):
                raise BusyError(
                    BUSY_CONVERSATION_MESSAGE,
                    details={'conversation_id': run.conversation_id},
                )
            if run.run_id in self._runs:
                raise InvalidCommandError('Запуск с таким идентификатором уже существует.')
            self._runs[run.run_id] = run
            return run

    async def accept_with_input(  # noqa: C901, PLR0912 - линейная ветка «создан/повтор/конфликт»
        self,
        *,
        run: RunRecord,
        prompt: str | None,
        secret_refs: Sequence[RunSecretRef] | None = None,
        fingerprint: str | None = None,
    ) -> tuple[RunRecord, bool]:
        """Атомарно сохранить запуск и вход (in-memory паритет PostgreSQL).

        Повтор с тем же ключом возвращает существующую запись и не перезаписывает
        prompt. Ссылки Secret Vault дозаполняются, пока запуск ещё `accepted` и их нет.
        Расхождение fingerprint — типизированный конфликт. Пустой prompt — та же
        терминальная валидация, что и CHECK `length(prompt) > 0` в PostgreSQL.
        После tombstone удалённого аккаунта приём запрещён.
        """
        async with self._lock:
            if await self._is_user_deleted(run.user_id):
                raise AccountDeletedError('Аккаунт удалён: новый запуск недоступен.')
            if await self._is_conversation_deleted(run.conversation_id):
                raise NotFoundError('Разговор удалён: новый ход не принимается.')
            if self._goal_conflict is not None and await self._goal_conflict(run.conversation_id, run.goal_id):
                raise BusyError(
                    'Разговор занят целью: дождитесь результата или отмените цель.',
                    details={'conversation_id': run.conversation_id},
                )
            if run.idempotency_key is not None:
                for existing in self._runs.values():
                    if (
                        existing.conversation_id == run.conversation_id
                        and existing.idempotency_key == run.idempotency_key
                    ):
                        stored = self._fingerprints.get(existing.run_id)
                        if fingerprint is not None and stored is not None and fingerprint != stored:
                            raise IdempotencyConflictError(
                                'Ключ идемпотентности уже связан с другой командой.',
                                details={
                                    'conversation_id': run.conversation_id,
                                    'idempotency_key': run.idempotency_key,
                                },
                            )
                        if (
                            secret_refs
                            and existing.status is RunStatus.ACCEPTED
                            and existing.run_id not in self._secret_refs
                        ):
                            self._secret_refs[existing.run_id] = tuple(secret_refs)
                        return existing, False
            if any(
                existing.conversation_id == run.conversation_id and existing.status in _ACTIVE
                for existing in self._runs.values()
            ):
                raise BusyError(
                    BUSY_CONVERSATION_MESSAGE,
                    details={'conversation_id': run.conversation_id},
                )
            if run.run_id in self._runs:
                raise InvalidCommandError('Запуск с таким идентификатором уже существует.')
            if prompt == '':
                # Терминальная валидация порта, паритет с CHECK в PostgreSQL.
                raise InvalidCommandError(
                    'Входной ход не может быть пустым.',
                    details={'run_id': run.run_id},
                )
            self._runs[run.run_id] = run
            if fingerprint is not None:
                self._fingerprints[run.run_id] = fingerprint
            if prompt is not None:
                self._inputs[run.run_id] = prompt
                self._input_times[run.run_id] = run.created_at or datetime.now(tz=UTC)
                if secret_refs:
                    self._secret_refs[run.run_id] = tuple(secret_refs)
            return run, True

    async def lock_conversation_for_accept(self, *, user_id: str, conversation_id: str) -> None:
        """Сериализацию обеспечивает транзакция `InMemoryTurnAcceptUnitOfWork`."""
        del user_id, conversation_id

    async def get_run(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск в рамках транзакции приёма (in-memory не делит соединения)."""
        return await self.get(run_id)

    async def get(self, run_id: str) -> RunRecord | None:
        """Вернуть запуск по идентификатору."""
        return self._runs.get(run_id)

    async def get_many(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        """Вернуть запуски по набору id; отсутствующие пропускаются."""
        return {run_id: self._runs[run_id] for run_id in dict.fromkeys(run_ids) if run_id in self._runs}

    async def get_run_snapshot(
        self,
        *,
        run_id: str,
        after_seq: int = -1,
        limit: int = 500,
    ) -> RunSnapshot | None:
        """Собрать запуск и страницу журнала из памяти.

        Журнал подключается через `attach_events`: без него снимок содержит
        только состояние запуска, как и адаптер без хранилища событий.
        """
        run = self._runs.get(run_id)
        if run is None:
            return None
        events = (
            []
            if self._events is None
            else await self._events.list_after(run_id=run_id, after_seq=after_seq, limit=max(0, limit))
        )
        next_seq = events[-1].seq if events else after_seq
        return RunSnapshot(run=run, events=tuple(events), next_seq=next_seq)

    async def _is_user_deleted(self, user_id: str) -> bool:
        """Проверить tombstone удаления аккаунта перед приёмом запуска."""
        if self._tombstones is None:
            return False
        return await self._tombstones.is_user_deleted(user_id=user_id)

    async def _is_conversation_deleted(self, conversation_id: str) -> bool:
        """Проверить tombstone удаления разговора перед приёмом запуска."""
        if self._conversations is None:
            return False
        return await self._conversations.is_deleted(conversation_id)

    async def delete_for_conversation(self, conversation_id: str) -> int:
        """Удалить запуски разговора вместе с журналом и входами; вернуть число.

        Паритет с `DELETE app.runs`: каскад в PostgreSQL снимает события,
        входы, метрики и предложения, поэтому здесь те же строки исчезают из
        памяти.
        """
        async with self._lock:
            doomed = [run_id for run_id, run in self._runs.items() if run.conversation_id == conversation_id]
            for run_id in doomed:
                self._runs.pop(run_id, None)
                self._inputs.pop(run_id, None)
                self._input_times.pop(run_id, None)
                self._secret_refs.pop(run_id, None)
                self._fingerprints.pop(run_id, None)
                self.metrics.pop(run_id, None)
        if self._events is not None:
            self._events.drop_runs(doomed)
        return len(doomed)

    async def find_active_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть активный запуск разговора (самый новый по `created_at`)."""
        async with self._lock:
            candidates = [
                run for run in self._runs.values() if run.conversation_id == conversation_id and run.status in _ACTIVE
            ]
        return max(candidates, key=_created_key) if candidates else None

    async def find_latest_by_conversation(self, conversation_id: str) -> RunRecord | None:
        """Вернуть последний запуск разговора в любом статусе."""
        async with self._lock:
            candidates = [run for run in self._runs.values() if run.conversation_id == conversation_id]
        return max(candidates, key=_created_key) if candidates else None

    async def find_by_idempotency_key(self, *, conversation_id: str, idempotency_key: str) -> RunRecord | None:
        """Найти запуск по ключу идемпотентности в рамках разговора."""
        for existing in self._runs.values():
            if existing.conversation_id == conversation_id and existing.idempotency_key == idempotency_key:
                return existing
        return None

    async def list_for_user(self, *, user_id: str, limit: int = 50) -> tuple[RunRecord, ...]:
        """Вернуть последние обычные запуски пользователя от новых к старым."""
        runs = [
            run
            for run in self._runs.values()
            if run.user_id == user_id and run.execution_class not in USER_RUN_LIST_EXCLUDED_CLASSES
        ]
        runs.sort(key=_created_key, reverse=True)
        return tuple(runs[: max(0, limit)])

    async def save_input(
        self,
        *,
        run_id: str,
        prompt: str,
        now: datetime,
        secret_refs: Sequence[RunSecretRef] | None = None,
    ) -> bool:
        """Сохранить входной ход запуска и ссылки Secret Vault (prompt неизменяем).

        Ссылки дозаполняются, только пока запуск не захвачен и в строке их нет.

        Returns:
            `True`, если вход вставлен; `False`, если он уже существует.
        """
        async with self._lock:
            if run_id not in self._runs:
                return False
            if run_id in self._inputs:
                run = self._runs[run_id]
                if secret_refs and run.status is RunStatus.ACCEPTED and run_id not in self._secret_refs:
                    self._secret_refs[run_id] = tuple(secret_refs)
                return False
            if prompt == '':
                # Терминальная валидация порта, паритет с CHECK в PostgreSQL.
                raise InvalidCommandError(
                    'Входной ход не может быть пустым.',
                    details={'run_id': run_id},
                )
            self._inputs[run_id] = prompt
            self._input_times[run_id] = now
            if secret_refs:
                self._secret_refs[run_id] = tuple(secret_refs)
            return True

    async def get_input(self, run_id: str) -> str | None:
        """Вернуть входной ход запуска."""
        return self._inputs.get(run_id)

    async def get_input_secret_refs(self, run_id: str) -> tuple[RunSecretRef, ...]:
        """Вернуть непрозрачные ссылки Secret Vault запуска."""
        return tuple(self._secret_refs.get(run_id, ()))

    async def delete_input(self, run_id: str) -> None:
        """Удалить входной ход запуска и его непрозрачные ссылки."""
        async with self._lock:
            self._inputs.pop(run_id, None)
            self._input_times.pop(run_id, None)
            self._secret_refs.pop(run_id, None)

    async def list_awaiting_before(self, *, cutoff: datetime, limit: int) -> tuple[RunRecord, ...]:
        """Вернуть ожидающие решения запуски, не обновлявшиеся после `cutoff`."""
        rows: list[tuple[datetime, RunRecord]] = []
        async with self._lock:
            for run in self._runs.values():
                if run.status is not RunStatus.AWAITING_DECISION or run.updated_at is None:
                    continue
                if run.updated_at <= cutoff:
                    rows.append((run.updated_at, run))
        rows.sort(key=lambda item: item[0])
        return tuple(run for _, run in rows[: max(0, limit)])

    async def delete_stale_inputs(self, *, cutoff: datetime, limit: int) -> int:
        """Удалить входы терминальных запусков старше `cutoff`."""
        async with self._lock:
            stale = [
                run_id
                for run_id, created_at in sorted(self._input_times.items(), key=lambda item: item[1])
                if created_at <= cutoff and run_id in self._runs and self._runs[run_id].is_terminal
            ][: max(0, limit)]
            for run_id in stale:
                self._inputs.pop(run_id, None)
                self._input_times.pop(run_id, None)
                self._secret_refs.pop(run_id, None)
        return len(stale)

    async def list_claimable(
        self,
        *,
        now: datetime,
        limit: int,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
        background_age_boost_after_sec: float = DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC,
        max_background_candidates: int | None = None,
        prefer_foreground: bool = False,
    ) -> list[str]:
        """Вернуть `accepted` с входом/resume-payload по приоритету claim-очереди.

        `running` с истёкшим lease намеренно не отдаётся: повторный `astream(prompt)`
        добавил бы второй user-turn в тот же thread. Такие запуски переводит в
        `interrupted` периодический `reconcile_stale`.
        """
        per_user_limit = max_active_per_user if max_active_per_user and max_active_per_user > 0 else None
        background_limit = max_running_subagent if max_running_subagent and max_running_subagent > 0 else None
        bg_cap = None if max_background_candidates is None else max(0, int(max_background_candidates))
        async with self._lock:
            foreground_active = self._foreground_active_by_user()
            background_running = self._background_running_count()
            candidates = [
                run
                for run in self._runs.values()
                # `accepted` без входа ещё не готов: UI мог не успеть сохранить `app.run_inputs` между accept и claim.
                if run.status is RunStatus.ACCEPTED
                and (run.resume_payload is not None or run.run_id in self._inputs)
                and (
                    run.execution_class in BACKGROUND_EXECUTION_CLASSES
                    or per_user_limit is None
                    or foreground_active.get(run.user_id, 0) < per_user_limit
                )
            ]
        if prefer_foreground and any(run.execution_class not in BACKGROUND_EXECUTION_CLASSES for run in candidates):
            candidates = [run for run in candidates if run.execution_class not in BACKGROUND_EXECUTION_CLASSES]
        candidates.sort(
            key=lambda run: _claim_priority_key(
                run,
                now=now,
                background_age_boost_after_sec=background_age_boost_after_sec,
            )
        )
        remaining = None if background_limit is None else max(0, background_limit - background_running)
        selected: list[str] = []
        background_selected = 0
        for run in candidates:
            if len(selected) >= max(0, limit):
                break
            if run.execution_class in BACKGROUND_EXECUTION_CLASSES:
                if remaining is not None and background_selected >= remaining:
                    continue
                if bg_cap is not None and background_selected >= bg_cap:
                    continue
                background_selected += 1
            selected.append(run.run_id)
        return selected

    def _foreground_active_by_user(self, *, exclude: str | None = None) -> dict[str, int]:
        """Посчитать `running` не-фоновые запуски по владельцам."""
        counts: dict[str, int] = {}
        for run in self._runs.values():
            if (
                run.status is RunStatus.RUNNING
                and run.run_id != exclude
                and run.execution_class not in BACKGROUND_EXECUTION_CLASSES
            ):
                counts[run.user_id] = counts.get(run.user_id, 0) + 1
        return counts

    def _background_running_count(self, *, exclude: str | None = None) -> int:
        """Посчитать все `running` фоновые запуски (глобальная квота)."""
        return sum(
            1
            for run in self._runs.values()
            if run.status is RunStatus.RUNNING
            and run.run_id != exclude
            and run.execution_class in BACKGROUND_EXECUTION_CLASSES
        )

    def _active_count_by_user(self, *, exclude: str | None = None) -> dict[str, int]:
        """Посчитать `running`-запуски по владельцам (для лимита параллелизма)."""
        counts: dict[str, int] = {}
        for run in self._runs.values():
            if run.status is RunStatus.RUNNING and run.run_id != exclude:
                counts[run.user_id] = counts.get(run.user_id, 0) + 1
        return counts

    async def requeue(
        self,
        *,
        run_id: str,
        decisions: Sequence[Mapping[str, str]],
        now: datetime,
        secret_refs: Sequence[RunSecretRef] | None = None,
    ) -> RunRecord | None:
        """Вернуть ожидающий решения запуск в очередь на resume.

        Секреты resume пишутся в том же критическом участке: проигранная гонка
        (статус уже не `awaiting_decision`) не оставляет ключи в памяти.
        """
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status is not RunStatus.AWAITING_DECISION:
                return None
            payload = {
                key: value for key, value in (run.resume_payload or {}).items() if key != CHECKPOINT_RESUME_MARKER
            }
            payload['decisions'] = [dict(item) for item in decisions]
            updated = _replace(
                run,
                status=RunStatus.ACCEPTED,
                resume_payload=payload,
                resume_count=0,
                error_code=None,
                error_message=None,
                updated_at=now,
            )
            self._runs[run_id] = updated
            return updated

    async def save_resume_budget(self, *, run_id: str, budget: dict[str, object], now: datetime) -> None:
        """Дописать бюджет паузы в `resume_payload`, не трогая решения."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return
            self._runs[run_id] = _replace(
                run,
                resume_payload={**(run.resume_payload or {}), 'budget': budget},
                updated_at=now,
            )

    async def claim(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        max_active_per_user: int | None = None,
        max_running_subagent: int | None = None,
    ) -> RunRecord | None:
        """Захватить запуск: `accepted` или истёкший lease → `running` + новый lease."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.is_terminal or run.status is RunStatus.AWAITING_DECISION:
                return None
            lease_alive = run.lease_expires_at is not None and run.lease_expires_at > now
            if lease_alive:
                return None
            # Повторный claim собственного запуска не должен упираться в свой же счётчик.
            if run.execution_class in BACKGROUND_EXECUTION_CLASSES:
                background_limit = max_running_subagent if max_running_subagent and max_running_subagent > 0 else None
                if background_limit is not None and self._background_running_count(exclude=run_id) >= background_limit:
                    return None
            else:
                limit = max_active_per_user if max_active_per_user and max_active_per_user > 0 else None
                active = self._foreground_active_by_user(exclude=run_id).get(run.user_id, 0)
                if limit is not None and active >= limit:
                    return None
            updated = _replace(
                run,
                status=RunStatus.RUNNING,
                attempt=run.attempt + 1,
                leased_by=worker_id,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                started_at=run.started_at or now,
                updated_at=now,
            )
            self._runs[run_id] = updated
            return updated

    async def request_cancel(self, *, run_id: str, now: datetime) -> RunRecord | None:
        """Выставить durable-флаг отмены (терминальный запуск не трогаем)."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.is_terminal:
                return None
            updated = _replace(
                run,
                cancel_requested_at=run.cancel_requested_at or now,
                updated_at=now,
            )
            self._runs[run_id] = updated
            return updated

    async def request_steer(self, *, run_id: str, now: datetime) -> RunRecord | None:
        """Выставить флаг немедленной доставки (только `running`)."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status is not RunStatus.RUNNING:
                return None
            updated = replace(run, steer_requested_at=run.steer_requested_at or now, updated_at=now)
            self._runs[run_id] = updated
            return updated

    async def is_steer_requested(self, run_id: str) -> bool:
        """Вернуть признак запрошенной немедленной доставки."""
        async with self._lock:
            run = self._runs.get(run_id)
        return run is not None and run.steer_requested_at is not None

    async def clear_steer(self, *, run_id: str, now: datetime, lease: RunLease | None = None) -> None:
        """Снять флаг после вливания очереди (с `lease` — только владельцу попытки)."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return
            if lease is not None and (run.leased_by != lease.worker_id or run.attempt != lease.attempt):
                return
            self._runs[run_id] = replace(run, steer_requested_at=None, updated_at=now)

    async def is_cancel_requested(self, run_id: str) -> bool:
        """Вернуть признак запрошенной отмены."""
        run = self._runs.get(run_id)
        return run is not None and run.cancel_requested_at is not None

    async def heartbeat(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        attempt: int | None = None,
    ) -> bool:
        """Продлить lease текущего worker'а (с `attempt` — только текущей попытки)."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.is_terminal or run.leased_by != worker_id:
                return False
            if attempt is not None and run.attempt != attempt:
                return False
            self._runs[run_id] = _replace(
                run,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                updated_at=now,
            )
            return True

    async def heartbeat_status(
        self,
        *,
        run_id: str,
        worker_id: str,
        lease_seconds: float,
        now: datetime,
        attempt: int | None = None,
    ) -> RunHeartbeatStatus:
        """Продлить lease и вернуть durable-флаги одной операцией."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.is_terminal or run.leased_by != worker_id:
                return RunHeartbeatStatus(alive=False)
            if attempt is not None and run.attempt != attempt:
                return RunHeartbeatStatus(alive=False)
            updated = _replace(
                run,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                updated_at=now,
            )
            self._runs[run_id] = updated
            user_id = updated.user_id
            cancel_requested = updated.cancel_requested_at is not None
            steer_requested = updated.steer_requested_at is not None
        user_deleted = await self._tombstones.is_user_deleted(user_id=user_id) if self._tombstones is not None else None
        return RunHeartbeatStatus(
            alive=True,
            user_deleted=user_deleted,
            cancel_requested=cancel_requested,
            steer_requested=steer_requested,
        )

    async def transition(  # noqa: PLR0913 - контракт перехода включает trace-корреляцию
        self,
        *,
        run_id: str,
        status: RunStatus,
        now: datetime,
        worker_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        attempt: int | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord | None:
        """Сменить статус запуска (идемпотентно для уже достигнутого статуса)."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            if worker_id is not None and run.leased_by != worker_id:
                return None
            if attempt is not None and run.attempt != attempt:
                return None
            if run.is_terminal:
                return run if run.status is status else None
            finished_at = now if status in _TERMINAL else run.finished_at
            release_lease = status in _RELEASE_LEASE
            updated = _replace(
                run,
                status=status,
                error_code=error_code,
                error_message=error_message,
                updated_at=now,
                finished_at=finished_at,
                leased_by=None if release_lease else run.leased_by,
                lease_expires_at=None if release_lease else run.lease_expires_at,
                steer_requested_at=None if status in _TERMINAL else run.steer_requested_at,
                resume_payload=None if status in _RELEASE_LEASE else run.resume_payload,
                trace_id=trace_id if trace_id is not None else run.trace_id,
                trace_parent=trace_parent if trace_parent is not None else run.trace_parent,
            )
            self._runs[run_id] = updated
            return updated

    async def touch_last_seq(self, *, run_id: str, seq: int, now: datetime, lease: RunLease | None = None) -> None:
        """Зафиксировать последний сохранённый `seq` (монотонно, при `lease` — только владельцу)."""
        await self.record_event_cursor(run_id=run_id, seq=seq, now=now, lease=lease)

    async def record_event_cursor(
        self,
        *,
        run_id: str,
        seq: int,
        now: datetime | None,
        lease: RunLease | None = None,
    ) -> None:
        """Обновить `last_seq` после append; `updated_at` — только при переданном `now`."""
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None or seq <= run.last_seq:
                return
            if lease is not None and (run.leased_by != lease.worker_id or run.attempt != lease.attempt):
                return
            changes: dict[str, Any] = {'last_seq': seq}
            if now is not None:
                changes['updated_at'] = now
            self._runs[run_id] = _replace(run, **changes)

    async def reconcile_stale(self, *, now: datetime) -> int:
        """Вернуть просроченный `running` в очередь или прервать после лимита."""
        async with self._lock:
            restored = await self._interrupt_expired(now) + await self._fail_stuck_accepted(now)
            self._sweep_terminal_inputs()
        if restored:
            _log.warning('восстановлены незавершённые запуски', extra={'count': restored})
        return restored

    async def _interrupt_expired(self, now: datetime) -> int:
        """Просроченный `running` вернуть в очередь или прервать после лимита.

        `resume_count` отделён от `attempt`: HITL-resume после падения тоже
        получает ровно одну checkpoint-попытку, а решения в `resume_payload`
        сохраняются.
        """
        restored = 0
        for run_id, run in tuple(self._runs.items()):
            if run.status is not RunStatus.RUNNING:
                continue
            if run.lease_expires_at is not None and run.lease_expires_at > now:
                continue
            retryable = run.resume_count < CHECKPOINT_RESUME_LIMIT and run.cancel_requested_at is None
            if retryable:
                updated = _replace(
                    run,
                    status=RunStatus.ACCEPTED,
                    resume_payload={**(run.resume_payload or {}), CHECKPOINT_RESUME_MARKER: True},
                    resume_count=run.resume_count + 1,
                    error_code=None,
                    error_message=None,
                    updated_at=now,
                    finished_at=None,
                    leased_by=None,
                    lease_expires_at=None,
                )
                self._runs[run_id] = updated
            else:
                updated = _replace(
                    run,
                    status=RunStatus.INTERRUPTED,
                    error_code='lease_expired',
                    error_message='Исполнение прервано: worker не подтвердил lease.',
                    updated_at=now,
                    finished_at=now,
                    leased_by=None,
                    lease_expires_at=None,
                    resume_payload=None,
                )
                self._runs[run_id] = updated
                await self._append_reconcile_terminal(
                    updated,
                    status=RunStatus.INTERRUPTED,
                    error_code='lease_expired',
                    error_message='Исполнение прервано: worker не подтвердил lease.',
                )
                self._inputs.pop(run_id, None)
                self._input_times.pop(run_id, None)
                self._secret_refs.pop(run_id, None)
            restored += 1
        return restored

    async def _fail_stuck_accepted(self, now: datetime) -> int:
        """`accepted` без входа старше 5 минут → `failed(input_missing)`."""
        restored = 0
        for run_id, run in tuple(self._runs.items()):
            if run.status is not RunStatus.ACCEPTED or run.resume_payload is not None:
                continue
            if run_id in self._inputs:
                continue
            if run.updated_at is not None and run.updated_at > now - STALE_INPUT_AFTER:
                continue
            updated = _replace(
                run,
                status=RunStatus.FAILED,
                error_code='input_missing',
                error_message='Входной ход запуска не сохранился: повторите запрос.',
                updated_at=now,
                finished_at=now,
                leased_by=None,
                lease_expires_at=None,
            )
            self._runs[run_id] = updated
            await self._append_reconcile_terminal(
                updated,
                status=RunStatus.FAILED,
                error_code='input_missing',
                error_message='Входной ход запуска не сохранился: повторите запрос.',
            )
            restored += 1
        return restored

    async def _append_reconcile_terminal(
        self,
        run: RunRecord,
        *,
        status: RunStatus,
        error_code: str,
        error_message: str,
    ) -> None:
        """Записать `run.terminal` и метрику статусного перехода reconcile."""
        payload = terminal_payload(status, error_code, error_message)
        if self._events is not None:
            factory = EventFactory(
                run_id=run.run_id,
                conversation_id=run.conversation_id,
                id_factory=self._id_factory,
                start_seq=run.last_seq + 1,
            )
            event = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, payload))
            last_seq = await self._events.append([event])
            if last_seq >= 0:
                current = self._runs.get(run.run_id, run)
                self._runs[run.run_id] = _replace(current, last_seq=max(current.last_seq, last_seq))
            # Терминал вытесняет транзитные дельты, как в `InMemoryRunFinalizer`
            # и PostgreSQL: финальный текст уже в `message.final`/истории.
            await self._events.delete_kinds(run_id=run.run_id, kinds=TRANSIENT_EVENT_KINDS)
        self.metrics[run.run_id] = RunMetrics(
            run_id=run.run_id,
            agent_id=run.agent_id,
            status=status,
            provider=run.provider or None,
            model=run.model or None,
        )

    def _sweep_terminal_inputs(self) -> None:
        """Удалить входы терминальных запусков (страховка от осиротевших строк)."""
        for run_id, run in tuple(self._runs.items()):
            if run.is_terminal:
                self._inputs.pop(run_id, None)
                self._input_times.pop(run_id, None)
                self._secret_refs.pop(run_id, None)


class InMemoryRunEventStore:
    """Журнал application-событий в памяти процесса."""

    def __init__(self, *, runs: InMemoryRunRepository | None = None) -> None:
        """Инициализировать пустой журнал.

        Args:
            runs: Хранилище запусков для проверки владения попыткой; без него
                запись с `lease` не проверяется (журнал используется отдельно).
        """
        self._runs = runs
        self._events: dict[tuple[str, int], RunEventRecord] = {}
        self._event_ids: set[str] = set()
        self._lock = asyncio.Lock()

    async def append(
        self,
        events: Sequence[RunEventRecord],
        *,
        lease: RunLease | None = None,
        now: datetime | None = None,
    ) -> int:
        """Добавить события, пропуская дубликаты по `event_id`; вернуть последний `seq`.

        Курсор запуска обновляется здесь же, как в PostgreSQL-адаптере: отдельный
        `touch_last_seq` после append больше не нужен. Занятый или устаревший
        `seq` сдвигается, как в PostgreSQL-адаптере. С `lease` событие
        принимается только от текущей попытки; иначе `-1`. Батч из разных
        запусков целиком отклоняется.
        """
        if not events:
            return -1
        run_id = events[0].run_id
        if any(record.run_id != run_id for record in events):
            return -1
        if lease is not None and self._runs is not None:
            run = await self._runs.get(lease.run_id)
            if run is None or run.leased_by != lease.worker_id or run.attempt != lease.attempt:
                return -1
        async with self._lock:
            stored_seq = max((seq for stored_run_id, seq in self._events if stored_run_id == run_id), default=-1)
            run_last_seq = -1
            if self._runs is not None:
                stored_run = await self._runs.get(run_id)
                if stored_run is not None:
                    run_last_seq = stored_run.last_seq
            last_seq = max(stored_seq, run_last_seq)
            for record in events:
                if record.event_id in self._event_ids:
                    continue
                # Как и Postgres-адаптер, сдвигаем seq не больше последнего записанного.
                seq = record.seq if record.seq > last_seq else last_seq + 1
                candidate = replace(record, seq=seq)
                self._events[(candidate.run_id, candidate.seq)] = candidate
                self._event_ids.add(candidate.event_id)
                last_seq = candidate.seq
        if self._runs is not None and last_seq >= 0:
            # Вне lock'а журнала: порядок блокировок журнал→запуск не должен
            # встречаться с обратным (`reconcile` держит запуск и пишет событие).
            await self._runs.record_event_cursor(run_id=run_id, seq=last_seq, now=now, lease=lease)
        return last_seq

    async def list_after(self, *, run_id: str, after_seq: int = -1, limit: int = 500) -> list[RunEventRecord]:
        """Вернуть события `seq > after_seq` по возрастанию, не больше `limit`."""
        matching = sorted(
            (record for (rid, _seq), record in self._events.items() if rid == run_id), key=lambda r: r.seq
        )
        return [record for record in matching if record.seq > after_seq][:limit]

    async def events_by_kind(
        self,
        *,
        run_id: str,
        kind: EventKind,
        after_seq: int = -1,
        limit: int = 500,
    ) -> list[RunEventRecord]:
        """Вернуть события вида с `seq > after_seq` по возрастанию, не больше `limit`."""
        matching = sorted(
            (
                record
                for (rid, _seq), record in self._events.items()
                if rid == run_id and record.kind is kind and record.seq > after_seq
            ),
            key=lambda record: record.seq,
        )
        return matching[:limit]

    async def last_seq(self, run_id: str) -> int:
        """Вернуть максимальный сохранённый `seq` запуска (`-1`, если событий нет)."""
        seqs = [seq for rid, seq in self._events if rid == run_id]
        return max(seqs) if seqs else -1

    async def find_last(self, *, run_id: str, kind: EventKind) -> RunEventRecord | None:
        """Вернуть последнее событие указанного вида (`None`, если его нет)."""
        matching = [record for (rid, _seq), record in self._events.items() if rid == run_id and record.kind is kind]
        return max(matching, key=lambda record: record.seq) if matching else None

    async def delete_kinds(self, *, run_id: str, kinds: frozenset[EventKind]) -> int:
        """Удалить события указанных типов; вернуть число удалённых."""
        async with self._lock:
            doomed = [key for key, record in self._events.items() if key[0] == run_id and record.kind in kinds]
            for key in doomed:
                record = self._events.pop(key)
                self._event_ids.discard(record.event_id)
            return len(doomed)

    def drop_runs(self, run_ids: Sequence[str]) -> int:
        """Удалить всю ленту указанных запусков; вернуть число удалённых событий.

        Синхронный метод вызывается уже после снятия lock'а run-хранилища, чтобы
        не смешивать два lock'а в одном порядке; оба хранилища обслуживает один
        event loop, поэтому промежуточное чтение не наблюдается.
        """
        doomed_ids = set(run_ids)
        if not doomed_ids:
            return 0
        doomed = [key for key in self._events if key[0] in doomed_ids]
        for key in doomed:
            record = self._events.pop(key)
            self._event_ids.discard(record.event_id)
        return len(doomed)


def _replace(run: RunRecord, **changes: Any) -> RunRecord:
    """Вернуть копию записи запуска с изменёнными полями."""
    return replace(run, **changes)


class InMemoryRunFinalizer:
    """Атомарный финал запуска поверх in-memory адаптеров.

    Настоящей транзакции в памяти нет, поэтому операции сериализуются одним lock'ом
    финализатора: статус, событие и удаление входа применяются как одна единица.
    """

    #: In-memory не пишет ответ в той же единице: worker использует отдельную историю.
    supports_atomic_final_reply = False

    #: Очередь сообщений живёт в отдельном адаптере: её закрывает worker.
    cancels_pending_messages = False

    def __init__(self, *, runs: InMemoryRunRepository, events: InMemoryRunEventStore) -> None:
        """Собрать финализатор из тех же хранилищ, что использует координатор."""
        self._runs = runs
        self._events = events
        self._lock = asyncio.Lock()
        #: Метрики завершённых запусков (аналог `app.run_metrics` для in-memory).
        self.metrics: dict[str, RunMetrics] = {}

    @staticmethod
    def _owner_allows_finalize(current: RunRecord, *, worker_id: str | None, attempt: int | None) -> bool:
        """Проверить владение попыткой и запрет NULL-owner финала поверх lease."""
        if attempt is not None and current.attempt != attempt:
            return False
        if worker_id is None:
            # Отмена/TTL не владеют lease: пока запуск захвачен worker'ом,
            # терминальный статус без владельца писать нельзя.
            return current.leased_by is None and current.status in _OWNERLESS_FINALIZE
        return True

    async def finalize(  # noqa: PLR0913 - контракт финала собран из именованных полей
        self,
        *,
        run_id: str,
        worker_id: str | None,
        status: RunStatus,
        event: RunEventRecord,
        now: datetime,
        error_code: str | None = None,
        error_message: str | None = None,
        metrics: RunMetrics | None = None,
        resume_payload: dict[str, object] | None = None,
        attempt: int | None = None,
        final_reply: object | None = None,
        trace_id: str | None = None,
        trace_parent: str | None = None,
    ) -> RunRecord | None:
        """Применить статус, событие и удаление входа под одним lock'ом."""
        del final_reply  # in-memory вызывающая сторона пишет историю отдельно
        if event.run_id != run_id:
            raise InvalidCommandError(
                'Терминальное событие относится к другому запуску.',
                details={'run_id': run_id, 'event_run_id': event.run_id},
            )
        async with self._lock:
            current = await self._runs.get(run_id)
            # Финал одноразовый: повторный вызов не должен писать второй run.terminal.
            if current is None or current.is_terminal or current.status is status:
                return None
            if not self._owner_allows_finalize(current, worker_id=worker_id, attempt=attempt):
                return None
            updated = await self._runs.transition(
                run_id=run_id,
                status=status,
                now=now,
                worker_id=worker_id,
                error_code=error_code,
                error_message=error_message,
                attempt=attempt,
                trace_id=trace_id,
                trace_parent=trace_parent,
            )
            if updated is None:
                return None
            await self._events.append([event])
            await self._runs.touch_last_seq(run_id=run_id, seq=event.seq, now=now)
            if is_terminal_run_status(status):
                # Транзитные дельты уже не нужны: финальный текст в истории/журнале.
                await self._events.delete_kinds(run_id=run_id, kinds=TRANSIENT_EVENT_KINDS)
            if resume_payload is not None and not updated.is_terminal:
                budget = resume_payload.get('budget')
                if isinstance(budget, dict):
                    await self._runs.save_resume_budget(run_id=run_id, budget=budget, now=now)
                    updated = await self._runs.get(run_id) or updated
            if metrics is not None:
                self.metrics[run_id] = metrics
            if is_terminal_run_status(status):
                # Терминальный переход снимает просьбу «сейчас»: обслуживать её
                # больше некому, а держать флаг в записи завершённого запуска нельзя.
                await self._runs.clear_steer(run_id=run_id, now=now)
                await self._runs.delete_input(run_id)
            return updated


__all__ = [
    'ConversationTombstoneReader',
    'InMemoryRunEventStore',
    'InMemoryRunFinalizer',
    'InMemoryRunRepository',
]


class InMemoryRunMessageQueue:
    """Очередь сообщений запуска в памяти для unit/UI-тестов."""

    def __init__(
        self,
        *,
        conversations: InMemoryConversationRepository | None = None,
        runs: InMemoryRunRepository | None = None,
    ) -> None:
        """Инициализировать пустую очередь.

        Args:
            conversations: Транзакционное хранилище истории для атомарной записи
                сообщения очереди вместе с ходом пользователя.
            runs: Хранилище запусков для проверки допустимого статуса; без него
                сценарий проверяет статус сам (прямые unit-тесты очереди).
        """
        self._items: dict[str, QueuedRunMessage] = {}
        self._states: dict[str, str] = {}
        self._keys: dict[tuple[str, str], str] = {}
        self._fingerprints: dict[tuple[str, str], str] = {}
        self._redacted: set[str] = set()
        self._conversations = conversations
        self._runs = runs
        self._lock = asyncio.Lock()

    async def enqueue(
        self,
        message: QueuedRunMessage,
        *,
        idempotency_key: str,
        limit: int,
        fingerprint: str | None = None,
        record_history: Callable[[Any], Awaitable[None]] | None = None,
    ) -> QueuedRunMessage:
        """Поставить сообщение; повтор ключа сильнее лимита, лимит атомарен.

        Тот же ключ с другим текстом — конфликт по fingerprint. Сценарий
        статуса проверяется здесь, если очередь связана с run-хранилищем:
        повтор ключа всё равно возвращается до проверки закрытого запуска.
        `record_history` выполняется в транзакции истории до фиксации строки
        очереди; сбой откатывает оба хранилища.
        """
        key = (message.run_id, idempotency_key)
        requested_fingerprint = fingerprint or queued_message_fingerprint(message.content)
        async with self._lock:
            existing_id = self._keys.get(key)
            if existing_id is not None:
                if existing_id in self._redacted:
                    raise InvalidCommandError(
                        'Сообщение уже обработано: после завершения запуска повтор ключа не возвращает исходный текст.',
                        details={'reason': 'message_redacted'},
                    )
                existing_item = self._items[existing_id]
                stored_fingerprint = self._fingerprints.get(key) or queued_message_fingerprint(existing_item.content)
                if stored_fingerprint != requested_fingerprint:
                    raise IdempotencyConflictError(
                        'Ключ идемпотентности уже связан с другим сообщением.',
                        details={'run_id': message.run_id, 'idempotency_key': idempotency_key},
                    )
                return existing_item
            if self._runs is not None:
                run = await self._runs.get(message.run_id)
                status = run.status.value if run is not None else ''
                if run is None or run.status not in QUEUEABLE_RUN_STATUSES:
                    raise InvalidCommandError(
                        'Запуск не принимает сообщения: он уже завершён или ещё не начат.',
                        details={'reason': 'run_closed', 'status': status},
                    )
            pending = sum(
                1
                for message_id, item in self._items.items()
                if item.run_id == message.run_id and self._states[message_id] == 'queued'
            )
            if pending >= limit:
                raise InvalidCommandError(
                    f'Очередь заполнена: не больше {limit} сообщений.',
                    details={'reason': 'queue_full', 'limit': limit},
                )
            stored = replace(message, created_at=message.created_at or datetime.now(tz=UTC))
            if record_history is not None:
                if self._conversations is None:
                    raise RuntimeError('очередь не связана с хранилищем истории')
                async with self._conversations.transaction():
                    await record_history(self._conversations)
                    self._store_locked(stored, idempotency_key=idempotency_key, fingerprint=requested_fingerprint)
            else:
                self._store_locked(stored, idempotency_key=idempotency_key, fingerprint=requested_fingerprint)
            return self._items[stored.message_id]

    def _store_locked(self, message: QueuedRunMessage, *, idempotency_key: str, fingerprint: str) -> None:
        """Записать строку очереди под уже взятым lock'ом."""
        self._items[message.message_id] = message
        self._states[message.message_id] = 'queued'
        self._keys[(message.run_id, idempotency_key)] = message.message_id
        self._fingerprints[(message.run_id, idempotency_key)] = fingerprint

    async def find_by_idempotency(self, run_id: str, idempotency_key: str) -> QueuedRunMessage | None:
        """Вернуть сообщение по ключу идемпотентности; после redaction — отказ."""
        async with self._lock:
            message_id = self._keys.get((run_id, idempotency_key))
            if message_id is None:
                return None
            if message_id in self._redacted:
                raise InvalidCommandError(
                    'Сообщение уже обработано: после завершения запуска повтор ключа не возвращает исходный текст.',
                    details={'reason': 'message_redacted'},
                )
            return self._items[message_id]

    async def count_pending(self, run_id: str) -> int:
        """Сколько сообщений ещё не доставлено."""
        async with self._lock:
            return sum(
                1
                for message_id, item in self._items.items()
                if item.run_id == run_id and self._states[message_id] == 'queued'
            )

    def state_of(self, message_id: str) -> str | None:
        """Вернуть состояние сообщения (`None` — такого сообщения нет).

        Нужен проверкам: паритет с `app.run_messages.state`, где `cancelled`
        отличим от удаления строки.
        """
        return self._states.get(message_id)

    def content_of(self, message_id: str) -> str | None:
        """Вернуть текущий текст сообщения (`None` — такого сообщения нет).

        Нужен проверкам redaction: после терминала текст заменяется на
        `[redacted]`, а строка и её состояние остаются.
        """
        item = self._items.get(message_id)
        return item.content if item is not None else None

    async def list_pending(self, run_id: str, *, limit: int = 3) -> tuple[QueuedRunMessage, ...]:
        """Вернуть очередь в порядке постановки."""
        async with self._lock:
            items = [
                item
                for message_id, item in self._items.items()
                if item.run_id == run_id and self._states[message_id] == 'queued'
            ]
        return tuple(items[:limit])

    async def mark_delivered(self, message_ids: Sequence[str], *, now: datetime) -> int:
        """Пометить доставленными."""
        del now
        changed = 0
        async with self._lock:
            for message_id in message_ids:
                if self._states.get(message_id) == 'queued':
                    self._states[message_id] = 'delivered'
                    changed += 1
        return changed

    async def cancel_pending(self, run_id: str, *, now: datetime) -> int:
        """Отменить не доставленный остаток очереди и обнулить текст сообщений.

        Паритет с `app.run_messages`: сообщение получает состояние `cancelled`,
        а не удаляется, поэтому UI видит «принято, но не доставлено». Текст
        терминального запуска заменяется на `[redacted]`, как в PostgreSQL.
        """
        del now  # время нужно порту; отдельной метки отмены нет
        changed = 0
        async with self._lock:
            for message_id, item in self._items.items():
                if item.run_id != run_id:
                    continue
                if self._states[message_id] == 'queued':
                    self._states[message_id] = 'cancelled'
                    changed += 1
                self._redacted.add(message_id)
                self._items[message_id] = replace(item, content='[redacted]')
        return changed
