# mypy: disable-error-code="call-arg,unused-ignore"
"""Раздел «Исследования»: загрузка, запуск, отмена, результат и опрос.

Проверки идут без Reflex-рантайма: состояние создаётся внутренним флагом,
контейнер и principal подменяются фейками с записью вызовов.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.research_tasks.dto import ResearchTaskView
from src.domain.research_task import ResearchTaskStatus
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.i18n import resolve
from src.ui_reflex.workspace import research_state as research_state_module
from src.ui_reflex.workspace.research_state import ResearchTasksState
from src.ui_reflex.workspace.sections.research import (
    RESEARCH_QUESTION_MAX_CHARS,
    RESEARCH_TITLE_MAX_CHARS,
    load_research,
    load_result,
)
from src.ui_reflex.workspace.state import WorkspaceState

_USER = 'usr_research_owner'
_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _state() -> ResearchTasksState:
    """Свежее состояние исследований."""
    return ResearchTasksState(_reflex_internal_init=True, init_substates=False)  # type: ignore[call-arg]


def _task(
    task_id: str = 'research_1',
    *,
    status: ResearchTaskStatus = ResearchTaskStatus.QUEUED,
    error_code: str = '',
    title: str = 'Рынок облачных сервисов',
    question: str = 'Какие навыки чаще всего требуют в проектах?',
) -> ResearchTaskView:
    """Карточка задачи в форме прикладного DTO."""
    return ResearchTaskView(
        research_task_id=task_id,
        title=title,
        question=question,
        status=status,
        error_code=error_code,
        created_at=_NOW,
        updated_at=_NOW,
    )


class _Recorder:
    """Фейковый сценарий или запрос: запоминает аргументы и умеет падать."""

    def __init__(self, value: Any = None, *, failure: Exception | None = None) -> None:
        self._value = value
        self._failure = failure
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self._failure is not None:
            raise self._failure
        return self._value


class _Principal:
    """Подтверждённый principal для event-обработчиков состояния."""

    def __init__(self, user_id: str, *, locale: str = 'ru', gate: asyncio.Event | None = None) -> None:
        self._user_id = user_id
        self.locale = locale
        self._gate = gate
        self.started = asyncio.Event()

    async def ensure_valid(self) -> str:
        self.started.set()
        if self._gate is not None:
            await self._gate.wait()
        return self._user_id


def _install_principal(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: str = _USER,
    locale: str = 'ru',
    workspace: Any = None,
    gate: asyncio.Event | None = None,
) -> _Principal:
    """Подменить `get_state`: principal и, при необходимости, раздел workspace."""
    principal = _Principal(user_id, locale=locale, gate=gate)

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is PrincipalState:
            return principal
        if cls is WorkspaceState and workspace is not None:
            return workspace
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(ResearchTasksState, 'get_state', _get_state)
    return principal


def _install_container(monkeypatch: pytest.MonkeyPatch, container: Any) -> None:
    monkeypatch.setattr(research_state_module, 'get_app_container', lambda: container)


def _forbid_container(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> Any:
        raise AssertionError('без principal или в чужом разделе контейнер не читается')

    monkeypatch.setattr(research_state_module, 'get_app_container', _boom)


def _container(
    *,
    tasks: tuple[ResearchTaskView, ...] = (),
    start: Any = None,
    cancel: Any = None,
    get: Any = None,
    result: Any = None,
    reconcile: Any = None,
    list_failure: Exception | None = None,
) -> Any:
    """Контейнер с прикладной поверхностью исследовательских задач."""
    return SimpleNamespace(
        reconcile_user_research_tasks_use_case=reconcile or _Recorder(0),
        list_research_tasks_query=_Recorder(tasks, failure=list_failure),
        start_research_task_use_case=start or _Recorder(_task()),
        cancel_research_task_use_case=cancel or _Recorder(_task(status=ResearchTaskStatus.CANCELLED)),
        get_research_task_query=get or _Recorder(_task()),
        get_research_task_result_query=result or _Recorder('Итог исследования'),
    )


async def _drain(result: Any) -> list[Any]:
    """Выполнить handler (обычный/async/генератор) до конца."""
    if inspect.isasyncgen(result):
        return [event async for event in result]
    if inspect.isawaitable(result):
        return [await result]
    return [result]


def test_research_state_reset_content_clears_identity_fields() -> None:
    """Смена/утрата principal не оставляет чужие задачи, форму и результат."""
    # Arrange
    state = _state()
    state.research_tasks = [{'research_task_id': 'research_1'}]
    state.research_loading = True
    state.research_load_failed = True
    state.research_submitting = True
    state.research_action_id = 'research_1'
    state.research_title = 'Задача'
    state.research_question = 'Вопрос'
    state.research_notice = 'старое'
    state.research_notice_kind = 'error'
    state.result_open = True
    state.result_task_id = 'research_1'
    state.result_title = 'Задача'
    state.result_question = 'Вопрос'
    state.result_text = 'Ответ'
    state.result_loading = True
    state.result_error = 'ошибка'

    # Act
    state.reset_content()

    # Assert
    assert state.research_tasks == []
    assert state.research_loading is False
    assert state.research_load_failed is False
    assert state.research_submitting is False
    assert state.research_action_id == ''
    assert state.research_title == ''
    assert state.research_question == ''
    assert state.research_notice == ''
    assert state.research_notice_kind == 'info'
    assert state.result_open is False
    assert state.result_task_id == ''
    assert state.result_title == ''
    assert state.result_question == ''
    assert state.result_text == ''
    assert state.result_loading is False
    assert state.result_error == ''


def test_research_state_clear_notice_preserves_list_and_result() -> None:
    """Уход из раздела сбрасывает только сообщение."""
    # Arrange
    state = _state()
    state.research_tasks = [{'research_task_id': 'research_1'}]
    state.research_notice = 'ошибка'
    state.research_notice_kind = 'error'
    state.result_text = 'Ответ'

    # Act
    state.clear_notice()

    # Assert
    assert state.research_tasks == [{'research_task_id': 'research_1'}]
    assert state.research_notice == ''
    assert state.research_notice_kind == 'info'
    assert state.result_text == 'Ответ'


async def test_load_research_maps_statuses_reasons_times_and_actions() -> None:
    """Карточка получает локализованные статус, причину, время и доступные действия."""
    # Arrange
    long_question = 'Вопрос ' * 100
    tasks = (
        _task('q', status=ResearchTaskStatus.QUEUED, question=long_question),
        _task('r', status=ResearchTaskStatus.RUNNING),
        _task('c', status=ResearchTaskStatus.COMPLETED),
        _task('d', status=ResearchTaskStatus.DEGRADED, error_code='degraded'),
        _task('f', status=ResearchTaskStatus.FAILED, error_code='run_lost'),
        _task('x', status=ResearchTaskStatus.CANCELLED, error_code='cancelled'),
    )
    state = _state()
    state.locale = 'ru'
    reconcile = _Recorder(0)
    container = _container(tasks=tasks, reconcile=reconcile)

    # Act
    await load_research(state, container, user_id=_USER)

    # Assert
    assert reconcile.calls == [{'user_id': _USER}]
    assert container.list_research_tasks_query.calls == [{'user_id': _USER, 'limit': 50}]
    rows = {row['research_task_id']: row for row in state.research_tasks}
    assert rows['q']['status_label'] == 'в очереди'
    assert rows['q']['can_cancel'] == 'true'
    assert rows['q']['can_open_result'] == 'false'
    assert rows['q']['question'] == long_question
    assert rows['q']['question_excerpt'].endswith('…')
    assert len(rows['q']['question_excerpt']) < len(long_question)
    assert rows['q']['created_at'] == '16.12 12:00'
    assert rows['q']['created_at_iso'] == '2026-12-16T12:00:00+00:00'
    assert rows['r']['status_tone'] == 'accent'
    assert rows['c']['status_label'] == 'готово'
    assert rows['c']['status_tone'] == 'success'
    assert rows['c']['can_open_result'] == 'true'
    assert rows['c']['can_cancel'] == 'false'
    assert rows['d']['status_label'] == 'с ограничениями'
    assert rows['d']['error_label'] == 'Задача завершилась частично: результат может быть неполным.'
    assert rows['f']['status_label'] == 'ошибка'
    assert rows['f']['error_label'] == 'Запуск задачи потерян: результат недоступен.'
    assert rows['x']['status_label'] == 'отменено'
    assert rows['x']['cancel_aria'] == 'Отменить исследование: Рынок облачных сервисов'
    assert state.research_loading is False
    assert state.research_load_failed is False


async def test_load_research_failure_reports_localized_error() -> None:
    """Сбой списка не роняет раздел: пустое состояние ошибки и notice."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    container = _container(tasks=(_task(),), list_failure=RuntimeError('db down'))

    # Act
    await load_research(state, container, user_id=_USER)

    # Assert
    assert state.research_tasks == []
    assert state.research_loading is False
    assert state.research_load_failed is True
    assert state.research_notice == 'Не удалось загрузить исследования.'
    assert state.research_notice_kind == 'error'


async def test_load_research_quiet_failure_keeps_current_list_and_notice() -> None:
    """Тихий опрос при сбое не стирает показанные карточки и сообщение действия."""
    # Arrange
    state = _state()
    state.research_tasks = [{'research_task_id': 'existing'}]
    state.research_notice = 'Исследование запущено: результат появится в карточке.'
    state.research_notice_kind = 'success'
    container = _container(list_failure=RuntimeError('db down'))

    # Act
    await load_research(state, container, user_id=_USER, quiet=True)

    # Assert
    assert state.research_tasks == [{'research_task_id': 'existing'}]
    assert state.research_notice_kind == 'success'
    assert state.research_load_failed is False
    assert state.research_loading is False


async def test_load_research_clears_previous_load_error_after_recovery() -> None:
    """Успешное перечитывание убирает сообщение прошлой ошибки загрузки."""
    # Arrange
    state = _state()
    await load_research(state, _container(list_failure=RuntimeError('down')), user_id=_USER)
    assert state.research_notice_kind == 'error'

    # Act
    await load_research(state, _container(tasks=(_task(),)), user_id=_USER)

    # Assert
    assert state.research_load_failed is False
    assert state.research_notice == ''
    assert state.research_notice_kind == 'info'
    assert [row['research_task_id'] for row in state.research_tasks] == ['research_1']


async def test_start_research_requires_title_and_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пустая форма не уходит в сценарий и показывает локализованное требование."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_title = '   '
    state.research_question = 'Вопрос'
    _install_principal(monkeypatch)
    _forbid_container(monkeypatch)

    # Act
    await _drain(state.start_research())

    # Assert
    assert state.research_notice == 'Заполните название и вопрос исследования.'
    assert state.research_notice_kind == 'error'
    assert state.research_submitting is False


@pytest.mark.parametrize(
    ('title', 'question', 'limit'),
    [
        ('x' * (RESEARCH_TITLE_MAX_CHARS + 1), 'Вопрос', RESEARCH_TITLE_MAX_CHARS),
        ('Задача', 'q' * (RESEARCH_QUESTION_MAX_CHARS + 1), RESEARCH_QUESTION_MAX_CHARS),
    ],
)
async def test_start_research_rejects_over_limit_fields(
    monkeypatch: pytest.MonkeyPatch,
    title: str,
    question: str,
    limit: int,
) -> None:
    """Пределы длины проверяются до контейнера и называют лимит в тексте."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_title = title
    state.research_question = question
    _install_principal(monkeypatch)
    _forbid_container(monkeypatch)

    # Act
    await _drain(state.start_research())

    # Assert
    assert str(limit) in state.research_notice
    assert state.research_notice_kind == 'error'


async def test_start_research_uses_server_principal_and_clears_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Форма очищается после успеха, список перечитывается, user_id не берётся из DOM."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_title = '  Задача  '
    state.research_question = '  Вопрос  '
    start = _Recorder(_task())
    container = _container(tasks=(_task(),), start=start)
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act: первый кадр держит блокировку формы до ответа сценария.
    stream = state.start_research({'user_id': 'usr_attacker', 'title': 'Чужое'})
    first = await anext(stream)
    during = state.research_submitting
    rest = [event async for event in stream]

    # Assert
    assert first is None
    assert during is True
    assert rest == []
    assert state.research_submitting is False
    assert start.calls == [{'user_id': _USER, 'title': 'Задача', 'question': 'Вопрос'}]
    assert state.research_title == ''
    assert state.research_question == ''
    assert state.research_notice == 'Исследование запущено: результат появится в карточке.'
    assert state.research_notice_kind == 'success'
    assert container.list_research_tasks_query.calls
    assert [row['research_task_id'] for row in state.research_tasks] == ['research_1']


async def test_start_research_application_error_is_localized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Типизированный отказ сценария показывается по коду, форма остаётся."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_title = 'Задача'
    state.research_question = 'Вопрос'
    start = _Recorder(failure=InvalidCommandError('Команда отклонена.'))
    container = _container(start=start)
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    await _drain(state.start_research())

    # Assert
    assert state.research_title == 'Задача'
    assert state.research_question == 'Вопрос'
    assert state.research_submitting is False
    assert state.research_notice_kind == 'error'
    assert state.research_notice == 'Команда отклонена.'


async def test_start_research_unexpected_error_keeps_screen_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Неожиданный сбой показывает безопасный текст и снимает блокировку."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_title = 'Задача'
    state.research_question = 'Вопрос'
    container = _container(start=_Recorder(failure=RuntimeError('boom')))
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    await _drain(state.start_research())

    # Assert
    assert state.research_submitting is False
    assert state.research_notice_kind == 'error'
    assert state.research_notice == resolve('research.error_start', 'ru')


async def test_cancel_research_frames_call_and_reports_cooperative_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отмена держит блокировку карточки и честно сообщает кооперативный исход."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_tasks = [{'research_task_id': 'research_1'}]
    cancel = _Recorder(_task(status=ResearchTaskStatus.RUNNING))
    container = _container(tasks=(_task(status=ResearchTaskStatus.RUNNING),), cancel=cancel)
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    stream = state.cancel_research(' research_1 ')
    first = await anext(stream)
    during = state.research_action_id
    rest = [event async for event in stream]

    # Assert
    assert first is None
    assert during == 'research_1'
    assert rest == []
    assert state.research_action_id == ''
    assert cancel.calls == [{'user_id': _USER, 'research_task_id': 'research_1'}]
    assert state.research_notice == 'Отмена запрошена: задача остановится после текущего шага.'
    assert state.research_notice_kind == 'success'


async def test_cancel_research_failure_keeps_card_and_reports_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отказ отмены показывает локализованную причину и снимает блокировку."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    container = _container(cancel=_Recorder(failure=NotFoundError('нет задачи')))
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    await _drain(state.cancel_research('research_1'))

    # Assert
    assert state.research_action_id == ''
    assert state.research_notice_kind == 'error'
    assert state.research_notice == 'Запись не найдена.'


async def test_cancel_research_guard_blocks_overlapping_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пока отменяется другая карточка, повторный клик не запускает второй сценарий."""
    # Arrange
    state = _state()
    state.research_action_id = 'research_other'
    _install_principal(monkeypatch)
    _forbid_container(monkeypatch)

    # Act
    await _drain(state.cancel_research('research_1'))

    # Assert
    assert state.research_action_id == 'research_other'


async def test_two_rapid_start_calls_create_only_one_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторный запуск во время ожидания principal не создаёт вторую задачу."""
    # Arrange: первый вызов замирает на проверке сессии уже с замком submitting.
    gate = asyncio.Event()
    principal = _install_principal(monkeypatch, gate=gate)
    start = _Recorder(_task())
    container = _container(tasks=(_task(),), start=start)
    _install_container(monkeypatch, container)
    state = _state()
    state.research_title = 'Задача'
    state.research_question = 'Вопрос'
    stream = state.start_research()
    first = asyncio.create_task(anext(stream))

    # Act: второй клик приходит до освобождения первого.
    await asyncio.wait_for(principal.started.wait(), timeout=1)
    assert state.research_submitting is True
    await _drain(state.start_research())
    assert start.calls == []
    gate.set()
    assert await first is None
    rest = [event async for event in stream]

    # Assert: сценарий запущен один раз, замок снят.
    assert rest == []
    assert start.calls == [{'user_id': _USER, 'title': 'Задача', 'question': 'Вопрос'}]
    assert state.research_submitting is False


async def test_two_rapid_cancel_calls_cancel_task_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторная отмена во время ожидания principal не вызывает сценарий дважды."""
    # Arrange
    gate = asyncio.Event()
    principal = _install_principal(monkeypatch, gate=gate)
    cancel = _Recorder(_task(status=ResearchTaskStatus.CANCELLED))
    container = _container(cancel=cancel)
    _install_container(monkeypatch, container)
    state = _state()
    stream = state.cancel_research('research_1')
    first = asyncio.create_task(anext(stream))

    # Act
    await asyncio.wait_for(principal.started.wait(), timeout=1)
    assert state.research_action_id == 'research_1'
    await _drain(state.cancel_research('research_1'))
    assert cancel.calls == []
    gate.set()
    assert await first is None
    rest = [event async for event in stream]

    # Assert
    assert rest == []
    assert cancel.calls == [{'user_id': _USER, 'research_task_id': 'research_1'}]
    assert state.research_action_id == ''


async def test_research_locks_clear_when_principal_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ранний выход без сессии не оставляет submitting/action_id занятыми."""
    # Arrange
    state = _state()
    state.research_title = 'Задача'
    state.research_question = 'Вопрос'
    _install_principal(monkeypatch, user_id='')
    _forbid_container(monkeypatch)

    # Act
    await _drain(state.start_research())
    await _drain(state.cancel_research('research_1'))

    # Assert
    assert state.research_submitting is False
    assert state.research_action_id == ''
    assert state.research_notice == ''


async def test_open_result_loads_read_only_text_for_listed_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Результат читается запросами владельца и показывается в диалоге."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_tasks = [
        {'research_task_id': 'research_1', 'title': 'Старый заголовок', 'question': 'Старый вопрос'}
    ]
    reconcile = _Recorder(0)
    get = _Recorder(_task(title='Новый заголовок', question='Новый вопрос'))
    result = _Recorder('  Итог исследования  ')
    container = _container(reconcile=reconcile, get=get, result=result)
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    stream = state.open_result(' research_1 ')
    first = await anext(stream)
    during = (state.result_open, state.result_task_id, state.result_loading)
    during_question = state.result_question
    rest = [event async for event in stream]

    # Assert
    assert first is None
    assert during == (True, 'research_1', True)
    assert during_question == 'Старый вопрос'
    assert rest == []
    assert state.result_open is True
    assert state.result_loading is False
    assert state.result_title == 'Новый заголовок'
    assert state.result_question == 'Новый вопрос'
    assert state.result_text == 'Итог исследования'
    assert state.result_error == ''
    assert reconcile.calls == [{'user_id': _USER}]
    assert get.calls == [{'user_id': _USER, 'research_task_id': 'research_1'}]
    assert result.calls == [{'user_id': _USER, 'research_task_id': 'research_1'}]


async def test_open_result_handles_missing_text_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Пустой ответ и отказ запроса объясняются внутри открытого диалога."""
    # Arrange: пустой результат.
    state = _state()
    state.locale = 'ru'
    state.research_tasks = [{'research_task_id': 'research_1', 'title': 'Задача'}]
    _install_principal(monkeypatch)
    _install_container(monkeypatch, _container(result=_Recorder(None)))

    # Act: пустой текст.
    await _drain(state.open_result('research_1'))

    # Assert: текст не подменяется пустым диалогом.
    assert state.result_open is True
    assert state.result_text == ''
    assert state.result_error == resolve('research.result_missing', 'ru')
    assert state.result_loading is False

    # Act: ошибка запроса.
    _install_container(monkeypatch, _container(result=_Recorder(failure=RuntimeError('db down'))))
    await _drain(state.open_result('research_1'))

    # Assert: диалог остаётся открытым с безопасной причиной.
    assert state.result_open is True
    assert state.result_error == resolve('research.error_result', 'ru')


async def test_open_result_does_not_open_unknown_or_foreign_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Идентификатор вне списка владельца не открывает диалог и не читает контейнер."""
    # Arrange
    state = _state()
    state.locale = 'ru'
    state.research_tasks = [{'research_task_id': 'research_1', 'title': 'Задача'}]
    _install_principal(monkeypatch)
    _forbid_container(monkeypatch)

    # Act
    await _drain(state.open_result('research_foreign'))

    # Assert
    assert state.result_open is False
    assert state.result_text == ''
    assert state.research_notice == 'Задача исследования не найдена.'
    assert state.research_notice_kind == 'error'


async def test_stale_result_does_not_overwrite_closed_dialog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Запоздавший ответ закрытого диалога не возвращает текст и заголовок."""
    # Arrange: диалог закрыли, пока запрос ещё не завершился.
    state = _state()
    state.locale = 'ru'
    state.result_open = True
    state.result_task_id = 'research_1'
    state.result_title = 'Задача'
    state.result_loading = True
    state.close_result()
    container = _container(get=_Recorder(_task()), result=_Recorder('Поздний ответ'))

    # Act
    await load_result(state, container, user_id=_USER, research_task_id='research_1')

    # Assert
    assert state.result_open is False
    assert state.result_task_id == ''
    assert state.result_title == ''
    assert state.result_text == ''
    assert state.result_error == ''


def test_close_result_clears_dialog_fields() -> None:
    """Закрытие диалога сбрасывает заголовок, текст и ошибку."""
    # Arrange
    state = _state()
    state.result_open = True
    state.result_task_id = 'research_1'
    state.result_title = 'Задача'
    state.result_question = 'Вопрос'
    state.result_text = 'Ответ'
    state.result_loading = True
    state.result_error = 'ошибка'

    # Act
    state.close_result()

    # Assert
    assert state.result_open is False
    assert state.result_task_id == ''
    assert state.result_title == ''
    assert state.result_question == ''
    assert state.result_text == ''
    assert state.result_loading is False
    assert state.result_error == ''


def test_set_result_open_closes_dialog_when_radix_reports_false() -> None:
    """Escape или клик вне окна закрывают диалог через bool-событие Radix."""
    # Arrange
    state = _state()
    state.result_open = True
    state.result_task_id = 'research_1'
    state.result_question = 'Вопрос'
    state.result_text = 'Ответ'

    # Act
    state.set_result_open(False)

    # Assert
    assert state.result_open is False
    assert state.result_task_id == ''
    assert state.result_question == ''
    assert state.result_text == ''


async def test_poll_research_skips_outside_section_and_while_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Опрос не читает задачи на другом разделе и во время действия."""
    # Arrange: другой раздел.
    state = _state()
    _install_principal(monkeypatch, workspace=SimpleNamespace(section='memory'))
    _forbid_container(monkeypatch)

    # Act / Assert: чужой раздел.
    await _drain(state.poll_research())
    assert state.research_tasks == []

    # Arrange: раздел тот же, но идёт отправка.
    state.research_submitting = True
    _install_principal(monkeypatch, workspace=SimpleNamespace(section='research'))
    await _drain(state.poll_research())
    assert state.research_tasks == []


async def test_poll_research_reloads_inside_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """На открытом разделе «Исследования» таймер перечитывает карточки."""
    # Arrange
    state = _state()
    _install_principal(monkeypatch, workspace=SimpleNamespace(section='research'))
    _install_container(monkeypatch, _container(tasks=(_task(),)))

    # Act
    await _drain(state.poll_research())

    # Assert
    assert [row['research_task_id'] for row in state.research_tasks] == ['research_1']


async def test_action_error_survives_refresh_after_previous_load_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отказ запуска не стирается успешным перечитыванием после старой ошибки списка."""
    # Arrange: прошлая загрузка оставила флаг ошибки.
    state = _state()
    state.locale = 'ru'
    state.research_load_failed = True
    state.research_title = 'Задача'
    state.research_question = 'Вопрос'
    container = _container(
        tasks=(_task(),),
        start=_Recorder(failure=RuntimeError('boom')),
    )
    _install_principal(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    await _drain(state.start_research())

    # Assert: сообщение действия важнее сброса прошлой ошибки загрузки.
    assert state.research_load_failed is False
    assert state.research_notice_kind == 'error'
    assert state.research_notice == resolve('research.error_start', 'ru')
    assert [row['research_task_id'] for row in state.research_tasks] == ['research_1']


async def test_departed_research_section_clears_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Уход из раздела гасит локальное сообщение, но не чужие разделы."""
    # Arrange
    research = _state()
    research.research_notice = 'Не удалось запустить исследование.'
    research.research_notice_kind = 'error'
    research.research_tasks = [{'research_task_id': 'research_1'}]
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is ResearchTasksState:
            return research
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    # Act
    await workspace._clear_departed_section_notice('research')

    # Assert
    assert research.research_notice == ''
    assert research.research_notice_kind == 'info'
    assert research.research_tasks == [{'research_task_id': 'research_1'}]


async def test_workspace_research_section_loads_and_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Workspace загружает раздел по маршруту и сбрасывает его при смене principal."""
    # Arrange
    research = _state()
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    workspace.section = 'research'
    workspace.locale = 'en'
    container = _container(tasks=(_task(status=ResearchTaskStatus.QUEUED),))

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is ResearchTasksState:
            return research
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    # Act: загрузка раздела.
    await workspace._load_section(container, user_id=_USER)  # type: ignore[arg-type]

    # Assert: язык и карточки пришли в состояние раздела.
    assert research.locale == 'en'
    assert research.research_tasks[0]['status_label'] == 'queued'
    assert research.research_tasks[0]['research_task_id'] == 'research_1'

    # Act: публичный сброс lifecycle.
    research.research_notice = 'старое'
    await workspace.reset_research_state()

    # Assert: персональные данные раздела очищены.
    assert research.research_tasks == []
    assert research.research_notice == ''
    assert research.research_title == ''


async def test_workspace_route_restores_research_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прямой переход на `/research` выставляет раздел без редиректа."""
    # Arrange
    from reflex.istate.data import RouterData  # noqa: PLC0415 - нужен только этому сценарию

    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.router = RouterData.from_router_data({'pathname': '/research', 'query': {}})

    async def _load_impl(_self: Any) -> None:
        _self.user_id = _USER

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)

    # Act
    events = [event async for event in state.on_load_route()]

    # Assert
    assert all(event is None for event in events)
    assert state.section == 'research'


def test_research_handlers_do_not_accept_user_id() -> None:
    """Обработчики не принимают user_id из DOM: владелец только из сессии."""
    for handler in ('start_research', 'cancel_research', 'open_result', 'close_result', 'set_result_open'):
        event = getattr(ResearchTasksState, handler)
        params = inspect.signature(event.fn).parameters
        assert 'user_id' not in params, handler
