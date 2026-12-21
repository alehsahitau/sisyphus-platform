"""Durable memory jobs: извлечение, epoch-safe discard и suppression."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from openinference.semconv.trace import SpanAttributes
from opentelemetry.context import get_value

from src.agent_core.agent_tracing import trace_context
from src.application.conversations.history import ConversationHistoryService
from src.application.errors import InvalidCommandError
from src.application.memory.dto import (
    MEMORY_JOB_PAUSED_RETRY,
    ConfirmMemoryCommand,
    DeleteMemoryCommand,
    ForgetAllMemoryCommand,
    ListMemoriesQuery,
    MemoryJob,
    SetMemoryControlsCommand,
)
from src.application.memory.extraction import DeterministicMemoryExtractor
from src.application.memory.jobs import MemoryJobService
from src.application.memory.service import MemoryPolicy, MemoryService
from src.infrastructure.llm.memory_extraction import LLMMemoryExtractor
from src.infrastructure.logging import clear_log_context, current_log_context
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryMemoryJobRepository,
    InMemoryMemoryRepository,
)
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

if TYPE_CHECKING:
    import pytest

    from src.domain.memory import MemoryRecord

_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
_USER = 'usr_jobs'


class _MutableClock:
    """Сдвигаемое время для проверки отложенного повтора job."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


def _services(
    extractor: Any | None = None,
    clock: _MutableClock | None = None,
    trace: Any | None = None,
) -> tuple[MemoryService, MemoryJobService, InMemoryMemoryJobRepository, ConversationHistoryService]:
    """Собрать память, jobs и историю на in-memory адаптерах."""
    records = InMemoryMemoryRepository()
    jobs_repo = InMemoryMemoryJobRepository()
    now = clock or _MutableClock(_NOW)
    memory = MemoryService(
        repository=records,
        jobs=jobs_repo,
        policy=MemoryPolicy(
            read_enabled=True,
            write_enabled=True,
            pinned_enabled=True,
            episodic_enabled=True,
            semantic_candidates_enabled=True,
        ),
        clock=now,
    )
    history = ConversationHistoryService(conversations=InMemoryConversationRepository(), clock=now)
    jobs = MemoryJobService(
        jobs=jobs_repo,
        memory=memory,
        history=history,
        extractor=extractor or DeterministicMemoryExtractor(),
        clock=now,
        trace_context=trace,
    )
    return memory, jobs, jobs_repo, history


async def test_explicit_request_becomes_candidate_and_job_completes() -> None:
    """«Запомни …» из user message создаёт кандидата, а не active."""
    memory, jobs, _, history = _services()
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-1',
        content='Запомни: общаемся на русском языке.',
    )

    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-1') is True
    assert await jobs.process_pending() == 1

    items = await memory.list_memories(ListMemoriesQuery(user_id=_USER, include_history=True))
    semantic = [item for item in items if item.kind.value == 'semantic']
    assert len(semantic) == 1
    assert semantic[0].content == 'communication.language: ru'
    assert semantic[0].status.value == 'candidate'


async def test_job_reads_all_user_turns_of_run_in_chronological_order() -> None:
    """У запуска несколько ходов из очереди: job берёт все и склеивает по `created_at`, `message_id`."""
    # Arrange: два хода с одинаковым временем; порядок задаёт `message_id`.
    calls: list[str] = []

    class _SpyExtractor(DeterministicMemoryExtractor):
        async def aextract(self, user_text: str) -> Any:
            calls.append(user_text)
            return await super().aextract(user_text)

    memory, jobs, _, history = _services(extractor=_SpyExtractor())
    for message_id, content in (
        ('msg-b', 'Запомни: отвечай кратко.'),
        ('msg-a', 'Запомни: общаемся на русском языке.'),
    ):
        await history.record_user_message(
            conversation_id='conv',
            user_id=_USER,
            thread_id='conv',
            agent_id='agent',
            run_id='run-queue',
            content=content,
            message_id=message_id,
        )
    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-queue') is True

    # Act: одна обработка очереди.
    processed = await jobs.process_pending()

    # Assert: extractor получил оба хода в порядке `created_at`, затем `message_id`.
    expected_text = 'Запомни: общаемся на русском языке.\n\nЗапомни: отвечай кратко.'
    assert processed == 1
    assert calls == [expected_text]
    items = await memory.list_memories(ListMemoriesQuery(user_id=_USER, include_history=True))
    by_slot = {item.slot_key: item for item in items if item.kind.value == 'semantic'}
    assert set(by_slot) == {'communication.language', 'communication.detail_level'}
    language = by_slot['communication.language']
    assert language.source_refs == ('msg-a', 'msg-b', 'run-queue')
    episodic = [item for item in items if item.kind.value == 'episodic']
    assert [item.content for item in episodic] == [expected_text]


async def test_job_without_user_turns_is_discarded_as_missing_segment() -> None:
    """Нет пользовательских ходов — прежний терминальный `missing_segment`, а не failed."""
    # Arrange: job поставлена, но сообщений у запуска нет.
    _memory, jobs, jobs_repo, _history = _services()
    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-empty') is True
    [pending] = await jobs_repo.list_pending(now=_NOW, limit=10)

    # Act: одна обработка очереди.
    processed = await jobs.process_pending()

    # Assert: job отброшена честной причиной.
    assert processed == 1
    stored = await jobs_repo.get(job_id=pending.job_id)
    assert stored is not None
    assert stored.status == 'discarded'
    assert stored.last_error == 'missing_segment'


async def test_reconcile_restores_job_for_completed_run_once() -> None:
    """Reconciliation ставит потерянную job один раз; повтор дубликата не создаёт."""
    _memory, jobs, jobs_repo, _ = _services()

    class _RunsWithoutJob(InMemoryMemoryJobRepository):
        async def list_completed_without_job(
            self,
            *,
            created_after: datetime,
            limit: int,
        ) -> list[tuple[str, str, datetime]]:
            del created_after, limit
            return [(_USER, 'run-lost', _NOW)]

    jobs_repo.list_completed_without_job = _RunsWithoutJob().list_completed_without_job.__get__(jobs_repo)

    assert await jobs.reconcile() == 1
    assert await jobs.reconcile() == 0


async def test_forget_all_during_extraction_discards_stale_job() -> None:
    """Forget All во время extraction не даёт job воскресить удалённую запись."""
    barrier = asyncio.Event()
    release = asyncio.Event()

    class _BlockingExtractor(DeterministicMemoryExtractor):
        async def aextract(self, user_text: str) -> Any:
            barrier.set()
            await release.wait()
            return await super().aextract(user_text)

    memory, jobs, _, history = _services(extractor=_BlockingExtractor())
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-race',
        content='Запомни: общаемся на русском языке.',
    )
    await jobs.enqueue_from_run(user_id=_USER, run_id='run-race')
    task = asyncio.create_task(jobs.process_pending())
    await barrier.wait()

    await memory.forget_all(ForgetAllMemoryCommand(user_id=_USER))
    release.set()
    await task

    assert await memory.list_memories(ListMemoriesQuery(user_id=_USER, include_history=True)) == []


async def test_write_pause_stops_extraction_and_defers_job_until_unpaused() -> None:
    """Пауза записи останавливает обработку: extractor не вызывается, job ждёт снятия паузы."""
    calls: list[str] = []

    class _SpyExtractor(DeterministicMemoryExtractor):
        async def aextract(self, user_text: str) -> Any:
            calls.append(user_text)
            return await super().aextract(user_text)

    clock = _MutableClock(_NOW)
    memory, jobs, jobs_repo, history = _services(extractor=_SpyExtractor(), clock=clock)
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-paused',
        content='Запомни: общаемся на русском языке.',
    )
    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-paused') is True
    await memory.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=False, write_paused=True))

    assert await jobs.process_pending() == 0
    assert calls == []
    assert await jobs_repo.list_pending(now=clock.now, limit=10) == []

    clock.advance(MEMORY_JOB_PAUSED_RETRY + timedelta(minutes=1))
    [deferred] = await jobs_repo.list_pending(now=clock.now, limit=10)
    assert deferred.status == 'pending'
    assert await jobs.process_pending() == 0
    assert calls == []
    assert await jobs_repo.list_pending(now=clock.now, limit=10) == []

    await memory.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=False, write_paused=False))
    clock.advance(MEMORY_JOB_PAUSED_RETRY + timedelta(minutes=1))
    assert await jobs.process_pending() == 1
    assert len(calls) == 1

    items = await memory.list_memories(ListMemoriesQuery(user_id=_USER, include_history=True))
    semantic = [item for item in items if item.kind.value == 'semantic']
    assert [item.content for item in semantic] == ['communication.language: ru']


async def test_write_pause_skips_enqueue_and_reconcile_until_unpaused() -> None:
    """Пауза записи не создаёт новые jobs; после снятия reconciliation ставит их снова."""
    memory, jobs, jobs_repo, _ = _services()

    class _RunsWithoutJob(InMemoryMemoryJobRepository):
        async def list_completed_without_job(
            self,
            *,
            created_after: datetime,
            limit: int,
        ) -> list[tuple[str, str, datetime]]:
            del created_after, limit
            return [(_USER, 'run-paused-enqueue', _NOW)]

    jobs_repo.list_completed_without_job = _RunsWithoutJob().list_completed_without_job.__get__(jobs_repo)
    await memory.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=False, write_paused=True))

    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-paused-enqueue') is False
    assert await jobs.reconcile() == 0
    assert await jobs_repo.list_pending(now=_NOW, limit=10) == []

    await memory.set_controls(SetMemoryControlsCommand(user_id=_USER, read_paused=False, write_paused=False))

    assert await jobs.reconcile() == 1
    assert len(await jobs_repo.list_pending(now=_NOW, limit=10)) == 1


async def test_deleted_segment_is_suppressed_for_future_jobs() -> None:
    """Suppression-маркер запрещает старому сегменту вернуть удалённый слот."""
    memory, jobs, jobs_repo, history = _services()
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-del',
        content='Запомни: общаемся на русском языке.',
    )
    await jobs.enqueue_from_run(user_id=_USER, run_id='run-del')
    await jobs.process_pending()
    candidates = await memory.list_memories(ListMemoriesQuery(user_id=_USER))
    candidate = candidates[0]
    active = await memory.confirm(ConfirmMemoryCommand(user_id=_USER, memory_id=candidate.memory_id))
    await memory.delete(DeleteMemoryCommand(user_id=_USER, memory_id=active.memory_id))

    assert await jobs_repo.is_suppressed(
        user_id=_USER,
        source_segment_id='run-del',
        slot_key='communication.language',
        now=_NOW,
    )


async def test_failed_job_is_reopened_for_same_segment() -> None:
    """После трёх неудач повторный enqueue того же сегмента создаёт pending job."""
    _, jobs, jobs_repo, history = _services()
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-retry',
        content='Запомни: общаемся на русском языке.',
    )
    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-retry') is True

    for attempt in range(3):
        claimed_at = _NOW + timedelta(seconds=attempt * 10 + 1)
        [pending] = await jobs_repo.list_pending(now=claimed_at, limit=10)
        lease = claimed_at + timedelta(minutes=5)
        assert await jobs_repo.try_mark_running(
            job_id=pending.job_id,
            now=claimed_at,
            expected_updated_at=pending.updated_at,
            lease_until=lease,
        )
        assert await jobs_repo.mark_failed(
            job_id=pending.job_id,
            error='boom',
            now=claimed_at + timedelta(seconds=1),
            expected_updated_at=claimed_at,
            expected_lease_until=lease,
        )

    assert await jobs_repo.list_pending(now=_NOW, limit=10) == []
    retry = MemoryJob(
        job_id=uuid4(),
        user_id=_USER,
        source_segment_id='run-retry',
        memory_epoch=0,
        created_at=_NOW + timedelta(seconds=10),
        updated_at=_NOW + timedelta(seconds=10),
    )
    assert await jobs_repo.enqueue(retry) is not None
    [reopened] = await jobs_repo.list_pending(now=_NOW + timedelta(seconds=11), limit=10)
    assert reopened.job_id == retry.job_id
    assert reopened.attempts == 0


async def test_cas_conflict_on_mark_failed_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    """CAS-отказ при `mark_failed` не глотается: WARNING с job_id и владельцем."""
    # Arrange: extraction падает, а терминальная CAS-запись больше не наша.
    clear_log_context()
    buf, _ = _capture_json_logs()

    class _FailingExtractor(DeterministicMemoryExtractor):
        async def aextract(self, user_text: str) -> Any:
            del user_text
            raise RuntimeError('extract failed')

    _memory, jobs, jobs_repo, history = _services(extractor=_FailingExtractor())

    async def _conflict(**_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(jobs_repo, 'mark_failed', _conflict)
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-cas',
        content='Запомни: общаемся на русском языке.',
    )
    await jobs.enqueue_from_run(user_id=_USER, run_id='run-cas')

    # Act
    processed = await jobs.process_pending()

    # Assert: job обработан, но потеря владения видна в WARNING.
    assert processed == 1
    records = [
        item for item in _parse_json_lines(buf) if item['message'] == 'memory job не помечен failed: владение потеряно'
    ]
    assert len(records) == 1
    record = records[0]
    assert record['level'] == 'WARNING'
    assert record['error_type'] == 'cas_conflict'
    assert record['user_id'] == _USER
    assert record['job_id']


def test_extractor_requires_explicit_remember_phrase() -> None:
    """Без «запомни/remember» extractor не создаёт предпочтений."""
    extractor = DeterministicMemoryExtractor()

    assert extractor.extract('Я люблю русский язык, но это просто разговор.') == ()
    assert extractor.extract('Запомни: общаемся на русском языке.') != ()


class _Structured:
    """Fake structured-output runnable."""

    def __init__(self, result: object) -> None:
        self._result = result

    async def ainvoke(self, messages: object) -> object:
        del messages
        return self._result


class _FakeModel:
    """Fake-модель с `with_structured_output`."""

    def __init__(self, result: object) -> None:
        self._result = result

    def with_structured_output(self, schema: object) -> _Structured:
        del schema
        return _Structured(self._result)


async def test_llm_extractor_maps_structured_output_and_filters_slots() -> None:
    """LLM-ответ валидируется по SlotRegistry; неизвестные слоты отбрасываются."""
    result = SimpleNamespace(
        items=[
            SimpleNamespace(slot_key='task.constraints', value='', values=['без внешних сервисов'], content=''),
            SimpleNamespace(slot_key='unknown.slot', value='x', values=[], content=''),
        ]
    )
    extractor = LLMMemoryExtractor(model=_FakeModel(result))  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseChatModel

    extracted = await extractor.aextract('Запомни: работаем без внешних сервисов')

    assert len(extracted) == 1
    assert extracted[0].slot_key == 'task.constraints'
    assert extracted[0].value == ['без внешних сервисов']


async def test_llm_extractor_falls_back_on_error() -> None:
    """Сбой LLM не теряет job: работает детерминированный fallback."""

    class _BrokenModel:
        def with_structured_output(self, schema: object) -> object:
            del schema
            raise RuntimeError('model down')

    extractor = LLMMemoryExtractor(model=_BrokenModel())  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseChatModel

    extracted = await extractor.aextract('Запомни: общаемся на английском языке')

    assert any(item.slot_key == 'communication.language' for item in extracted)


async def test_llm_extractor_skips_without_memory_signal() -> None:
    """Без явного сигнала модели не вызывается."""
    calls = 0

    class _CountingModel:
        def with_structured_output(self, schema: object) -> object:
            del schema
            nonlocal calls
            calls += 1
            return _Structured(SimpleNamespace(items=[]))

    extractor = LLMMemoryExtractor(model=_CountingModel())  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseChatModel

    assert await extractor.aextract('Обычный разговор без просьбы') == ()
    assert calls == 0


async def test_rejected_candidate_is_skipped_with_debug_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отклонённый кандидат не рвёт job, но пропуск виден в DEBUG с `slot_key`."""
    # Arrange: память отклоняет запись, job поставлена на сообщение с кандидатом.
    clear_log_context()
    buf, _ = _capture_json_logs()
    memory, jobs, _jobs_repo, history = _services()

    async def _reject(_command: Any) -> MemoryRecord:
        raise InvalidCommandError('запись памяти выключена')

    monkeypatch.setattr(memory, 'propose', _reject)
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-reject',
        content='Запомни: общаемся на русском языке.',
    )
    await jobs.enqueue_from_run(user_id=_USER, run_id='run-reject')

    # Act: единственная обработка очереди.
    processed = await jobs.process_pending()

    # Assert: job завершена, пропуск кандидата оставил след.
    assert processed == 1
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'memory-кандидат пропущен']
    assert len(records) == 1
    record = records[0]
    assert record['level'] == 'DEBUG'
    assert record['slot_key'] == 'communication.language'
    assert record['error_type'] == 'InvalidCommandError'
    assert record['code'] == 'invalid_command'
    assert record['user_id'] == _USER
    assert 'job_id' in record


async def test_extraction_spans_carry_user_and_run_attribution() -> None:
    """Спаны LLM-экстракции привязаны к пользователю и запуску, иначе их не найти в Phoenix."""
    # Arrange: extractor фиксирует атрибуты трейсинга в момент вызова `aextract`.
    observed: dict[str, Any] = {}

    class _ContextSpyExtractor(DeterministicMemoryExtractor):
        async def aextract(self, user_text: str) -> Any:
            raw_metadata = get_value(SpanAttributes.METADATA)
            observed['user_id'] = get_value(SpanAttributes.USER_ID)
            # Не строка — значит `trace_context` не привязал metadata: словарь
            # останется пустым, и ассерты ниже покажут именно это.
            observed['metadata'] = json.loads(raw_metadata) if isinstance(raw_metadata, str) else {}
            observed['tags'] = get_value(SpanAttributes.TAG_TAGS)
            observed['log_context'] = current_log_context()
            return ()

    _memory, jobs, jobs_repo, history = _services(extractor=_ContextSpyExtractor(), trace=trace_context)
    await history.record_user_message(
        conversation_id='conv',
        user_id=_USER,
        thread_id='conv',
        agent_id='agent',
        run_id='run-trace',
        content='Запомни: общаемся на русском языке.',
    )
    assert await jobs.enqueue_from_run(user_id=_USER, run_id='run-trace') is True
    [queued] = await jobs_repo.list_pending(now=_NOW, limit=10)

    # Act: единственная обработка очереди.
    processed = await jobs.process_pending()

    # Assert: на момент вызова extractor'а активны `user.id`, `run_id` и `job_id`.
    assert processed == 1
    assert observed['user_id'] == _USER
    assert observed['metadata']['run_id'] == 'run-trace'
    assert observed['metadata']['job_id'] == str(queued.job_id)
    assert observed['tags'] == ['memory_extractor']
    assert observed['log_context']['user_id'] == _USER
    assert observed['log_context']['run_id'] == 'run-trace'
    # Обёртка покрывает только экстракцию: после неё контекст не протекает.
    assert get_value(SpanAttributes.USER_ID) is None
    assert get_value(SpanAttributes.METADATA) is None
