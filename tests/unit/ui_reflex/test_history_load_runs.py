"""История workspace: число запросов и устойчивость загрузки запусков."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.ui_reflex.workspace.sections.history import load_runs

_USER = 'usr_history'
_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class _Query:
    """Запрос с записью вызовов и управляемым результатом или ошибкой."""

    def __init__(self, value: Any = None, *, error: Exception | None = None) -> None:
        self._value = value
        self._error = error
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._value


def _run(run_id: str = 'run-1', status: RunStatus = RunStatus.COMPLETED) -> RunRecord:
    return RunRecord(
        run_id=run_id,
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _view(*, conversations: list[dict[str, str]] | None = None) -> Any:
    return cast(
        'Any',
        SimpleNamespace(
            runs=None,
            runs_limit=50,
            conversations=conversations or [],
            conversations_limit=50,
            locale='ru',
        ),
    )


def _notify(*_: str) -> None:
    return None


class _PlanQuery:
    """Запрос резюм-планов: записывает пакетные и одиночные вызовы."""

    def __init__(self, value: Any = None, *, error: Exception | None = None) -> None:
        self._value = value
        self._error = error
        self.batch_calls: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._value

    async def execute_many(self, **kwargs: Any) -> Any:
        self.batch_calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._value


async def test_load_runs_with_empty_history_skips_plans_and_titles() -> None:
    """Пустая история не делает лишних запросов планов и заголовков."""
    # Arrange
    runs_query = _Query(())
    conversations_query = _Query(())
    plan_query = _PlanQuery({})
    container = cast(
        'Any',
        SimpleNamespace(
            list_runs_query=runs_query,
            list_conversations_query=conversations_query,
            get_run_resume_plan_query=plan_query,
        ),
    )
    view = _view()

    # Act
    await load_runs(view, container, user_id=_USER, notify=_notify)

    # Assert
    assert view.runs == []
    assert len(runs_query.calls) == 1
    assert conversations_query.calls == []
    assert plan_query.batch_calls == []
    assert plan_query.calls == []


async def test_load_runs_uses_preloaded_titles_and_marks_resume() -> None:
    """Заголовки из уже загруженных разговоров не читаются второй раз."""
    # Arrange
    awaiting = _run('run-wait', RunStatus.AWAITING_DECISION)
    conversations_query = _Query(())
    plan_query = _PlanQuery({'run-wait': SimpleNamespace(resume_decisions=('d1',))})
    container = cast(
        'Any',
        SimpleNamespace(
            list_runs_query=_Query((awaiting,)),
            list_conversations_query=conversations_query,
            get_run_resume_plan_query=plan_query,
        ),
    )
    view = _view(conversations=[{'conversation_id': 'conv-1', 'title': 'Разбор задачи'}])

    # Act
    await load_runs(view, container, user_id=_USER, notify=_notify)

    # Assert
    assert view.runs[0]['needs_resume'] == '1'
    assert view.runs[0]['conversation_title'] == 'Разбор задачи'
    assert conversations_query.calls == []
    assert plan_query.batch_calls == [{'run_ids': ['run-wait'], 'actor_user_id': _USER}]
    assert plan_query.calls == []


async def test_load_runs_batches_resume_plans_for_all_awaiting_runs() -> None:
    """Несколько awaiting-запусков дают один пакетный запрос, а не N вызовов."""
    # Arrange
    awaiting = tuple(_run(f'run-wait-{index}', RunStatus.AWAITING_DECISION) for index in range(4))
    plan_query = _PlanQuery({'run-wait-0': SimpleNamespace(), 'run-wait-3': SimpleNamespace()})
    container = cast(
        'Any',
        SimpleNamespace(
            list_runs_query=_Query(awaiting),
            list_conversations_query=_Query(()),
            get_run_resume_plan_query=plan_query,
        ),
    )
    view = _view(conversations=[{'conversation_id': 'conv-1', 'title': 'Разбор'}])

    # Act
    await load_runs(view, container, user_id=_USER, notify=_notify)

    # Assert: один вызов на весь список, флаг только у планов из результата.
    assert plan_query.batch_calls == [
        {'run_ids': ['run-wait-0', 'run-wait-1', 'run-wait-2', 'run-wait-3'], 'actor_user_id': _USER},
    ]
    assert plan_query.calls == []
    assert {item['run_id']: item['needs_resume'] for item in view.runs} == {
        'run-wait-0': '1',
        'run-wait-1': '0',
        'run-wait-2': '0',
        'run-wait-3': '1',
    }


async def test_load_runs_batch_plan_failure_keeps_runs_without_resume() -> None:
    """Сбой пакетного плана не стирает историю и снимает флаг resume."""
    # Arrange
    awaiting = _run('run-wait', RunStatus.AWAITING_DECISION)
    plan_query = _PlanQuery(error=RuntimeError('plans down'))
    container = cast(
        'Any',
        SimpleNamespace(
            list_runs_query=_Query((awaiting,)),
            list_conversations_query=_Query(()),
            get_run_resume_plan_query=plan_query,
        ),
    )
    view = _view(conversations=[{'conversation_id': 'conv-1', 'title': 'Разбор'}])

    # Act
    await load_runs(view, container, user_id=_USER, notify=_notify)

    # Assert
    assert len(view.runs) == 1
    assert view.runs[0]['needs_resume'] == '0'
    assert len(plan_query.batch_calls) == 1


async def test_load_runs_title_fallback_failure_keeps_runs() -> None:
    """Сбой запасного чтения заголовков не стирает уже полученные запуски."""
    # Arrange
    container = cast(
        'Any',
        SimpleNamespace(
            list_runs_query=_Query((_run(),)),
            list_conversations_query=_Query(error=RuntimeError('conversations down')),
            get_run_resume_plan_query=_PlanQuery({}),
        ),
    )
    view = _view()

    # Act
    await load_runs(view, container, user_id=_USER, notify=_notify)

    # Assert
    assert len(view.runs) == 1
    assert view.runs[0]['run_id'] == 'run-1'
    assert view.runs[0]['conversation_title'] == ''
