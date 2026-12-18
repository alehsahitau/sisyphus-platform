"""Плоская лента чата: сообщения и группы шагов в порядке чтения.

Проверяется только проекция (без Reflex): шаги запуска стоят перед ответом
своего запуска, не смешиваются между ходами и не дублируются.
"""

from __future__ import annotations

from types import SimpleNamespace

from src.application.events import EventKind, RunStatus
from src.ui_reflex.projection import ChatView, activity_group_from_events


def _start(call_id: str = 'c1', tool: str = 'demo_tool') -> dict[str, object]:
    """Payload начала вызова инструмента."""
    return {'call_id': call_id, 'tool': tool, 'scope': 'root', 'attempt': 1, 'affects': 'memory'}


def _result(call_id: str = 'c1', tool: str = 'demo_tool', *, duration_ms: int = 400) -> dict[str, object]:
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
    """Группа адресуется запуском: id, сводка и тональность приходят из проекции."""
    view = ChatView()
    view.start_turn('что в памяти?', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result(duration_ms=4200))

    steps = next(item for item in view.timeline if item['kind'] == 'steps')

    assert steps['run_id'] == 'run-1'
    assert steps['severity'] == 'ok'
    assert steps['summary'] == view.activity_summary
    assert steps['summary_short'] == view.activity_summary_short
    assert '4,2' in steps['summary']


def test_steps_stay_last_until_the_answer_starts() -> None:
    """Пока ответа нет, группа замыкает ленту, а не висит отдельной панелью."""
    view = ChatView()
    view.start_turn('что в памяти?', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())

    kinds = [item['kind'] for item in view.timeline]

    assert kinds == ['message', 'steps']
    assert view.timeline[0]['role'] == 'user'


def test_answer_without_tools_has_no_steps_item() -> None:
    """Ответ без проверок не получает пустую группу шагов."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    _answer(view, 'Привет!', seq=0)

    assert [item['kind'] for item in view.timeline] == ['message', 'message']
    assert view.has_activity is False


def test_two_runs_keep_each_group_next_to_its_answer() -> None:
    """Второй ход не стирает шаги первого: у каждого хода своя группа."""
    view = ChatView()
    view.start_turn('первый', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1'))
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c1'))
    _answer(view, 'Ответ на первый.', seq=2)

    view.start_turn('второй', run_id='run-2')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c2', 'search_memory'))
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c2', 'search_memory'))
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
    """Отмена очищает активный запуск, но группа остаётся при своём ответе."""
    view = ChatView()
    view.start_turn('долго', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'demo_tool'))
    _answer(view, 'Начало ответа.', seq=1)
    view.apply(seq=2, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})
    # `ChatState.cancel_run` обнуляет активный запуск, строки действий остаются.
    view.run_id = ''

    timeline = view.timeline

    assert [item['kind'] for item in timeline] == ['message', 'steps', 'message']
    assert timeline[1]['run_id'] == 'run-1'
    assert timeline[1]['severity'] == 'unknown'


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
    answer = next(item for item in view.timeline if item['role'] == 'assistant')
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
