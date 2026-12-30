"""Плоская лента чата: сообщения и группы шагов в порядке чтения.

Проверяется только проекция (без Reflex): шаги запуска стоят перед ответом
своего запуска, не смешиваются между ходами и не дублируются.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.application.events import EventKind, RunStatus
from src.ui_reflex.projection import ChatView, activity_group_from_events


def _start(call_id: str = 'c1', tool: str = 'search_memory') -> dict[str, object]:
    """Payload начала вызова инструмента."""
    return {'call_id': call_id, 'tool': tool, 'scope': 'root', 'attempt': 1, 'affects': 'memory'}


def _result(call_id: str = 'c1', tool: str = 'search_memory', *, duration_ms: int = 400) -> dict[str, object]:
    """Payload успешного завершения вызова."""
    return {
        'call_id': call_id,
        'tool': tool,
        'scope': 'root',
        'attempt': 1,
        'outcome': 'ok',
        'duration_ms': duration_ms,
        'error_code': '',
        'retry': 'none',
        'affects': 'memory',
    }


def _answer(view: ChatView, text: str, *, seq: int) -> None:
    """Дописать ответ ассистента дельтой (как в живом потоке)."""
    view.apply(seq=seq, kind=EventKind.MESSAGE_DELTA, payload={'text': text})


def test_steps_go_before_answer_of_same_run() -> None:
    """Шаги читаются до вывода: пользователь → шаги → ответ."""
    view = ChatView()
    view.start_turn('что в памяти?', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result())
    _answer(view, 'Нашёл две записи.', seq=2)

    kinds = [item['kind'] for item in view.timeline]

    assert kinds == ['message', 'steps', 'message']
    assert view.timeline[0]['role'] == 'user'
    assert view.timeline[0]['text'] == 'что в памяти?'
    assert view.timeline[2]['role'] == 'assistant'
    assert view.timeline[2]['text'] == 'Нашёл две записи.'


def test_steps_item_carries_run_summary_and_severity() -> None:
    """Группа адресуется запуском: id, сводка и новые поля раскрытия из проекции."""
    view = ChatView()
    view.start_turn('что в памяти?', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result(duration_ms=4200))

    steps = next(item for item in view.timeline if item['kind'] == 'steps')

    assert steps['run_id'] == 'run-1'
    assert steps['severity'] == 'ok'
    assert steps['summary'] == view.activity_summary == 'Поиск в памяти'
    assert steps['summary_short'] == view.activity_summary_short == 'Поиск в памяти'
    assert '4,2' not in steps['summary']
    assert steps['single'] == '1'
    assert steps['summary_kind'] == 'memory'
    assert steps['has_details'] == '1'
    assert steps['sample_label'] == ''
    assert steps['problems_note'] == ''


def test_steps_stay_last_until_the_answer_starts() -> None:
    """Пока ответа нет, группа замыкает ленту, а не висит отдельной панелью."""
    view = ChatView()
    view.start_turn('что в памяти?', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())

    kinds = [item['kind'] for item in view.timeline]

    assert kinds == ['message', 'steps']
    assert view.timeline[0]['role'] == 'user'


def test_answer_without_tools_has_no_steps_item_or_live() -> None:
    """Ответ без проверок не получает ни группы шагов, ни живой заглушки."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    _answer(view, 'Привет!', seq=0)

    kinds = [item['kind'] for item in view.timeline]
    assert kinds == ['message', 'message']
    assert 'steps' not in kinds
    assert 'live' not in kinds
    assert view.has_activity is False


def test_two_runs_keep_each_group_next_to_its_answer() -> None:
    """Второй ход не стирает шаги первого: у каждого хода своя группа."""
    view = ChatView()
    view.start_turn('первый', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1'))
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c1'))
    _answer(view, 'Ответ на первый.', seq=2)

    view.start_turn('второй', run_id='run-2')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c2', 'fetch_public_document'))
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c2', 'fetch_public_document'))
    _answer(view, 'Ответ на второй.', seq=2)

    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'steps', 'message', 'message', 'steps', 'message']
    assert [item['run_id'] for item in timeline] == ['run-1', 'run-1', 'run-1', 'run-2', 'run-2', 'run-2']
    groups = [item for item in timeline if item['kind'] == 'steps']
    assert [item['run_id'] for item in groups] == ['run-1', 'run-2']
    # Строки завершённого хода хранятся отдельно, а текущий ход — в `activity`.
    assert view.group_rows()['run-1'][0]['row_id'] == 'c1'
    assert view.activity[0]['row_id'] == 'c2'
    assert [item['active'] for item in groups] == ['0', '1']


def test_cancelled_answer_keeps_its_steps_group() -> None:
    """Отмена очищает активный запуск, но группа и исход остаются при своём ответе."""
    view = ChatView()
    view.start_turn('долго', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'fetch_public_document'))
    _answer(view, 'Начало ответа.', seq=1)
    view.apply(seq=2, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})
    # `ChatState.cancel_run` обнуляет активный запуск, строки действий остаются.
    view.run_id = ''

    timeline = view.timeline

    assert [item['kind'] for item in timeline] == ['message', 'steps', 'message', 'status']
    assert timeline[1]['run_id'] == 'run-1'
    assert timeline[1]['severity'] == 'unknown'
    status = timeline[-1]
    assert status['run_id'] == 'run-1'
    assert status['status'] == RunStatus.CANCELLED.value
    assert status['label'] == 'Остановлено'
    assert status['index'] == '1'


def test_cancelled_partial_answer_gets_single_status_after_answer() -> None:
    """Отмена с частичным ответом ставит один status после ответа ассистента."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('долго', run_id='run-1')

    # Act
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Начало ответа.'})
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})

    # Assert
    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'message', 'status']
    statuses = [item for item in timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    status = statuses[0]
    assert status['run_id'] == 'run-1'
    assert status['status'] == 'cancelled'
    assert status['label'] == 'Остановлено'
    assert status['detail'] == ''
    assert status['index'] == '1'
    assert timeline.index(status) == 2


def test_failed_partial_answer_gets_single_status_after_answer() -> None:
    """Ошибка с частичным ответом ставит один status после ответа ассистента."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('упал', run_id='run-1')

    # Act
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Частичный ответ.'})
    view.apply(
        seq=1,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.FAILED.value, 'error': {'code': 'provider_unavailable'}},
    )

    # Assert
    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'message', 'status']
    statuses = [item for item in timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    status = statuses[0]
    assert status['run_id'] == 'run-1'
    assert status['status'] == 'failed'
    assert status['label'] == 'Запуск завершился ошибкой'
    assert status['detail']
    assert status['index'] == '1'


@pytest.mark.parametrize('status', ['cancelled', 'failed', 'interrupted'])
def test_outcome_without_answer_stays_after_user_once(status: str) -> None:
    """Без ответа ассистента исход остаётся сразу после реплики пользователя."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('без ответа', run_id='run-1')

    # Act
    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={'status': status})

    # Assert
    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'status']
    statuses = [item for item in timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    assert statuses[0]['index'] == '0'
    assert statuses[0]['status'] == status


def test_partial_answer_outcome_survives_next_turn_attached_to_its_run() -> None:
    """После нового хода исход прошлого хода остаётся после его ответа."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('первый', run_id='run-1')
    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Частичный ответ.'})
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})

    # Act
    view.start_turn('второй', run_id='run-2')

    # Assert
    kinds = [item['kind'] for item in view.timeline]
    assert kinds == ['message', 'message', 'status', 'message', 'live']
    status = view.timeline[2]
    assert status['run_id'] == 'run-1'
    assert status['index'] == '1'


def test_history_past_turn_with_answer_builds_status_after_last_answer() -> None:
    """История прошлого хода показывает исход после последнего непустого ответа."""
    view = ChatView(
        locale='ru',
        messages=[
            {
                'role': 'user',
                'text': 'первый вопрос',
                'caveat': '',
                'run_id': 'run-1',
                'rating': '0',
                'terminal_status': 'failed',
                'terminal_detail': 'Провайдер недоступен',
            },
            {'role': 'assistant', 'text': 'часть 1', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'assistant', 'text': 'часть 2', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'user', 'text': 'второй вопрос', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
            {'role': 'assistant', 'text': 'полный ответ', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
        ],
    )

    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'message', 'message', 'status', 'message', 'message']
    statuses = [item for item in timeline if item['kind'] == 'status']
    assert len(statuses) == 1
    assert statuses[0]['run_id'] == 'run-1'
    assert statuses[0]['status'] == 'failed'
    assert statuses[0]['detail'] == 'Провайдер недоступен'
    assert statuses[0]['index'] == '2'


def test_history_without_activity_shows_only_messages() -> None:
    """После reload шагов нет: ответ остаётся на месте, пустой группы не появляется."""
    view = ChatView(
        messages=[
            {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'assistant', 'text': 'ответ', 'caveat': 'оговорка', 'run_id': 'run-1', 'rating': '1'},
        ]
    )

    timeline = view.timeline

    assert [item['kind'] for item in timeline] == ['message', 'message']
    assert [item['text'] for item in timeline] == ['вопрос', 'ответ']
    assert timeline[1]['caveat'] == 'оговорка'
    assert timeline[1]['rating'] == '1'


def test_timeline_does_not_duplicate_messages_or_groups() -> None:
    """Каждое сообщение и группа шагов входят в ленту ровно один раз."""
    view = ChatView(
        messages=[
            {'role': 'user', 'text': 'первый', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        ]
    )
    view.start_turn('второй', run_id='run-2')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())
    _answer(view, 'Новый ответ.', seq=1)

    timeline = view.timeline
    messages = [item for item in timeline if item['kind'] == 'message']
    groups = [item for item in timeline if item['kind'] == 'steps']

    assert len(messages) == len(view.messages) == 4
    assert len(groups) == 1
    assert [item['index'] for item in messages] == ['0', '1', '2', '3']
    assert len({item['index'] for item in messages}) == len(messages)


def test_active_answer_is_marked_as_streaming() -> None:
    """Ответ текущего запуска помечен потоковым: сглаживается только его хвост."""
    # Arrange
    view = ChatView()
    view.start_turn('привет', run_id='run-1')

    # Act
    _answer(view, 'Привет', seq=0)

    # Assert
    answer = next(item for item in view.timeline if item.get('role') == 'assistant')
    assert answer['streaming'] == '1'


def test_answer_stops_streaming_after_terminal_status() -> None:
    """Терминал закрывает поток: UI показывает полный текст сразу."""
    # Arrange
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    _answer(view, 'Привет', seq=0)

    # Act
    view.apply(
        seq=1,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.COMPLETED.value, 'final_text': 'Привет!'},
    )

    # Assert
    answer = next(item for item in view.timeline if item['role'] == 'assistant')
    assert answer['text'] == 'Привет!'
    assert answer['streaming'] == ''


def test_history_and_previous_turns_are_not_streaming() -> None:
    """История после reload и прошлые ходы не сглаживаются: дельт для них нет."""
    # Arrange: история без активного запуска.
    view = ChatView(
        messages=[
            {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        ]
    )

    assert [(item['role'], item['streaming']) for item in view.timeline] == [
        ('user', ''),
        ('assistant', ''),
    ]

    # Act: новый ход продолжает историю.
    view.start_turn('второй', run_id='run-2')
    _answer(view, 'Новый ответ', seq=0)

    # Assert: потоковым помечен только ответ нового запуска.
    marks = [(item['role'], item['run_id'], item['streaming']) for item in view.timeline if item['kind'] == 'message']
    assert marks == [
        ('user', 'run-1', ''),
        ('assistant', 'run-1', ''),
        ('user', 'run-2', ''),
        ('assistant', 'run-2', '1'),
    ]


def test_hydrated_reasoning_restores_block_without_empty_steps_group() -> None:
    """После reload рассуждения последнего хода берутся из журнала, пустой группы нет."""
    events = [
        SimpleNamespace(kind=EventKind.REASONING_DELTA, seq=0, payload={'text': 'думаю'}),
        SimpleNamespace(kind=EventKind.MESSAGE_FINAL, seq=1, payload={'text': 'ответ'}),
    ]
    group = activity_group_from_events(events, run_id='run-1')
    view = ChatView(
        messages=[
            {'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        ],
        _archived_groups=[group] if group is not None else [],
    )

    timeline = view.timeline
    answer = next(item for item in timeline if item.get('role') == 'assistant')
    assert group is not None
    assert group['reasoning'] == 'думаю'
    assert [item['kind'] for item in timeline] == ['message', 'message']
    assert answer['reasoning'] == 'думаю'
    assert answer['reasoning_collapsed'] == '1'


def test_steering_resets_partial_answer_before_continuation() -> None:
    """Прерванный ради очереди ответ не склеивается с продолжением."""
    # Arrange: накопленная дельта до остановки.
    view = ChatView(run_id='r1')
    view.apply(seq=0, kind=EventKind.RUN_ACCEPTED, payload={'status': RunStatus.RUNNING.value})
    view.apply(seq=1, kind=EventKind.MESSAGE_DELTA, payload={'text': 'черновик'})

    # Act: worker сообщает о прерывании и продолжает с новым ответом.
    view.apply(
        seq=2,
        kind=EventKind.RUN_STATUS,
        payload={'status': RunStatus.RUNNING.value, 'steering': True},
    )
    view.apply(seq=3, kind=EventKind.MESSAGE_DELTA, payload={'text': 'новый ответ'})

    # Assert
    assert [message['text'] for message in view.messages if message['role'] == 'assistant'] == ['новый ответ']


def test_message_items_carry_outcome_from_user_message_of_same_run() -> None:
    """Терминальный исход из реплики пользователя помечает ответ того же run_id."""
    view = ChatView(
        messages=[
            {
                'role': 'user',
                'text': 'вопрос',
                'caveat': '',
                'run_id': 'run-1',
                'rating': '0',
                'terminal_status': 'failed',
            },
            {'role': 'assistant', 'text': 'частичный', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
            {'role': 'user', 'text': 'второй', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
            {'role': 'assistant', 'text': 'ответ', 'caveat': '', 'run_id': 'run-2', 'rating': '0'},
        ]
    )

    messages = [item for item in view.timeline if item['kind'] == 'message']

    assert [item['outcome'] for item in messages] == ['failed', 'failed', '', '']


def test_running_without_activity_shows_single_live_after_user_message() -> None:
    """Пока шагов нет, живая сводка стоит под репликой пользователя."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('подожди', run_id='run-1')
    view.apply(seq=0, kind=EventKind.RUN_STATUS, payload={'status': RunStatus.RUNNING.value})
    assert view.activity_summary == ''

    # Act
    timeline = view.timeline

    # Assert
    assert [item['kind'] for item in timeline] == ['message', 'live']
    assert timeline[1] == {
        'kind': 'live',
        'run_id': 'run-1',
        'summary': 'Обрабатываю запрос…',
        'summary_short': 'Обрабатываю…',
        'severity': 'running',
    }


def test_live_is_hidden_once_assistant_text_appears() -> None:
    """После появления текста ответа общая заглушка снимается, а не дублирует его."""
    # Arrange: запуск идёт без шагов и без текста — видна живая строка.
    view = ChatView(locale='ru')
    view.start_turn('ответь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.RUN_STATUS, payload={'status': RunStatus.RUNNING.value})
    before = view.timeline
    assert [item['kind'] for item in before] == ['message', 'live']
    assert before[1]['run_id'] == 'run-1'
    assert before[1]['summary'] == 'Обрабатываю запрос…'

    # Act: первая дельта создаёт потоковый пузырь ответа.
    _answer(view, 'Нач', seq=1)
    first = view.timeline

    # Assert: live исчезает, потоковый ответ остаётся один.
    assert [item['kind'] for item in first] == ['message', 'message']
    assert first[1]['streaming'] == '1'

    # Act: вторая дельта дописывает текст.
    _answer(view, 'ало', seq=2)
    second = view.timeline

    # Assert
    assert [item['kind'] for item in second] == ['message', 'message']
    assert all(item['kind'] != 'live' for item in second)
    assert second[1]['text'] == 'Начало'


def test_accepted_without_activity_shows_accepted_live_summary() -> None:
    """Запуск в очереди показывает сводку подготовки."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('в очереди', run_id='run-1')

    # Act
    timeline = view.timeline

    # Assert
    assert [item['kind'] for item in timeline] == ['message', 'live']
    live = timeline[1]
    assert live['run_id'] == 'run-1'
    assert live['summary'] == 'В очереди на выполнение'
    assert live['summary_short'] == 'В очереди'
    assert live['severity'] == 'running'


def test_running_with_tool_start_shows_steps_not_live() -> None:
    """Как только появились шаги, группа сама показывает активность без live."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('поищи', run_id='run-1')
    view.apply(seq=0, kind=EventKind.RUN_STATUS, payload={'status': RunStatus.RUNNING.value})

    # Act
    view.apply(seq=1, kind=EventKind.TOOL_START, payload=_start())

    # Assert
    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'steps']
    assert all(item['kind'] != 'live' for item in timeline)
    assert timeline[1]['run_id'] == 'run-1'
    assert timeline[1]['active'] == '1'


@pytest.mark.parametrize(
    'status',
    [
        RunStatus.AWAITING_DECISION.value,
        RunStatus.CANCELLED.value,
        RunStatus.COMPLETED.value,
    ],
)
def test_stopped_status_without_activity_has_no_live(status: str) -> None:
    """Пауза и терминальные исходы без шагов не показывают живую сводку."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('стоп', run_id='run-1')

    # Act
    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={'status': status})

    # Assert
    assert all(item['kind'] != 'live' for item in view.timeline)


def test_live_is_not_added_without_run_id() -> None:
    """Без идентификатора активного запуска живая сводка не строится."""
    view = ChatView(
        status=RunStatus.RUNNING.value,
        messages=[{'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}],
    )

    assert [item['kind'] for item in view.timeline] == ['message']


@pytest.mark.parametrize('status', [RunStatus.FAILED.value, RunStatus.CANCELLED.value])
def test_terminal_outcome_replaces_live_with_status(status: str) -> None:
    """Терминальный исход убирает live и оставляет строку статуса."""
    # Arrange
    view = ChatView(locale='ru')
    view.start_turn('ответь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.RUN_STATUS, payload={'status': RunStatus.RUNNING.value})
    _answer(view, 'Начало.', seq=1)
    assert [item['kind'] for item in view.timeline] == ['message', 'message']

    # Act
    view.apply(seq=2, kind=EventKind.RUN_TERMINAL, payload={'status': status})

    # Assert
    timeline = view.timeline
    assert [item['kind'] for item in timeline] == ['message', 'message', 'status']
    assert timeline[-1]['run_id'] == 'run-1'
    assert timeline[-1]['status'] == status
