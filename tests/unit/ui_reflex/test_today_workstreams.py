"""Карточки фоновой работы не раскрывают скрытый разговор или текст запроса."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.events import RunStatus
from src.application.research_tasks.dto import ResearchOverview
from src.application.research_tasks.queries import ListResearchTasksQuery
from src.domain.research_task import ResearchTaskStatus
from src.ui_reflex.workspace.sections import research


def _task(title: str, status: str) -> SimpleNamespace:
    return SimpleNamespace(title=title, status=status, question='private question', conversation_id='hidden')


@pytest.mark.asyncio
async def test_today_prioritizes_active_research_without_exposing_private_fields() -> None:
    tasks = [_task(f'Done {i}', 'completed') for i in range(6)]
    tasks.extend([_task('Running', 'running'), _task('Queued', 'queued')])
    query = AsyncMock(return_value=tasks)
    container = Mock(list_research_tasks_query=SimpleNamespace(overview=query))

    rows = await research.today_research(container, user_id='owner', locale='ru')

    query.assert_awaited_once_with(user_id='owner', limit=research.RESEARCH_LIST_LIMIT)
    assert rows is not None
    assert [row['title'] for row in rows] == ['Running', 'Queued', 'Done 0', 'Done 1', 'Done 2']
    assert all(set(row) == {'title', 'status_label', 'status_tone'} for row in rows)
    assert [item['status_tone'] for item in rows[:3]] == ['accent', 'neutral', 'success']


@pytest.mark.asyncio
async def test_today_distinguishes_unavailable_and_empty_research() -> None:
    query = AsyncMock(side_effect=[RuntimeError('offline'), (), [_task('Partial', 'degraded')]])
    container = Mock(list_research_tasks_query=SimpleNamespace(overview=query))
    assert await research.today_research(container, user_id='owner', locale='en') is None
    assert await research.today_research(container, user_id='owner', locale='en') == []
    rows = await research.today_research(container, user_id='owner', locale='en')
    assert rows
    assert rows[0]['status_tone'] == 'warning'


@pytest.mark.asyncio
async def test_overview_reconciles_running_without_writing_unattached_tasks() -> None:
    queued = ResearchTaskStatus.QUEUED
    tasks = Mock(
        list_overview=AsyncMock(
            return_value=(
                ResearchOverview('Linked', queued, RunStatus.RUNNING),
                ResearchOverview('In flight', queued),
                ResearchOverview('Interrupted', queued, RunStatus.INTERRUPTED),
                ResearchOverview('Terminal', ResearchTaskStatus.CANCELLED, RunStatus.COMPLETED),
            )
        )
    )
    rows = await ListResearchTasksQuery(tasks=tasks).overview(user_id='owner')
    assert [row.status for row in rows] == [
        ResearchTaskStatus.RUNNING,
        queued,
        ResearchTaskStatus.FAILED,
        ResearchTaskStatus.CANCELLED,
    ]
    tasks.save.assert_not_called()
