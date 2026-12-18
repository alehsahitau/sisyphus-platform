"""Memory v1: use cases и политика.

Границы:
    * semantic-кандидат создаётся только из пользовательского ввода;
    * `active` semantic появляется только через `confirm`/`revise`;
    * episodic активен сразу, но не может утверждать результат действия без
      `domain_event` в `source_refs` (проверка на уровне вызывающего кода);
    * pinned — детерминированная проекция confirmed active pinnable-слотов;
    * identity/scope всегда приходят из серверного principal, не из аргументов
      инструмента.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.errors import InvalidCommandError, NotFoundError, VersionConflictError
from src.application.memory.dto import (
    MEMORY_LIST_MAX_LIMIT,
    MemoryContext,
    MemoryUserState,
    MemoryView,
)
from src.domain.memory import (
    AssertionMode,
    ConfirmationState,
    MemoryKind,
    MemoryOrigin,
    MemoryRecord,
    MemoryStatus,
    ScopeType,
    SlotRegistry,
    render_slot_content,
)

if TYPE_CHECKING:
    from src.application.memory.dto import (
        ConfirmMemoryCommand,
        DeleteMemoryCommand,
        ForgetAllMemoryCommand,
        ListMemoriesQuery,
        ProposeMemoryCommand,
        ProposeProcedureCommand,
        RejectMemoryCommand,
        ReviseMemoryCommand,
        SearchMemoryQuery,
        SetMemoryControlsCommand,
        SetPinnedCommand,
    )
    from src.application.memory.jobs_ports import MemoryJobRepositoryPort
    from src.application.memory.ports import MemoryRepositoryPort


#: Максимальная длина procedural-правила.
_MAX_PROCEDURE_CHARS = 2000

#: Ограничение выборки для pinned-проекции: кратно лимиту элементов контекста.
_CONTEXT_SCAN_LIMIT_FACTOR = 4
_MIN_CONTEXT_SCAN_LIMIT = 16

#: Верхняя граница кэша последней отмеченной ревизии проекции в процессе.
_MAX_PROJECTION_AUDIT_ENTRIES = 1024

_log = logging.getLogger(__name__)


def _require_user(user_id: str) -> None:
    """Отказать, если владелец памяти не указан."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь памяти.')


@dataclass(frozen=True, slots=True)
class MemoryPolicy:
    """Флаги и лимиты Memory v1 (все флаги по умолчанию выключены)."""

    read_enabled: bool = False
    write_enabled: bool = False
    pinned_enabled: bool = False
    episodic_enabled: bool = False
    semantic_candidates_enabled: bool = False
    procedural_enabled: bool = False
    llm_extractor_enabled: bool = False
    max_context_tokens: int = 1200
    max_context_chars: int = 4000
    max_context_items: int = 16
    candidate_ttl_days: int = 30
    episodic_ttl_days: int = 90
    policy_version: str = 'memory.v1'
    suppression_ttl_days: int = 30


class MemoryService:
    """Сценарии памяти: propose/confirm/revise/reject/pin/list/search/delete."""

    def __init__(
        self,
        *,
        repository: MemoryRepositoryPort,
        jobs: MemoryJobRepositoryPort | None = None,
        slots: SlotRegistry | None = None,
        policy: MemoryPolicy | None = None,
        clock: Any | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            repository: Хранилище памяти.
            jobs: Очередь jobs/suppression-маркеры (опционально).
            slots: Реестр слотов (по умолчанию стартовый набор).
            policy: Флаги/лимиты.
            clock: Источник времени (для детерминированных тестов).
        """
        self._repository = repository
        self._jobs = jobs
        self._slots = slots or SlotRegistry()
        self._policy = policy or MemoryPolicy()
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._projection_audit: dict[str, tuple[int, int]] = {}

    @property
    def policy(self) -> MemoryPolicy:
        """Текущая политика (только чтение)."""
        return self._policy

    async def propose(self, command: ProposeMemoryCommand) -> MemoryRecord:
        """Создать semantic-кандидата из пользовательского утверждения.

        Raises:
            InvalidCommandError: Память/кандидаты выключены, слот неизвестен,
                scope недопустим или источник не пользовательский.
        """
        self._require_write()
        _require_user(command.user_id)
        await self._require_user_write(command.user_id)
        if not self._policy.semantic_candidates_enabled:
            raise InvalidCommandError('Кандидаты памяти выключены.')
        origin_type = MemoryOrigin(str(command.origin_type))
        assertion_mode = AssertionMode(str(command.assertion_mode))
        scope_type = ScopeType(str(command.scope_type))
        if origin_type not in {MemoryOrigin.USER_MESSAGE, MemoryOrigin.USER_UI}:
            raise InvalidCommandError('Semantic-память создаётся только из пользовательского ввода.')
        spec = self._slots.require(command.slot_key)
        if scope_type not in spec.allowed_scopes:
            raise InvalidCommandError(f'Слот {spec.key!r} не поддерживает scope {scope_type.value}.')
        now = self._clock()
        state = await self._repository.state(user_id=command.user_id)
        current = await self._repository.current_for_slot(
            user_id=command.user_id,
            slot_key=spec.key,
            scope_type=scope_type,
            scope_id=command.scope_id,
            now=now,
        )
        value = self._slots.apply_update(spec, current.value if current else None, command.value)
        content = command.content or render_slot_content(spec.key, value)
        record = MemoryRecord(
            memory_id=uuid4(),
            logical_id=current.logical_id if current else uuid4(),
            revision=(current.revision + 1) if current else 1,
            user_id=command.user_id,
            kind=MemoryKind.SEMANTIC,
            slot_key=spec.key,
            value=value,
            content=content,
            scope_type=scope_type,
            scope_id=command.scope_id,
            origin_type=origin_type,
            assertion_mode=assertion_mode,
            confirmation_state=ConfirmationState.UNREVIEWED,
            status=MemoryStatus.CANDIDATE,
            source_refs=command.source_refs,
            run_id=command.run_id,
            source_segment_id=command.source_segment_id,
            extractor_version='manual.v1',
            policy_version=self._policy.policy_version,
            memory_epoch=command.expected_memory_epoch
            if command.expected_memory_epoch is not None
            else state.memory_epoch,
            observed_at=now,
            expires_at=now + timedelta(days=self._policy.candidate_ttl_days),
            created_at=now,
        )
        stored = await self._repository.propose(record, expected_epoch=command.expected_memory_epoch)
        await self._audit('memory.candidate.created', stored, actor=command.user_id, now=now)
        return stored

    async def propose_procedure(self, command: ProposeProcedureCommand) -> MemoryRecord:
        """Создать кандидата procedural-правила (активно только после confirm)."""
        self._require_write()
        _require_user(command.user_id)
        await self._require_user_write(command.user_id)
        if not self._policy.procedural_enabled:
            raise InvalidCommandError('Procedural-память выключена.')
        content = command.content.strip()
        if not content:
            raise InvalidCommandError('Правило не может быть пустым.')
        if len(content) > _MAX_PROCEDURE_CHARS:
            raise InvalidCommandError(f'Правило слишком длинное (максимум {_MAX_PROCEDURE_CHARS} символов).')
        scope_type = ScopeType(str(command.scope_type))
        origin_type = MemoryOrigin(str(command.origin_type))
        assertion_mode = AssertionMode(str(command.assertion_mode))
        now = self._clock()
        state = await self._repository.state(user_id=command.user_id)
        record = MemoryRecord(
            memory_id=uuid4(),
            logical_id=uuid4(),
            revision=1,
            user_id=command.user_id,
            kind=MemoryKind.PROCEDURAL,
            content=content,
            scope_type=scope_type,
            scope_id=command.scope_id,
            origin_type=origin_type,
            assertion_mode=assertion_mode,
            confirmation_state=ConfirmationState.UNREVIEWED,
            status=MemoryStatus.CANDIDATE,
            source_refs=command.source_refs,
            run_id=command.run_id,
            source_segment_id=command.source_segment_id,
            extractor_version='procedure.v1',
            policy_version=self._policy.policy_version,
            memory_epoch=state.memory_epoch,
            observed_at=now,
            expires_at=now + timedelta(days=self._policy.candidate_ttl_days),
            created_at=now,
        )
        stored = await self._repository.propose(record)
        await self._audit('memory.candidate.created', stored, actor=command.user_id, now=now)
        return stored

    async def confirm(self, command: ConfirmMemoryCommand) -> MemoryRecord:
        """Подтвердить кандидата и атомарно вытеснить active того же слота."""
        self._require_write()
        _require_user(command.user_id)
        await self._require_user_write(command.user_id)
        now = self._clock()
        candidate = await self._repository.get(user_id=command.user_id, memory_id=command.memory_id)
        if candidate is None:
            raise NotFoundError('Кандидат памяти не найден.')
        if candidate.status is not MemoryStatus.CANDIDATE:
            raise InvalidCommandError('Подтвердить можно только кандидата.')
        if candidate.expires_at is not None and candidate.expires_at <= now:
            raise InvalidCommandError('Срок кандидата истёк.')
        if command.expected_revision is not None and command.expected_revision != candidate.revision:
            raise VersionConflictError(
                'Кандидат изменён другим действием.',
                details={'expected_revision': command.expected_revision, 'revision': candidate.revision},
            )
        previous = None
        if candidate.slot_key:
            previous = await self._repository.current_for_slot(
                user_id=command.user_id,
                slot_key=candidate.slot_key,
                scope_type=candidate.scope_type,
                scope_id=candidate.scope_id,
                now=now,
            )
        active = await self._repository.activate(
            user_id=command.user_id,
            memory_id=command.memory_id,
            expected_revision=command.expected_revision,
            now=now,
        )
        _log.info(
            'кандидат памяти подтверждён',
            extra={
                'user_id': command.user_id,
                'memory_id': str(active.memory_id),
                'slot_key': active.slot_key,
                'revision': active.revision,
            },
        )
        await self._audit('memory.confirmed', active, actor=command.user_id, now=now)
        if previous is not None and previous.memory_id != active.memory_id:
            await self._audit('memory.superseded', previous, actor=command.user_id, now=now)
        return active

    async def revise(self, command: ReviseMemoryCommand) -> MemoryRecord:
        """Создать новую подтверждённую ревизию (исправление из UI)."""
        self._require_write()
        _require_user(command.user_id)
        await self._require_user_write(command.user_id)
        existing = await self._repository.get(user_id=command.user_id, memory_id=command.memory_id)
        if existing is None:
            raise NotFoundError('Запись памяти не найдена.')
        if existing.kind in {MemoryKind.PROCEDURAL, MemoryKind.EPISODIC}:
            content = (command.content or command.raw_value or str(command.value or '')).strip()
            if not content:
                raise InvalidCommandError('Содержимое записи не может быть пустым.')
            value = None
        else:
            spec = self._slots.require(existing.slot_key or '')
            incoming = (
                self._slots.parse_input(spec, command.raw_value) if command.raw_value is not None else command.value
            )
            value = self._slots.apply_update(spec, None, incoming)
            content = command.content or render_slot_content(spec.key, value)
        now = self._clock()
        updated = await self._repository.revise(
            user_id=command.user_id,
            memory_id=command.memory_id,
            expected_revision=command.expected_revision,
            value=value,
            content=content,
            now=now,
        )
        await self._audit('memory.confirmed', updated, actor=command.user_id, now=now)
        if existing.status is MemoryStatus.ACTIVE and existing.memory_id != updated.memory_id:
            await self._audit('memory.superseded', existing, actor=command.user_id, now=now)
        return updated

    async def reject(self, command: RejectMemoryCommand) -> MemoryRecord:
        """Отклонить кандидата; active-значение не меняется.

        Raises:
            NotFoundError: Запись не найдена у пользователя.
            VersionConflictError: Запись не является кандидатом.
        """
        self._require_write()
        _require_user(command.user_id)
        now = self._clock()
        record = await self._repository.get(user_id=command.user_id, memory_id=command.memory_id)
        if record is None:
            raise NotFoundError('Кандидат памяти не найден.')
        rejected = await self._repository.reject(
            user_id=command.user_id,
            memory_id=command.memory_id,
            now=now,
        )
        await self._audit('memory.rejected', rejected, actor=command.user_id, now=now)
        return rejected

    async def set_pinned(self, command: SetPinnedCommand) -> MemoryRecord:
        """Закрепить/открепить подтверждённую semantic-запись."""
        self._require_write()
        _require_user(command.user_id)
        record = await self._repository.get(user_id=command.user_id, memory_id=command.memory_id)
        if record is None:
            raise NotFoundError('Запись памяти не найдена.')
        if record.kind is not MemoryKind.SEMANTIC:
            raise InvalidCommandError('Закреплять можно только semantic-записи.')
        spec = self._slots.require(record.slot_key or '')
        if not spec.pinnable:
            raise InvalidCommandError(f'Слот {spec.key!r} нельзя закреплять.')
        now = self._clock()
        return await self._repository.set_pinned(
            user_id=command.user_id,
            memory_id=command.memory_id,
            pinned=command.pinned,
            now=now,
        )

    async def delete(self, command: DeleteMemoryCommand) -> None:
        """Мягко удалить запись и затереть содержимое."""
        self._require_write()
        _require_user(command.user_id)
        now = self._clock()
        record = await self._repository.get(user_id=command.user_id, memory_id=command.memory_id)
        if record is None:
            raise NotFoundError('Запись памяти не найдена.')
        await self._suppress_record(record, now)
        await self._repository.delete(user_id=command.user_id, memory_id=command.memory_id, now=now)
        _log.info(
            'запись памяти удалена',
            extra={'user_id': command.user_id, 'memory_id': str(command.memory_id)},
        )
        await self._repository.record_event(
            user_id=command.user_id,
            memory_id=command.memory_id,
            event_type='memory.deleted',
            revision=None,
            memory_epoch=(await self._repository.state(user_id=command.user_id)).memory_epoch,
            actor=command.user_id,
            now=now,
        )

    async def forget_all(self, command: ForgetAllMemoryCommand) -> None:
        """Удалить всю память и увеличить эпоху."""
        self._require_write()
        _require_user(command.user_id)
        now = self._clock()
        state = await self._repository.state(user_id=command.user_id)
        records = await self._repository.list_records(user_id=command.user_id, include_history=True)
        markers = list(
            dict.fromkeys(
                (record.source_segment_id, _suppression_slot(record)) for record in records if record.source_segment_id
            )
        )
        if self._jobs is not None and markers:
            await self._jobs.suppress_many(
                user_id=command.user_id,
                markers=markers,
                now=now,
                expires_at=now + timedelta(days=self._policy.suppression_ttl_days),
            )
        await self._repository.forget_all(user_id=command.user_id, now=now)
        _log.info(
            'память пользователя очищена',
            extra={'user_id': command.user_id, 'memory_epoch': state.memory_epoch + 1},
        )
        await self._repository.record_event(
            user_id=command.user_id,
            memory_id=None,
            event_type='memory.forget.completed',
            revision=None,
            memory_epoch=state.memory_epoch + 1,
            actor=command.user_id,
            now=now,
        )

    async def list_memories(self, query: ListMemoriesQuery) -> list[MemoryView]:
        """Список записей для UI (не больше 500, по умолчанию 200)."""
        _require_user(query.user_id)
        records = await self._repository.list_records(
            user_id=query.user_id,
            include_history=query.include_history,
            scope_type=query.scope_type,
            scope_id=query.scope_id,
            limit=max(1, min(query.limit, MEMORY_LIST_MAX_LIMIT)),
        )
        return [_view(record) for record in records]

    async def search(self, query: SearchMemoryQuery) -> tuple[list[MemoryView], MemoryUserState, str]:
        """Поиск current/historical с явным статусом деградации.

        Returns:
            `(items, state, degradation_status)`; при выключенном read —
            пустой список и `degradation_status='read_disabled'`, а не «ничего
            не найдено».
        """
        _require_user(query.user_id)
        if not self._policy.read_enabled:
            _log.warning('память не использована: чтение выключено конфигурацией', extra={'user_id': query.user_id})
            return [], MemoryUserState(), 'read_disabled'
        now = self._clock()
        state = await self._repository.state(user_id=query.user_id)
        if state.read_paused:
            _log.warning(
                'память не использована: чтение приостановлено пользователем', extra={'user_id': query.user_id}
            )
            return [], state, 'read_paused'
        records = await self._repository.search(
            user_id=query.user_id,
            query=query.query,
            time_intent=query.time_intent,
            limit=max(1, min(query.limit, 50)),
            now=now,
        )
        items = [_view(record) for record in records]
        await self.record_system_event(
            query.user_id,
            'memory.search.completed',
            {'results': len(items), 'time_intent': query.time_intent},
        )
        return items, state, 'ok'

    async def build_context(  # noqa: C901, PLR0912, PLR0915 - линейная сборка с явными лимитами
        self,
        *,
        user_id: str,
        scope_type: ScopeType | None = None,
        scope_id: str | None = None,
    ) -> MemoryContext:
        """Собрать pinned-проекцию (детерминированно, с лимитами)."""
        _require_user(user_id)
        if not self._policy.read_enabled or not self._policy.pinned_enabled:
            return MemoryContext()
        now = self._clock()
        state = await self._repository.state(user_id=user_id)
        if state.read_paused:
            return MemoryContext(
                memory_revision=state.memory_revision,
                degradation_status='read_paused',
                manifest={'memory_revision': state.memory_revision, 'degradation_status': 'read_paused'},
            )
        scan_limit = max(_MIN_CONTEXT_SCAN_LIMIT, self._policy.max_context_items * _CONTEXT_SCAN_LIMIT_FACTOR)
        records = await self._repository.list_context_records(
            user_id=user_id,
            scope_type=scope_type,
            scope_id=scope_id,
            now=now,
            limit=scan_limit,
        )
        candidates: list[MemoryRecord] = []
        for record in records:
            if record.kind is not MemoryKind.SEMANTIC:
                continue
            if record.status is not MemoryStatus.ACTIVE:
                continue
            if record.confirmation_state is not ConfirmationState.CONFIRMED:
                continue
            spec = self._slots.get(record.slot_key or '')
            if spec is None or not spec.pinnable:
                continue
            if not _scope_applies(record.scope_type, record.scope_id, scope_type, scope_id):
                continue
            if record.valid_to is not None and record.valid_to <= now:
                continue
            if record.valid_from is not None and record.valid_from > now:
                continue
            if not record.is_pinned:
                continue
            if record.deleted_at is not None:
                continue
            candidates.append(record)

        candidates.sort(key=lambda item: (_priority(item.slot_key or '', item.scope_type), item.slot_key or ''))
        confirmed: dict[str, Any] = {}
        confirmed_scope: dict[str, ScopeType] = {}
        excluded: dict[str, str] = {}
        used_chars = 0
        used_tokens = 0
        record_refs: list[dict[str, Any]] = []
        review_due: list[dict[str, Any]] = []
        for record in candidates:
            slot = record.slot_key or ''
            if confirmed_scope.get(slot) is ScopeType.TASK and record.scope_type is not ScopeType.TASK:
                continue
            if len(confirmed) >= self._policy.max_context_items and slot not in confirmed:
                excluded[slot] = 'max_items'
                continue
            rendered = len(record.content)
            rendered_tokens = max(1, len(record.content.split()))
            if used_chars + rendered > self._policy.max_context_chars and slot not in confirmed:
                excluded[slot] = 'max_chars'
                continue
            if used_tokens + rendered_tokens > self._policy.max_context_tokens and slot not in confirmed:
                excluded[slot] = 'max_tokens'
                continue
            confirmed[slot] = record.value
            confirmed_scope[slot] = record.scope_type
            record_refs.append({'id': str(record.memory_id), 'revision': record.revision, 'slot_key': record.slot_key})
            if record.review_after is not None and record.review_after <= now:
                review_due.append({'id': str(record.memory_id), 'slot_key': record.slot_key})
            used_chars += rendered
            used_tokens += rendered_tokens
        procedures: list[dict[str, Any]] = []
        for record in records:
            if record.kind is not MemoryKind.PROCEDURAL or record.status is not MemoryStatus.ACTIVE:
                continue
            if record.confirmation_state is not ConfirmationState.CONFIRMED or record.deleted_at is not None:
                continue
            if not _scope_applies(record.scope_type, record.scope_id, scope_type, scope_id):
                continue
            if record.valid_to is not None and record.valid_to <= now:
                continue
            procedures.append(
                {
                    'id': str(record.memory_id),
                    'revision': record.revision,
                    'content': record.content,
                    'scope': {'type': record.scope_type.value, 'id': record.scope_id},
                    'run_id': record.run_id,
                }
            )
        context = MemoryContext(
            memory_revision=state.memory_revision,
            procedures=tuple(procedures),
            confirmed=confirmed,
            excluded=excluded,
            degradation_status='ok',
            manifest={
                'memory_revision': state.memory_revision,
                'records': record_refs,
                'procedures': procedures,
                'review_due': review_due,
                'excluded': excluded,
                'policy_version': self._policy.policy_version,
                'degradation_status': 'ok',
            },
        )
        await self._record_projection_audit(
            user_id=user_id,
            memory_epoch=state.memory_epoch,
            memory_revision=state.memory_revision,
            metadata={
                'items': len(confirmed),
                'procedures': len(procedures),
                'excluded': sorted(excluded),
            },
            now=now,
        )
        return context

    async def user_state(self, user_id: str) -> MemoryUserState:
        """Вернуть ревизию/эпоху пользователя (для jobs и manifest)."""
        _require_user(user_id)
        return await self._repository.state(user_id=user_id)

    async def expire_stale(self) -> int:
        """Выполнить retention cleanup (candidate/episodic по expires_at)."""
        return await self._repository.expire(now=self._clock())

    async def record_episodic(
        self,
        *,
        user_id: str,
        content: str,
        source_refs: tuple[dict[str, Any], ...],
        run_id: str | None = None,
        source_segment_id: str | None = None,
        expected_memory_epoch: int | None = None,
    ) -> MemoryRecord | None:
        """Записать эпизод после терминального run (active сразу).

        Эпизод не является пользовательским предпочтением и не попадает в pinned.
        Если write/episodic выключены — no-op.
        """
        _require_user(user_id)
        if not self._policy.write_enabled or not self._policy.episodic_enabled:
            return None
        state = await self._repository.state(user_id=user_id)
        if state.write_paused:
            _log.warning('эпизод памяти не записан: запись приостановлена пользователем', extra={'user_id': user_id})
            return None
        summary = content.strip()
        if not summary:
            _log.debug('эпизод памяти не записан: пустая сводка', extra={'user_id': user_id})
            return None
        now = self._clock()
        record = MemoryRecord(
            memory_id=uuid4(),
            logical_id=uuid4(),
            revision=1,
            user_id=user_id,
            kind=MemoryKind.EPISODIC,
            content=summary[:2000],
            scope_type=ScopeType.GLOBAL,
            origin_type=MemoryOrigin.USER_MESSAGE,
            assertion_mode=AssertionMode.DERIVED,
            confirmation_state=ConfirmationState.CONFIRMED,
            status=MemoryStatus.ACTIVE,
            source_refs=source_refs,
            run_id=run_id,
            source_segment_id=source_segment_id,
            extractor_version='episodic.v1',
            policy_version=self._policy.policy_version,
            memory_epoch=expected_memory_epoch if expected_memory_epoch is not None else state.memory_epoch,
            observed_at=now,
            expires_at=now + timedelta(days=self._policy.episodic_ttl_days),
            created_at=now,
        )
        return await self._repository.propose(record, expected_epoch=expected_memory_epoch)

    async def _suppress_record(self, record: MemoryRecord, now: datetime) -> None:
        """Запретить старому сегменту восстанавливать удалённый слот."""
        if self._jobs is None or not record.source_segment_id:
            return
        await self._jobs.suppress(
            user_id=record.user_id,
            source_segment_id=record.source_segment_id,
            slot_key=_suppression_slot(record),
            now=now,
            expires_at=now + timedelta(days=self._policy.suppression_ttl_days),
        )

    async def _record_projection_audit(
        self,
        *,
        user_id: str,
        memory_epoch: int,
        memory_revision: int,
        metadata: dict[str, Any],
        now: datetime,
    ) -> None:
        """Отметить сборку проекции один раз на ревизию (best-effort)."""
        marker = (memory_epoch, memory_revision)
        if self._projection_audit.get(user_id) == marker:
            return
        try:
            await self._repository.record_projection_event(
                user_id=user_id,
                revision=memory_revision,
                memory_epoch=memory_epoch,
                metadata=metadata,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - аудит не должен ломать чтение контекста
            _log.warning(
                'memory: событие проекции не записано',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return
        if len(self._projection_audit) >= _MAX_PROJECTION_AUDIT_ENTRIES:
            self._projection_audit.clear()
        self._projection_audit[user_id] = marker

    async def set_controls(self, command: SetMemoryControlsCommand) -> MemoryUserState:
        """Сохранить переключатели «не использовать» и «не записывать».

        Не зависит от глобального `write_enabled`: это управление памятью, а не
        запись новых знаний.
        """
        _require_user(command.user_id)
        updated = await self._repository.set_controls(
            user_id=command.user_id,
            read_paused=command.read_paused,
            write_paused=command.write_paused,
            now=self._clock(),
        )
        _log.info(
            'настройки памяти изменены',
            extra={
                'user_id': command.user_id,
                'read_paused': updated.read_paused,
                'write_paused': updated.write_paused,
            },
        )
        return updated

    async def record_system_event(
        self,
        user_id: str,
        event_type: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Записать системное событие памяти (best-effort, без content)."""
        try:
            state = await self._repository.state(user_id=user_id)
            await self._repository.record_event(
                user_id=user_id,
                memory_id=None,
                event_type=event_type,
                revision=state.memory_revision,
                memory_epoch=state.memory_epoch,
                actor='system',
                metadata=metadata or {},
                now=self._clock(),
            )
        except Exception as exc:  # noqa: BLE001 - аудит не должен ломать чтение/запись
            _log.warning(
                'memory: системное событие не записано',
                extra={'user_id': user_id, 'event_type': event_type, 'error_type': type(exc).__name__},
                exc_info=True,
            )

    async def _require_user_write(self, user_id: str) -> None:
        """Отказать, если пользователь приостановил запись памяти."""
        state = await self._repository.state(user_id=user_id)
        if state.write_paused:
            _log.warning('запись памяти отклонена: приостановлена пользователем', extra={'user_id': user_id})
            raise InvalidCommandError('Запись памяти приостановлена пользователем.')

    def _require_write(self) -> None:
        """Отказать, если запись памяти выключена."""
        if not self._policy.write_enabled:
            _log.warning('запись памяти отклонена: выключена конфигурацией')
            raise InvalidCommandError('Запись памяти выключена.')

    async def _audit(self, event: str, record: MemoryRecord, *, actor: str, now: datetime) -> None:
        """Записать аудит без содержимого."""
        await self._repository.record_event(
            user_id=record.user_id,
            memory_id=record.memory_id,
            event_type=event,
            revision=record.revision,
            memory_epoch=record.memory_epoch,
            actor=actor,
            metadata={'slot_key': record.slot_key, 'kind': record.kind.value, 'status': record.status.value},
            now=now,
        )


def _suppression_slot(record: MemoryRecord) -> str:
    """Слот suppression-маркера для удалённой записи."""
    return record.slot_key or ('procedural' if record.kind is MemoryKind.PROCEDURAL else 'episodic')


def _scope_applies(
    record_scope: ScopeType,
    record_scope_id: str | None,
    query_scope: ScopeType | None,
    query_scope_id: str | None,
) -> bool:
    """Применима ли запись к текущему scope (global + точное совпадение)."""
    if record_scope is ScopeType.GLOBAL:
        return True
    if query_scope is None or query_scope is ScopeType.GLOBAL:
        return False
    return record_scope is query_scope and record_scope_id == query_scope_id


def _priority(slot_key: str, scope: ScopeType) -> tuple[int, int]:
    """Порядок вытеснения pinned: ограничения задачи → план → коммуникация → прочее."""
    scope_rank = 0 if scope is ScopeType.TASK else 1
    if slot_key.startswith('task.'):
        slot_rank = 0
    elif slot_key.startswith('plan.'):
        slot_rank = 1
    elif slot_key.startswith('communication.'):
        slot_rank = 2
    else:
        slot_rank = 3
    return (scope_rank, slot_rank)


def _view(record: MemoryRecord) -> MemoryView:
    """Собрать безопасное представление записи."""
    value_text = (
        ', '.join(str(item) for item in record.value) if isinstance(record.value, list) else str(record.value or '')
    )
    source_refs = tuple(str(ref.get('id')) for ref in record.source_refs if ref.get('id'))
    source_ref = source_refs[0] if source_refs else None
    return MemoryView(
        memory_id=record.memory_id,
        logical_id=record.logical_id,
        revision=record.revision,
        kind=record.kind,
        content=record.content,
        status=record.status,
        confirmation_state=record.confirmation_state,
        scope_type=record.scope_type,
        scope_id=record.scope_id,
        origin_type=record.origin_type,
        assertion_mode=record.assertion_mode,
        is_pinned=record.is_pinned,
        is_historical=record.status is not MemoryStatus.ACTIVE,
        observed_at=record.observed_at,
        slot_key=record.slot_key,
        value_text=value_text,
        valid_from=record.valid_from,
        valid_to=record.valid_to,
        review_after=record.review_after,
        source_ref=source_ref,
        source_refs=source_refs,
    )


__all__ = ['MemoryPolicy', 'MemoryService']
