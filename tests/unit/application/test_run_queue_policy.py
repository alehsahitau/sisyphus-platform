"""Unit: приоритет, квоты и aging очереди запусков (in-memory паритет)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _record(
    run_id: str,
    *,
    user_id: str = 'user-a',
    execution_class: str = 'interactive',
    created_at: datetime | None = None,
    status: RunStatus = RunStatus.ACCEPTED,
    resume_payload: dict[str, Any] | None = None,
) -> RunRecord:
    """Собрать запись запуска с уникальным разговором."""
    return RunRecord(
        run_id=run_id,
        conversation_id=f'conv-{run_id}',
        thread_id=f'conv-{run_id}',
        user_id=user_id,
        agent_id='agent',
        status=status,
        execution_class=execution_class,
        resume_payload=resume_payload,
        created_at=created_at or _NOW,
        updated_at=created_at or _NOW,
    )


async def _seed(
    runs: InMemoryRunRepository,
    run_id: str,
    *,
    user_id: str = 'user-a',
    execution_class: str = 'interactive',
    created_at: datetime | None = None,
    status: RunStatus = RunStatus.ACCEPTED,
    resume_payload: dict[str, Any] | None = None,
    with_input: bool = True,
) -> RunRecord:
    """Создать запуск и вход, как это делает приём хода."""
    stored = await runs.create(
        _record(
            run_id,
            user_id=user_id,
            execution_class=execution_class,
            created_at=created_at,
            status=status,
            resume_payload=resume_payload,
        )
    )
    if with_input and status is RunStatus.ACCEPTED:
        await runs.save_input(run_id=run_id, prompt='вход', now=created_at or _NOW)
    return stored


class _CompletedExecutor:
    """Исполнитель, сразу отдающий терминал `completed`."""

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Отдать терминальное событие без задержки."""
        del request
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _NoopResumer:
    """Пустой resume-порт для worker'а в тестах."""

    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Ничего не отдавать."""
        del request
        if False:  # pragma: no cover - генератор без событий
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


def _worker(repo: InMemoryRunRepository, *, max_concurrent: int = 4) -> tuple[RunWorker, RunCoordinator]:
    """Собрать worker на in-memory координаторе с фиксированными часами."""
    events = InMemoryRunEventStore(runs=repo)
    coordinator = RunCoordinator(
        runs=repo,
        events=events,
        clock=lambda: _NOW,
        finalizer=InMemoryRunFinalizer(runs=repo, events=events),
    )
    worker = RunWorker(
        runs=coordinator,
        executor=_CompletedExecutor(),
        resumer=_NoopResumer(),
        worker_id='worker-a',
        max_concurrent_runs=max_concurrent,
        max_running_subagent=2,
        background_worker_slots=2,
        background_age_boost_after_sec=120,
    )
    return worker, coordinator


async def test_priority_order_aging_and_background_quota_in_list() -> None:
    """HITL-resume первым, aged фон выше интерактива, фон ограничен квотой."""
    repo = InMemoryRunRepository()
    await _seed(
        repo,
        'hitl',
        created_at=_NOW - timedelta(minutes=10),
        resume_payload={'decisions': [{'type': 'approve'}]},
    )
    await _seed(repo, 'interactive', created_at=_NOW - timedelta(seconds=60))
    await _seed(repo, 'followup', execution_class='subagent_followup', created_at=_NOW - timedelta(seconds=50))
    await _seed(repo, 'goal', execution_class='goal', created_at=_NOW - timedelta(seconds=40))
    await _seed(repo, 'bg-aged', execution_class='subagent', created_at=_NOW - timedelta(seconds=121))
    await _seed(repo, 'bg-fresh', execution_class='subagent', created_at=_NOW - timedelta(seconds=30))
    await _seed(repo, 'bg-late', execution_class='subagent', created_at=_NOW - timedelta(seconds=20))

    # Arrange+Act: 2 фоновых кандидата в пределах квоты (aged + первый свежий).
    listed = await repo.list_claimable(
        now=_NOW,
        limit=10,
        max_active_per_user=5,
        max_running_subagent=2,
        background_age_boost_after_sec=120,
    )

    # Assert.
    assert listed[:5] == ['hitl', 'bg-aged', 'interactive', 'followup', 'goal']
    assert set(listed[5:]) == {'bg-fresh'}
    assert 'bg-late' not in listed


async def test_prefer_foreground_hides_background_when_interactive_exists() -> None:
    """Одному слоту worker'а фон доступен только без интерактивной работы."""
    repo = InMemoryRunRepository()
    await _seed(repo, 'bg-aged', execution_class='subagent', created_at=_NOW - timedelta(seconds=200))
    await _seed(repo, 'interactive', created_at=_NOW - timedelta(seconds=10))

    listed = await repo.list_claimable(
        now=_NOW,
        limit=1,
        max_running_subagent=2,
        background_age_boost_after_sec=120,
        prefer_foreground=True,
    )

    assert listed == ['interactive']


async def test_claim_excludes_subagent_from_per_user_limit_and_checks_global_quota() -> None:
    """Фон не занимает интерактивный лимит пользователя и упирается в глобальную квоту."""
    repo = InMemoryRunRepository()
    await _seed(repo, 'bg-running-1', user_id='user-a', execution_class='subagent', status=RunStatus.RUNNING)
    await _seed(repo, 'bg-running-2', user_id='user-b', execution_class='subagent', status=RunStatus.RUNNING)
    await _seed(repo, 'bg-next', user_id='user-c', execution_class='subagent')
    await _seed(repo, 'interactive-a', user_id='user-a', execution_class='interactive')

    listed = await repo.list_claimable(
        now=_NOW,
        limit=10,
        max_active_per_user=1,
        max_running_subagent=2,
    )
    assert 'interactive-a' in listed
    assert 'bg-next' not in listed

    claimed_interactive = await repo.claim(
        run_id='interactive-a',
        worker_id='worker-a',
        lease_seconds=30,
        now=_NOW,
        max_active_per_user=1,
        max_running_subagent=2,
    )
    assert claimed_interactive is not None

    blocked = await repo.claim(
        run_id='bg-next',
        worker_id='worker-a',
        lease_seconds=30,
        now=_NOW,
        max_active_per_user=1,
        max_running_subagent=2,
    )
    assert blocked is None

    # Освободили один фоновый слот: квота снова пропускает `bg-next`.
    await repo.transition(run_id='bg-running-1', status=RunStatus.COMPLETED, now=_NOW)
    claimed_bg = await repo.claim(
        run_id='bg-next',
        worker_id='worker-a',
        lease_seconds=30,
        now=_NOW,
        max_active_per_user=1,
        max_running_subagent=2,
    )
    assert claimed_bg is not None


async def test_claim_blocks_second_interactive_at_per_user_limit() -> None:
    """Интерактивный лимит пользователя сохраняет смысл для не-фоновых запусков."""
    repo = InMemoryRunRepository()
    await _seed(repo, 'interactive-running', user_id='user-a', status=RunStatus.RUNNING)
    await _seed(repo, 'interactive-next', user_id='user-a')

    blocked = await repo.claim(
        run_id='interactive-next',
        worker_id='worker-a',
        lease_seconds=30,
        now=_NOW,
        max_active_per_user=1,
    )

    assert blocked is None


async def test_single_slot_worker_prefers_interactive_then_runs_background() -> None:
    """Worker с одним слотом сначала исполняет интерактив, фон — после него."""
    repo = InMemoryRunRepository()
    await _seed(repo, 'bg-aged', execution_class='subagent', created_at=_NOW - timedelta(seconds=300))
    await _seed(repo, 'interactive', execution_class='interactive', created_at=_NOW - timedelta(seconds=10))
    worker, _coordinator = _worker(repo, max_concurrent=1)

    first = await worker.tick()
    second = await worker.tick()

    assert first == 1
    assert second == 1
    interactive = await repo.get('interactive')
    background = await repo.get('bg-aged')
    assert interactive is not None
    assert interactive.status is RunStatus.COMPLETED
    assert background is not None
    assert background.status is RunStatus.COMPLETED


async def test_worker_logs_when_aged_background_preempts_interactive(caplog: pytest.LogCaptureFixture) -> None:
    """Aged-фон, обошедший интерактив в батче, фиксируется метрикой-логом."""
    repo = InMemoryRunRepository()
    await _seed(repo, 'bg-aged', execution_class='subagent', created_at=_NOW - timedelta(seconds=300))
    await _seed(repo, 'interactive', execution_class='interactive', created_at=_NOW - timedelta(seconds=10))
    worker, _coordinator = _worker(repo, max_concurrent=4)

    with caplog.at_level(logging.INFO):
        claimed = await worker.tick()

    assert claimed == 2
    preempted = [record for record in caplog.records if getattr(record, 'code', None) == 'interactive_preempted']
    assert len(preempted) == 1


async def test_four_slot_worker_claims_at_most_two_background_runs() -> None:
    """Фоновая квота 2 из 4 не даёт worker'у забрать всю пачку фоном."""
    repo = InMemoryRunRepository()
    for index in range(4):
        await _seed(
            repo,
            f'bg-{index}',
            execution_class='subagent',
            created_at=_NOW - timedelta(seconds=10 + index),
        )
    worker, _coordinator = _worker(repo, max_concurrent=4)

    claimed = await worker.tick()

    assert claimed == 2
    stored = [await repo.get(f'bg-{index}') for index in range(4)]
    assert sum(1 for run in stored if run is not None and run.status is RunStatus.COMPLETED) == 2


@pytest.mark.parametrize('running_background', [0, 1, 2])
async def test_background_quota_leaves_foreground_slots(running_background: int) -> None:
    """При заполненной фоновой очереди новый чат всё ещё получает слот 4-слотового worker'а."""
    repo = InMemoryRunRepository()
    for index in range(running_background):
        await _seed(
            repo,
            f'bg-running-{index}',
            user_id=f'user-bg-{index}',
            execution_class='subagent',
            status=RunStatus.RUNNING,
        )
    for index in range(5):
        await _seed(
            repo,
            f'bg-queued-{index}',
            user_id=f'user-q-{index}',
            execution_class='subagent',
            created_at=_NOW - timedelta(seconds=30 + index),
        )
    await _seed(
        repo,
        'chat-new',
        user_id='user-chat',
        execution_class='interactive',
        created_at=_NOW - timedelta(seconds=5),
    )

    free = 4 - running_background
    listed = await repo.list_claimable(
        now=_NOW,
        limit=free,
        max_active_per_user=5,
        max_running_subagent=2,
        background_age_boost_after_sec=120,
    )

    assert 'chat-new' in listed
    assert len([item for item in listed if item.startswith('bg-')]) <= max(0, 2 - running_background)
