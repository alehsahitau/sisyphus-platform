"""Курация файловой памяти: гейтинг, окно входа, lease и атомарная активация.

Сервис не импортирует инфраструктуру и agent_core: контент читается через
`MemoryWorkspaceService`, агент — через узкий `MemoryCuratorAgentPort`, а вся
фиксация ревизии, watermark, inbox и терминального статуса job выполняется
одним вызовом репозитория в одной транзакции PostgreSQL.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.application.memory_workspace.curation_input import (
    CurationInput,
    conversation_chars,
    edits_chars,
    truncate_messages,
)
from src.application.memory_workspace.curation_validation import (
    CurationValidationError,
    apply_curator_decision,
)
from src.application.memory_workspace.dto import (
    CurationCommitKind,
    CuratorDecision,
    CuratorRequest,
    MemoryCurationCommit,
    MemoryCurationCommitResult,
    MemoryCurationConversation,
    MemoryCurationJob,
    MemoryCurationMessage,
    MemoryCurationRequestOutcome,
    MemoryCurationRequestResult,
    MemoryCurationRun,
    MemoryCurationStatusView,
    MemoryUserEdit,
)
from src.domain.memory_workspace import build_manifest
from src.domain.notification import NotificationKind

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from uuid import UUID

    from src.application.identity.ports import DeletionTombstonePort
    from src.application.memory_workspace.dto import MemoryWorkspaceState
    from src.application.memory_workspace.inbox import MemoryInboxService
    from src.application.memory_workspace.policy import FileMemoryPolicy
    from src.application.memory_workspace.ports import (
        MemoryCurationJobRepositoryPort,
        MemoryCuratorAgentPort,
        MemoryProductMemoryPort,
        MemoryWorkspaceRepositoryPort,
    )
    from src.application.memory_workspace.service import MemoryWorkspaceService
    from src.application.notifications.service import NotificationService

__all__ = [
    'GetMemoryCurationStatusQuery',
    'MemoryCurationAgentError',
    'MemoryCurationService',
    'RequestMemoryCurationUseCase',
]

_log = logging.getLogger(__name__)

#: Предел автоматических повторов после конфликта с пользовательской ревизией.
_MAX_CONFLICT_RETRIES = 3
#: Сколько пользовательских ревизий читать для описания правок/удалений.
_EDIT_REVISION_LIMIT = 500


class MemoryCurationAgentError(RuntimeError):
    """Ошибка вызова скрытого куратора с безопасным машинным кодом."""

    def __init__(self, code: str) -> None:
        """Сохранить код причины; сообщение исключения не содержит PII."""
        super().__init__(code)
        self.code = code


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь памяти.')
    return user_id.strip()


def _normalize_now(value: datetime) -> datetime:
    """Привести время к UTC, если часы вернули naive-значение."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class MemoryCurationService:
    """Планировщик и исполнитель курации файловой памяти."""

    def __init__(  # noqa: PLR0913 - явный DI портов, политики и часов
        self,
        *,
        repository: MemoryCurationJobRepositoryPort,
        workspace: MemoryWorkspaceService,
        inbox: MemoryInboxService,
        agent: MemoryCuratorAgentPort | None,
        policy: FileMemoryPolicy,
        notifications: NotificationService | None = None,
        tombstones: DeletionTombstonePort | None = None,
        product_memory: MemoryProductMemoryPort | None = None,
        clock: Callable[[], datetime] | None = None,
        agent_timeout_seconds: float | None = None,
        max_conflict_retries: int = _MAX_CONFLICT_RETRIES,
    ) -> None:
        """Собрать сервис на прикладных портах без импорта инфраструктуры."""
        if max_conflict_retries < 1:
            raise ValueError('max_conflict_retries должен быть положительным')
        self._repository = repository
        self._workspace = workspace
        self._inbox = inbox
        self._agent = agent
        self._policy = policy
        self._notifications = notifications
        self._tombstones = tombstones
        self._product_memory = product_memory
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._agent_timeout_seconds = agent_timeout_seconds
        self._max_conflict_retries = max_conflict_retries

    @property
    def scan_seconds(self) -> float:
        """Интервал автоматического скана из политики (не хардкод)."""
        return self._policy.curator_scan_seconds

    @property
    def lease_seconds(self) -> float:
        """Длительность lease задачи куратора из политики."""
        return self._policy.curator_lease_seconds

    @property
    def policy(self) -> FileMemoryPolicy:
        """Вернуть политику, которой руководствуется сервис."""
        return self._policy

    async def scan_due_users(self, now: datetime | None = None, limit: int = 20) -> list[str]:
        """Вернуть пользователей, которым пора планово актуализировать память."""
        if not self._policy.curator_active:
            return []
        current = self._now() if now is None else _normalize_now(now)
        due_before = current - timedelta(days=self._policy.curator_schedule_days)
        return await self._repository.list_due_users(now=current, due_before=due_before, limit=max(1, limit))

    async def enqueue_due(self, now: datetime | None = None, limit: int = 20) -> int:
        """Поставить плановые задачи для due-пользователей; вернуть число новых."""
        if not self._policy.curator_active:
            return 0
        current = self._now() if now is None else _normalize_now(now)
        due_users = await self.scan_due_users(now=current, limit=limit)
        created_count = 0
        for user_id in due_users:
            try:
                state = await self._workspace.get_state(user_id)
                if state.update_paused:
                    continue
                job, created = await self._repository.enqueue_or_get_active(
                    user_id=user_id,
                    trigger='schedule',
                    expected_epoch=state.memory_epoch,
                    base_revision=state.active_revision,
                    window_upper_bound=current,
                    now=current,
                )
            except Exception as exc:  # noqa: BLE001 - один пользователь не срывает скан остальных
                _log.warning(
                    'не удалось поставить плановую задачу куратора',
                    extra={'user_id': user_id, 'error_type': type(exc).__name__},
                )
                continue
            if created:
                created_count += 1
                _log.info(
                    'задача куратора поставлена',
                    extra={'user_id': user_id, 'job_id': str(job.job_id), 'trigger': job.trigger},
                )
        return created_count

    async def list_claimable_jobs(self, *, now: datetime, limit: int) -> list[MemoryCurationJob]:
        """Вернуть задачи, доступные к claim (для task-loop)."""
        if not self._policy.curator_active:
            return []
        return await self._repository.list_claimable(now=_normalize_now(now), limit=max(1, limit))

    async def claim_job(
        self,
        *,
        job_id: UUID,
        now: datetime,
        lease_seconds: float,
    ) -> MemoryCurationJob | None:
        """Захватить конкретную задачу с lease (для task-loop)."""
        if not self._policy.curator_active:
            return None
        return await self._repository.claim_job(
            job_id=job_id,
            now=_normalize_now(now),
            lease_seconds=lease_seconds,
        )

    async def run_claimed(self, *, job_id: UUID, attempts: int, now: datetime | None = None) -> None:
        """Загрузить захваченную job и обработать её, проверив владение попыткой."""
        job = await self._repository.get_job(job_id=job_id)
        if job is None or job.status != 'running' or job.attempts != attempts:
            return
        await self.process_claimed(job, attempts=attempts, now=now)

    async def request_manual(self, user_id: str) -> MemoryCurationRequestResult:  # noqa: PLR0911
        """Запустить ручную актуализацию с проверками policy, паузы и входа."""
        actor = _require_user(user_id)
        if not self._policy.curator_active:
            return MemoryCurationRequestResult(outcome=MemoryCurationRequestOutcome.DISABLED.value)
        try:
            deleted = await self._is_deleted(actor)
        except Exception as exc:  # noqa: BLE001 - явный отказ до постановки job
            _log.error(
                'проверка удалённого аккаунта недоступна',
                extra={'user_id': actor, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return MemoryCurationRequestResult(
                outcome=MemoryCurationRequestOutcome.FAILED.value,
                error_code='tombstone_unavailable',
            )
        if deleted:
            return MemoryCurationRequestResult(
                outcome=MemoryCurationRequestOutcome.DISABLED.value,
                error_code='account_deleted',
            )
        state = await self._workspace.get_state(actor)
        active = await self._repository.get_active_for_user(user_id=actor)
        if state.update_paused:
            return MemoryCurationRequestResult(
                outcome=MemoryCurationRequestOutcome.PAUSED.value,
                job_id=str(active.job_id) if active is not None else None,
                status=active.status if active is not None else '',
            )
        if active is not None:
            return MemoryCurationRequestResult(
                outcome=MemoryCurationRequestOutcome.ALREADY_RUNNING.value,
                job_id=str(active.job_id),
                status=active.status,
            )
        now = self._now()
        if not await self._has_input(actor, state, upper_bound=now):
            return MemoryCurationRequestResult(outcome=MemoryCurationRequestOutcome.NO_INPUT.value)
        job, created = await self._repository.enqueue_or_get_active(
            user_id=actor,
            trigger='manual',
            expected_epoch=state.memory_epoch,
            base_revision=state.active_revision,
            window_upper_bound=now,
            now=now,
        )
        if not created:
            return MemoryCurationRequestResult(
                outcome=MemoryCurationRequestOutcome.ALREADY_RUNNING.value,
                job_id=str(job.job_id),
                status=job.status,
            )
        _log.info(
            'задача куратора поставлена',
            extra={'user_id': actor, 'job_id': str(job.job_id), 'trigger': job.trigger},
        )
        return MemoryCurationRequestResult(
            outcome=MemoryCurationRequestOutcome.QUEUED.value,
            job_id=str(job.job_id),
            status=job.status,
        )

    async def process_claimed(  # noqa: C901, PLR0911, PLR0912
        self,
        job: MemoryCurationJob,
        *,
        attempts: int | None = None,
        now: datetime | None = None,
    ) -> None:
        """Обработать захваченную задачу куратора по полному контракту блока C."""
        if not self._policy.curator_active:
            return
        attempt = job.attempts if attempts is None else attempts
        if job.status != 'running' or job.attempts != attempt:
            return
        current = self._now() if now is None else _normalize_now(now)
        if not await self._guard_tombstone(job, attempt, current):
            return
        try:
            state = await self._workspace.get_state(job.user_id)
        except Exception as exc:  # noqa: BLE001 - состояние недоступно, job фиксируется терминально
            _log.error(
                'не удалось прочитать состояние памяти куратора',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'state_unavailable', current)
            return
        if state.update_paused:
            await self._defer_paused(job, attempt, current)
            return
        if state.memory_epoch != job.expected_epoch:
            await self._finish_simple(job, attempt, 'discarded', 'epoch_changed', current)
            _log.warning(
                'задача куратора отброшена: поколение памяти изменилось',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id)},
            )
            return
        try:
            input_data = await self._collect_input(job, state, current)
        except CurationValidationError as exc:
            message, extra = self._validation_log(job, exc, message='куратор: вход не прошёл проверку')
            _log.error(message, extra=extra)
            await self._fail_job(job, attempt, exc.code, current)
            return
        except Exception as exc:  # noqa: BLE001 - сбой чтения окна: watermark/inbox не двигаем
            _log.error(
                'не удалось собрать окно данных куратора',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'input_unavailable', current)
            return
        if not input_data.has_input:
            await self._finish_simple(job, attempt, 'no_changes', None, current)
            _log.info(
                'куратор: новых данных нет',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id)},
            )
            return
        try:
            decision = await self._curate_with_lease(job, attempt, input_data.request)
        except MemoryCurationAgentError as exc:
            _log.error(
                'куратор: модель не дала валидного решения',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'code': exc.code},
            )
            await self._fail_job(job, attempt, exc.code, current)
            return
        except Exception as exc:  # noqa: BLE001 - технический сбой модели не должен оставлять job running
            _log.error(
                'куратор: вызов модели завершился сбоем',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'model_failed', current)
            return
        if decision is None:
            _log.warning(
                'задача куратора потеряла lease',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'attempt': attempt},
            )
            return
        try:
            updated_files = apply_curator_decision(
                input_data.base_files,
                decision,
                max_memory_file_bytes=self._policy.max_memory_file_bytes,
                core_max_chars=self._policy.core_max_chars,
            )
        except CurationValidationError as exc:
            message, extra = self._validation_log(job, exc, message='куратор: решение не прошло проверку')
            _log.error(message, extra=extra)
            await self._fail_job(job, attempt, exc.code, current)
            return
        if decision.action == 'no_changes' or updated_files is None:
            await self._commit_no_changes(job, attempt, input_data, current)
            return
        await self._commit_update(job, attempt, input_data, updated_files, current)

    async def _guard_tombstone(self, job: MemoryCurationJob, attempt: int, now: datetime) -> bool:
        """Отбросить job удалённого аккаунта; вернуть `False`, если работа остановлена."""
        try:
            deleted = await self._is_deleted(job.user_id)
        except Exception as exc:  # noqa: BLE001 - проверка tombstone недоступна
            _log.error(
                'не удалось проверить tombstone аккаунта куратора',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'tombstone_unavailable', now)
            return False
        if deleted:
            await self._finish_simple(job, attempt, 'discarded', 'account_deleted', now)
            _log.warning(
                'задача куратора отброшена: аккаунт удалён',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id)},
            )
            return False
        return True

    async def _has_input(
        self,
        user_id: str,
        state: MemoryWorkspaceState,
        *,
        upper_bound: datetime,
    ) -> bool:
        """Проверить наличие нового run, inbox-заметки или пользовательской ревизии."""
        runs = await self._repository.list_runs_for_curation(
            user_id=user_id,
            after_created_at=state.last_curated_run_created_at,
            after_run_id=state.last_curated_run_id or '',
            upper_bound=upper_bound,
            limit=1,
        )
        if runs:
            return True
        if await self._inbox.has_pending_since(user_id, since=state.last_curated_at):
            return True
        edits = await self._workspace.list_user_revisions_after(
            user_id,
            after_revision_id=state.last_curated_revision or 0,
            limit=1,
        )
        return bool(edits)

    async def _collect_input(
        self,
        job: MemoryCurationJob,
        state: MemoryWorkspaceState,
        now: datetime,
    ) -> CurationInput:
        """Собрать активную память, правки, inbox, продукт и окно разговоров в бюджет."""
        snapshot = await self._workspace.get_snapshot(job.user_id)
        base_files = dict(snapshot.files)
        max_chars = self._policy.curator_max_input_chars
        used = sum(len(path) + len(content) for path, content in base_files.items())
        if used > max_chars:
            raise CurationValidationError('input_too_large')
        edits = await self._collect_user_edits(job.user_id, after_revision_id=state.last_curated_revision or 0)
        used += edits_chars(edits)
        if used > max_chars:
            raise CurationValidationError('input_too_large')
        notes, inbox_ids, used = await self._collect_inbox_notes(job.user_id, used=used, max_chars=max_chars)
        product, used = self._collect_product_memory(used=used, max_chars=max_chars)
        upper_bound = job.window_upper_bound or now
        runs = await self._repository.list_runs_for_curation(
            user_id=job.user_id,
            after_created_at=state.last_curated_run_created_at,
            after_run_id=state.last_curated_run_id or '',
            upper_bound=upper_bound,
            limit=self._policy.curator_batch_runs,
        )
        conversations, included_runs, used = await self._collect_conversations(
            job.user_id,
            runs,
            used=used,
            max_chars=max_chars,
        )
        watermark_at, watermark_id = self._next_watermark(state, included_runs)
        request = CuratorRequest(
            job_id=job.job_id,
            active_revision=snapshot.revision,
            memory_files=base_files,
            user_edits=tuple(edits),
            conversations=conversations,
            inbox_notes=tuple(notes),
            product_memory=product,
            max_input_chars=max_chars,
        )
        has_input = bool(included_runs or inbox_ids or edits)
        return CurationInput(
            request=request,
            base_files=base_files,
            base_revision=snapshot.revision,
            watermark_created_at=watermark_at,
            watermark_run_id=watermark_id,
            inbox_ids=tuple(inbox_ids),
            has_input=has_input,
        )

    async def _collect_user_edits(self, user_id: str, *, after_revision_id: int) -> list[MemoryUserEdit]:
        """Описать пользовательские ревизии после прошлой актуализации без содержимого."""
        revisions = await self._workspace.list_user_revisions_after(
            user_id,
            after_revision_id=after_revision_id,
            limit=_EDIT_REVISION_LIMIT,
        )
        edits: list[MemoryUserEdit] = []
        for info in revisions:
            parent_map: dict[str, str] = {}
            if info.parent_revision is not None:
                parent = await self._workspace.get_revision_info(user_id, info.parent_revision)
                if parent is not None:
                    parent_map = {entry.path: entry.sha256 for entry in parent.files}
            current_map = {entry.path: entry.sha256 for entry in info.files}
            added = tuple(sorted(set(current_map) - set(parent_map)))
            modified = tuple(
                sorted(path for path in current_map if path in parent_map and current_map[path] != parent_map[path])
            )
            deleted = tuple(sorted(set(parent_map) - set(current_map)))
            edits.append(
                MemoryUserEdit(
                    revision_id=info.revision_id,
                    parent_revision=info.parent_revision,
                    added=added,
                    modified=modified,
                    deleted=deleted,
                    created_at=info.created_at,
                )
            )
        return edits

    async def _collect_inbox_notes(
        self,
        user_id: str,
        *,
        used: int,
        max_chars: int,
    ) -> tuple[list[str], list[UUID], int]:
        """Отобрать pending-заметки с текстом в пределах бюджета."""
        items = await self._inbox.list_items(user_id)
        notes: list[str] = []
        inbox_ids: list[UUID] = []
        for item in items:
            if item.content_missing or item.text is None:
                continue
            text = item.text.strip()
            if not text:
                continue
            cost = len(text) + 16
            if used + cost > max_chars:
                continue
            notes.append(text)
            inbox_ids.append(item.inbox_id)
            used += cost
        return notes, inbox_ids, used

    def _collect_product_memory(self, *, used: int, max_chars: int) -> tuple[dict[str, str], int]:
        """Добавить read-only продуктовую память в пределах бюджета."""
        if not self._policy.product_memory_active or self._product_memory is None:
            return {}, used
        try:
            files_map = self._product_memory.load_files()
        except Exception as exc:  # noqa: BLE001 - справочник необязателен для курации
            _log.warning(
                'продуктовая память недоступна для куратора',
                extra={'error_type': type(exc).__name__},
            )
            return {}, used
        product: dict[str, str] = {}
        for name in sorted(files_map):
            text = files_map[name]
            cost = len(name) + len(text) + 16
            if used + cost > max_chars:
                break
            product[name] = text
            used += cost
        return product, used

    async def _collect_conversations(
        self,
        user_id: str,
        runs: Sequence[MemoryCurationRun],
        *,
        used: int,
        max_chars: int,
    ) -> tuple[tuple[MemoryCurationConversation, ...], list[MemoryCurationRun], int]:
        """Собрать run'ы с сообщениями user + финальный assistant в пределах бюджета."""
        if not runs:
            return (), [], used
        messages = await self._repository.list_curation_messages(
            user_id=user_id,
            run_ids=[run.run_id for run in runs],
        )
        grouped: dict[str, list[MemoryCurationMessage]] = {}
        for message in messages:
            grouped.setdefault(message.run_id, []).append(message)
        conversations: list[MemoryCurationConversation] = []
        included: list[MemoryCurationRun] = []
        for run in runs:
            run_messages = tuple(grouped.get(run.run_id, ()))
            cost = conversation_chars(run_messages)
            if used + cost > max_chars:
                remaining = max_chars - used
                if conversations:
                    break
                truncated = truncate_messages(run_messages, remaining - 64)
                conversations.append(
                    MemoryCurationConversation(
                        run_id=run.run_id,
                        created_at=run.created_at,
                        messages=truncated,
                    )
                )
                included.append(run)
                used = max_chars
                break
            conversations.append(
                MemoryCurationConversation(
                    run_id=run.run_id,
                    created_at=run.created_at,
                    messages=run_messages,
                )
            )
            included.append(run)
            used += cost
        return tuple(conversations), included, used

    @staticmethod
    def _next_watermark(
        state: MemoryWorkspaceState,
        included_runs: Sequence[MemoryCurationRun],
    ) -> tuple[datetime | None, str | None]:
        """Сдвинуть watermark только на фактически вошедшие в окно run'ы."""
        if included_runs:
            last = included_runs[-1]
            return last.created_at, last.run_id
        return state.last_curated_run_created_at, state.last_curated_run_id

    async def _curate_with_lease(
        self,
        job: MemoryCurationJob,
        attempt: int,
        request: CuratorRequest,
    ) -> CuratorDecision | None:
        """Вызвать агента, продлевая lease; `None` — владение попыткой потеряно."""
        if self._agent is None:
            raise MemoryCurationAgentError('agent_unavailable')
        agent_task = asyncio.create_task(self._agent.curate(request))
        lost = asyncio.Event()
        renew_task = asyncio.create_task(self._renew_loop(job, attempt, lost, agent_task))
        timeout = self._agent_timeout_seconds or self._policy.curator_lease_seconds
        try:
            return await asyncio.wait_for(agent_task, timeout=timeout)
        except asyncio.CancelledError:  # observability noqa L3: потеря lease/внешняя отмена
            if lost.is_set():
                return None
            raise
        except TimeoutError as exc:  # observability noqa L3: таймаут -> code job
            raise MemoryCurationAgentError('timeout') from exc
        finally:
            lost.set()
            renew_task.cancel()
            with suppress(asyncio.CancelledError):  # observability noqa L3: renew отменён
                await renew_task
            if not agent_task.done():
                agent_task.cancel()
            with suppress(Exception, asyncio.CancelledError):  # observability noqa L3: исход обработан
                await agent_task

    async def _renew_loop(
        self,
        job: MemoryCurationJob,
        attempt: int,
        lost: asyncio.Event,
        agent_task: asyncio.Task[CuratorDecision],
    ) -> None:
        """Периодически продлевать lease и отменить вызов при потере владения."""
        interval = max(0.01, self._policy.curator_lease_seconds / 3.0)
        while not lost.is_set():
            await asyncio.sleep(interval)
            if lost.is_set():
                return
            try:
                renewed = await self._repository.renew_lease(
                    job_id=job.job_id,
                    attempts=attempt,
                    now=self._now(),
                    lease_seconds=self._policy.curator_lease_seconds,
                )
            except Exception as exc:  # noqa: BLE001 - сбой продления трактуется как потеря lease
                _log.warning(
                    'не удалось продлить lease задачи куратора',
                    extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                )
                renewed = False
            if renewed:
                continue
            lost.set()
            if not agent_task.done():
                agent_task.cancel()
            return

    async def _commit_update(
        self,
        job: MemoryCurationJob,
        attempt: int,
        input_data: CurationInput,
        files: dict[str, str],
        now: datetime,
    ) -> None:
        """Записать файлы в S3 и атомарно активировать ревизию куратора."""
        try:
            revision_id = await self._workspace.allocate_revision_id()
            manifest = build_manifest(files)
            await self._workspace.prepare_curation_objects(
                user_id=job.user_id,
                revision_id=revision_id,
                files=files,
                job_id=job.job_id,
            )
        except Exception as exc:  # noqa: BLE001 - сбой S3 до commit не оставляет ревизию
            _log.error(
                'не удалось записать ревизию куратора в хранилище',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'storage_unavailable', now)
            return
        commit = MemoryCurationCommit(
            user_id=job.user_id,
            job_id=job.job_id,
            attempts=attempt,
            expected_epoch=job.expected_epoch,
            expected_revision=input_data.base_revision,
            revision_id=revision_id,
            manifest=manifest,
            watermark_created_at=input_data.watermark_created_at,
            watermark_run_id=input_data.watermark_run_id,
            inbox_ids=input_data.inbox_ids,
            event_metadata={'operation': 'curation', 'trigger': job.trigger, 'file_count': len(files)},
            now=now,
            max_conflict_retries=self._max_conflict_retries,
        )
        try:
            result = await self._repository.finalize_curation(commit)
        except Exception as exc:  # noqa: BLE001 - откат транзакции: удаляем S3-префикс
            _log.error(
                'не удалось зафиксировать ревизию куратора в PostgreSQL',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._workspace.discard_curation_objects(
                user_id=job.user_id,
                revision_id=revision_id,
                job_id=job.job_id,
            )
            await self._fail_job(job, attempt, 'finalize_failed', now)
            return
        if result.kind is CurationCommitKind.COMPLETED:
            _log.info(
                'ревизия памяти актуализирована куратором',
                extra={'user_id': job.user_id, 'revision_id': result.revision_id, 'job_id': str(job.job_id)},
            )
            if result.revision_id is not None:
                await self._notify_updated(job.user_id, result.revision_id)
            await self._workspace.cleanup_history_best_effort(job.user_id, now=now)
            return
        await self._workspace.discard_curation_objects(
            user_id=job.user_id,
            revision_id=revision_id,
            job_id=job.job_id,
        )
        self._log_non_completed(job, result)

    async def _commit_no_changes(
        self,
        job: MemoryCurationJob,
        attempt: int,
        input_data: CurationInput,
        now: datetime,
    ) -> None:
        """Зафиксировать успешный no_changes: watermark, inbox и статус без ревизии."""
        commit = MemoryCurationCommit(
            user_id=job.user_id,
            job_id=job.job_id,
            attempts=attempt,
            expected_epoch=job.expected_epoch,
            expected_revision=input_data.base_revision,
            revision_id=None,
            manifest=None,
            watermark_created_at=input_data.watermark_created_at,
            watermark_run_id=input_data.watermark_run_id,
            inbox_ids=input_data.inbox_ids,
            event_metadata={'operation': 'curation', 'trigger': job.trigger},
            now=now,
            max_conflict_retries=self._max_conflict_retries,
        )
        try:
            result = await self._repository.finalize_curation(commit)
        except Exception as exc:  # noqa: BLE001 - сбой фиксации откатывает watermark/inbox
            _log.error(
                'не удалось зафиксировать no_changes куратора',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'error_type': type(exc).__name__},
                exc_info=True,
            )
            await self._fail_job(job, attempt, 'finalize_failed', now)
            return
        if result.kind is CurationCommitKind.NO_CHANGES:
            _log.info(
                'куратор: изменений нет',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id)},
            )
            await self._workspace.cleanup_history_best_effort(job.user_id, now=now)
            return
        self._log_non_completed(job, result)

    def _validation_log(
        self,
        job: MemoryCurationJob,
        exc: CurationValidationError,
        *,
        message: str,
    ) -> tuple[str, dict[str, object]]:
        """Собрать сообщение и поля лога отказа валидации без содержимого памяти."""
        extra: dict[str, object] = {
            'user_id': job.user_id,
            'job_id': str(job.job_id),
            'code': exc.code,
            'error_type': type(exc).__name__,
        }
        if exc.code.startswith('injection_'):
            extra.update(
                {
                    'event': 'memory_injection_blocked',
                    'rule_ids': list(exc.rule_ids),
                    'score': exc.score,
                    'verdict': exc.verdict,
                }
            )
            return 'куратор: подозрительный ввод отклонён', extra
        return message, extra

    def _log_non_completed(self, job: MemoryCurationJob, result: MemoryCurationCommitResult) -> None:
        """Записать ожидаемый исход без активации и без уведомления."""
        extra = {
            'user_id': job.user_id,
            'job_id': str(job.job_id),
            'outcome': result.kind.value,
            'error_code': result.error_code,
        }
        if result.kind is CurationCommitKind.PAUSED:
            _log.info('задача куратора отложена до снятия паузы', extra=extra)
        elif result.kind is CurationCommitKind.RETRY:
            _log.warning('задача куратора переоткрыта: активная ревизия изменилась', extra=extra)
        elif result.kind is CurationCommitKind.JOB_LOST:
            _log.warning('задача куратора потеряла владение попыткой', extra=extra)
        else:
            _log.warning('задача куратора завершена без активации ревизии', extra=extra)

    async def _defer_paused(self, job: MemoryCurationJob, attempt: int, now: datetime) -> None:
        """Вернуть задачу в pending при паузе обновления без watermark и уведомления."""
        await self._repository.defer_job(job_id=job.job_id, attempts=attempt, error_code='paused', now=now)
        _log.info(
            'задача куратора отложена: обновление памяти на паузе',
            extra={'user_id': job.user_id, 'job_id': str(job.job_id)},
        )

    async def _finish_simple(
        self,
        job: MemoryCurationJob,
        attempt: int,
        status: str,
        error_code: str | None,
        now: datetime,
    ) -> None:
        """CAS-зафиксировать терминальный статус без изменения состояния памяти."""
        finished = await self._repository.finish_job(
            job_id=job.job_id,
            attempts=attempt,
            status=status,
            now=now,
            error_code=error_code,
        )
        if not finished:
            _log.warning(
                'статус задачи куратора не зафиксирован: попытка устарела',
                extra={'user_id': job.user_id, 'job_id': str(job.job_id), 'status': status},
            )

    async def _fail_job(
        self,
        job: MemoryCurationJob,
        attempt: int,
        code: str,
        now: datetime,
    ) -> None:
        """Зафиксировать failed с безопасным кодом, не двигая watermark/inbox."""
        await self._finish_simple(job, attempt, 'failed', code, now)

    async def _notify_updated(self, user_id: str, revision_id: int) -> None:
        """Создать `memory.updated` после commit; сбой уведомления не откатывает ревизию."""
        if self._notifications is None:
            return
        try:
            if await self._is_deleted(user_id):
                _log.warning(
                    'уведомление о памяти не создано: аккаунт удалён',
                    extra={'user_id': user_id, 'revision_id': revision_id},
                )
                return
            await self._notifications.publish(
                user_id=user_id,
                kind=NotificationKind.MEMORY_UPDATED,
                artifact_id=str(revision_id),
            )
        except Exception as exc:  # noqa: BLE001 - активация уже зафиксирована
            _log.error(
                'уведомление об актуализации памяти не создано',
                extra={'user_id': user_id, 'revision_id': revision_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )

    async def _is_deleted(self, user_id: str) -> bool:
        """Проверить durable tombstone удалённого аккаунта, если порт подключён."""
        if self._tombstones is None:
            return False
        return await self._tombstones.is_user_deleted(user_id=user_id)

    def _now(self) -> datetime:
        """Текущее время с UTC fallback."""
        return _normalize_now(self._clock())


class RequestMemoryCurationUseCase:
    """Ручной запрос актуализации памяти владельцем из проверенного principal."""

    def __init__(
        self,
        *,
        service: MemoryCurationService | None,
        policy: FileMemoryPolicy | None = None,
    ) -> None:
        """Собрать use case; при выключенной файловой памяти сервиса нет."""
        self._service = service
        self._policy = policy

    async def execute(self, user_id: str) -> MemoryCurationRequestResult:
        """Запустить ручную курацию и вернуть типизированный исход для UI."""
        if self._service is None or (self._policy is not None and not self._policy.curator_active):
            return MemoryCurationRequestResult(outcome=MemoryCurationRequestOutcome.DISABLED.value)
        return await self._service.request_manual(user_id)


class GetMemoryCurationStatusQuery:
    """Текущий/последний статус курации памяти владельца."""

    def __init__(
        self,
        *,
        repository: MemoryCurationJobRepositoryPort | None,
        workspace_repository: MemoryWorkspaceRepositoryPort | None = None,
        policy: FileMemoryPolicy | None = None,
    ) -> None:
        """Собрать запрос на прикладных портах без адаптеров."""
        self._repository = repository
        self._workspace_repository = workspace_repository
        self._policy = policy

    async def execute(self, user_id: str) -> MemoryCurationStatusView:
        """Вернуть поля статуса, совместимые с контрактом UI-блока D."""
        actor = _require_user(user_id)
        if self._policy is not None and not self._policy.enabled:
            return MemoryCurationStatusView()
        if self._repository is None:
            return MemoryCurationStatusView()
        active = await self._repository.get_active_for_user(user_id=actor)
        job = active
        if job is None:
            latest = await self._repository.list_jobs(user_id=actor, limit=1)
            job = latest[0] if latest else None
        state = (
            await self._workspace_repository.get_state(user_id=actor)
            if self._workspace_repository is not None
            else None
        )
        if job is None:
            return MemoryCurationStatusView(last_curated_at=state.last_curated_at if state is not None else None)
        return MemoryCurationStatusView(
            job_id=str(job.job_id),
            status=job.status,
            trigger=job.trigger,
            error_code=job.error_code,
            created_at=job.created_at,
            updated_at=job.updated_at,
            finished_at=job.finished_at,
            last_curated_at=state.last_curated_at if state is not None else None,
        )
