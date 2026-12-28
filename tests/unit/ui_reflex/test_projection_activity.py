"""Проекция действий агента: сводка, статусы, лимит строк и оговорка к ответу."""

from __future__ import annotations

import json
from types import SimpleNamespace

from src.application.events import EventKind, RunStatus
from src.ui_reflex.projection import ChatView, activity_group_from_events, run_activity_view


def _start(call_id: str = 'c1', tool: str = 'search_memory', **extra: object) -> dict[str, object]:
    """Payload начала вызова."""
    return {'call_id': call_id, 'tool': tool, 'scope': 'root', 'attempt': 1, 'affects': '', **extra}


def _result(
    call_id: str = 'c1',
    tool: str = 'search_memory',
    *,
    outcome: str = 'ok',
    error_code: str = '',
    duration_ms: int = 400,
    **extra: object,
) -> dict[str, object]:
    """Payload завершения вызова."""
    return {
        'call_id': call_id,
        'tool': tool,
        'scope': 'root',
        'attempt': 1,
        'outcome': outcome,
        'duration_ms': duration_ms,
        'error_code': error_code,
        'retry': 'none',
        'affects': '',
        **extra,
    }


def _apply_all(view: ChatView, events: list[tuple[EventKind, dict[str, object]]]) -> None:
    """Применить последовательность событий с нарастающим `seq`."""
    for index, (kind, payload) in enumerate(events):
        view.apply(seq=index, kind=kind, payload=payload)


def test_running_tool_shows_verb_without_api_name() -> None:
    """Свёрнутая строка говорит, что агент делает, и не показывает имя инструмента."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())

    assert view.has_activity is True
    assert view.activity_severity == 'running'
    assert 'Ищу в памяти' in view.activity_summary
    assert 'search_memory' not in view.activity_summary
    assert view.activity[0]['status'] == 'running'


def test_finished_tool_gives_ok_summary_and_duration() -> None:
    """Завершённый вызов даёт нейтральную сводку с суммарным временем."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start()),
            (EventKind.TOOL_RESULT, _result(duration_ms=4200)),
        ],
    )

    assert view.activity_severity == 'ok'
    assert view.activity[0]['status'] == 'ok'
    assert view.activity[0]['duration'] == '4,2 с'
    assert '4,2 с' in view.activity_summary
    assert view.answer_caveat == ''


def test_tool_detail_is_attached_to_existing_row() -> None:
    """`tool.detail` не создаёт новую строку, а дополняет вызов превью."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='search_public_web')),
            (EventKind.TOOL_RESULT, _result(tool='search_public_web')),
            (
                EventKind.TOOL_DETAIL,
                {
                    'call_id': 'c1',
                    'tool': 'search_public_web',
                    'args_preview': '{"query": "python"}',
                    'result_preview': 'Найдено 2 источника',
                    'args_truncated': False,
                    'result_truncated': True,
                    'preview_format': 'json',
                },
            ),
        ],
    )

    assert len(view.activity) == 1
    assert view.activity[0]['args_preview'] == '{"query": "python"}'
    assert view.activity[0]['result_preview'] == 'Найдено 2 источника'
    assert view.activity[0]['result_truncated'] == '1'


def test_run_activity_view_includes_tool_detail() -> None:
    """Лента «Истории» получает тот же detail, что и живой чат."""
    events = [
        SimpleNamespace(seq=0, kind=EventKind.TOOL_START, payload=_start(tool='search_memory')),
        SimpleNamespace(seq=1, kind=EventKind.TOOL_RESULT, payload=_result(tool='search_memory')),
        SimpleNamespace(
            seq=2,
            kind=EventKind.TOOL_DETAIL,
            payload={
                'call_id': 'c1',
                'tool': 'search_memory',
                'args_preview': '{"query": "цели"}',
                'result_preview': 'Найдено',
                'args_truncated': False,
                'result_truncated': False,
                'preview_format': 'json',
            },
        ),
    ]

    rows = run_activity_view(events)

    assert len(rows) == 1
    assert rows[0]['args_preview'] == '{"query": "цели"}'


def test_error_is_visible_in_summary_and_marks_answer() -> None:
    """Сбой виден без раскрытия и оставляет оговорку к ответу."""
    view = ChatView()
    view.start_turn('обработай страницу', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='fetch_public_document')),
            (
                EventKind.TOOL_ERROR,
                _result(
                    tool='fetch_public_document',
                    outcome='error',
                    error_code='source_unavailable',
                    affects='public_page',
                ),
            ),
        ],
    )

    assert view.activity_severity == 'error'
    assert 'источник недоступен' in view.activity_summary
    assert view.activity[0]['is_problem'] == '1'
    assert view.answer_caveat == 'Не удалось проверить: внешняя страница.'


def test_empty_result_is_not_an_error() -> None:
    """«Ничего не найдено» не красит запуск в ошибку."""
    view = ChatView()
    view.start_turn('найди основания', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='lookup_evidence')),
            (
                EventKind.TOOL_RESULT,
                _result(tool='lookup_evidence', outcome='empty'),
            ),
        ],
    )

    assert view.activity[0]['status'] == 'empty'
    assert view.activity_severity == 'ok'
    assert view.answer_caveat == ''


def test_unknown_outcome_is_never_success() -> None:
    """Неизвестный исход write-инструмента нельзя показывать как успех."""
    view = ChatView()
    view.start_turn('подтверди правку', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='propose_memory_note')),
            (
                EventKind.TOOL_RESULT,
                _result(tool='propose_memory_note', outcome='unknown', error_code='unknown_outcome'),
            ),
        ],
    )

    assert view.activity_severity == 'error'
    assert view.activity[0]['status'] == 'unknown'
    assert 'результат неизвестен' in view.activity[0]['detail']
    assert view.answer_caveat == 'Не удалось подтвердить результат действия.'


def test_parallel_calls_of_same_tool_stay_separate() -> None:
    """Сопоставление идёт по `call_id`, а не по имени инструмента."""
    view = ChatView()
    view.start_turn('сравни', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'fetch_public_document')),
            (EventKind.TOOL_START, _start('c2', 'fetch_public_document')),
            (EventKind.TOOL_RESULT, _result('c1', 'fetch_public_document')),
            (
                EventKind.TOOL_ERROR,
                _result('c2', 'fetch_public_document', outcome='error', error_code='timeout'),
            ),
        ],
    )

    assert len(view._activity_rows) == 2
    assert {row['status'] for row in view._activity_rows} == {'ok', 'error'}


def test_activity_keeps_problem_rows_above_limit() -> None:
    """При переполнении в чате остаются проблемы, а не только последние вызовы."""
    view = ChatView()
    view.start_turn('много действий', run_id='run-1')
    events: list[tuple[EventKind, dict[str, object]]] = []
    for index in range(10):
        call_id = f'c{index}'
        events.append((EventKind.TOOL_START, _start(call_id, 'search_memory')))
        outcome = 'error' if index == 0 else 'ok'
        events.append(
            (
                EventKind.TOOL_RESULT,
                _result(call_id, 'search_memory', outcome=outcome, error_code='timeout' if outcome == 'error' else ''),
            )
        )
    _apply_all(view, events)

    assert len(view.activity) == 8
    assert view.activity_hidden_count == 2
    assert any(row['status'] == 'error' for row in view.activity)


def test_cancelled_run_marks_unfinished_rows() -> None:
    """Незавершённая строка получает «прервано» только по терминальному статусу."""
    view = ChatView()
    view.start_turn('долго', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'fetch_public_document'))
    view.apply(
        seq=1,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.CANCELLED.value},
    )

    assert view.activity[0]['status'] == 'cancelled'
    assert view.activity_severity == 'unknown'
    assert 'отменён' in view.activity_summary


def test_new_turn_clears_previous_activity() -> None:
    """Текущий блок очищается, но шаги прошлого хода остаются в ленте."""
    view = ChatView()
    view.start_turn('первый', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())

    view.start_turn('второй', run_id='run-2')

    assert view.activity == []
    assert view.has_activity is False
    assert view.activity_summary == ''
    assert view.answer_caveat == ''
    # Шаги первого хода закреплены за своим сообщением, а не исчезают.
    steps = [item for item in view.timeline if item['kind'] == 'steps']
    assert [item['run_id'] for item in steps] == ['run-1']
    assert view.group_rows()['run-1'][0]['row_id'] == 'c1'


def test_duplicate_seq_is_ignored() -> None:
    """Повторная доставка события не дублирует строку."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start())

    assert len(view.activity) == 1


def test_payload_secrets_do_not_reach_projection() -> None:
    """Даже если в payload просочились лишние поля, они не попадают в тексты."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.TOOL_START,
        payload=_start(args={'url': 'https://example.com/?token=secret'}),
    )

    rendered = ' '.join([view.activity_summary, view.activity_announce, *(row['label'] for row in view.activity)])
    assert 'example.com' not in rendered
    assert 'secret' not in rendered


def test_mcp_tool_uses_server_label() -> None:
    """MCP-инструмент подписан именем сервера, а не сырым именем тула."""
    view = ChatView()
    view.start_turn('внешний сервис', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.TOOL_START,
        payload=_start('c1', 'mcp__My Server__lookup', server_label='My Server'),
    )

    assert 'My Server' in view.activity_summary
    assert 'mcp__' not in view.activity_summary


def test_terminal_caveat_is_authoritative() -> None:
    """Серверная оговорка из терминального события перекрывает локальный расчёт."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.TOOL_START,
        payload=_start('c1', 'fetch_public_document'),
    )
    view.apply(
        seq=1,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.DEGRADED.value, 'answer_caveat': 'Не удалось проверить: внешняя страница.'},
    )

    assert view.answer_caveat == 'Не удалось проверить: внешняя страница.'


class _Record:
    """Минимальная запись журнала запуска."""

    def __init__(self, seq: int, kind: EventKind, payload: dict[str, object]) -> None:
        self.seq = seq
        self.kind = kind
        self.payload = payload


def test_run_activity_view_builds_rows_from_journal() -> None:
    """Лента в «Истории» строится по тем же правилам, что live-блок."""
    events = [
        _Record(0, EventKind.TOOL_START, _start('c1', 'search_memory')),
        _Record(1, EventKind.MESSAGE_DELTA, {'text': 'игнорируется'}),
        _Record(2, EventKind.TOOL_RESULT, _result('c1', 'search_memory', duration_ms=1400)),
    ]

    rows = run_activity_view(events)

    assert len(rows) == 1
    assert rows[0]['status'] == 'ok'
    assert rows[0]['duration'] == '1,4 с'


def test_activity_group_from_events_restores_completed_turn() -> None:
    """Группа завершённого хода собирается из журнала только его `run_id`."""
    events = [
        _Record(0, EventKind.TOOL_START, _start('c1', 'search_memory')),
        _Record(1, EventKind.TOOL_RESULT, _result('c1', 'search_memory', duration_ms=1400)),
    ]

    group = activity_group_from_events(events, run_id='run-9')

    assert group is not None
    assert group['run_id'] == 'run-9'
    assert group['active'] == '0'
    assert group['rows'][0]['row_id'] == 'c1'
    assert group['rows'][0]['run_id'] == 'run-9'
    assert group['summary']


def test_activity_group_from_events_is_none_without_steps() -> None:
    """Запуск без шагов не получает пустую группу в ленте."""
    assert activity_group_from_events([], run_id='run-9') is None


def test_run_activity_view_is_empty_for_retentioned_run() -> None:
    """Если журнал вычищен, лента пустая, а не выдуманная."""
    assert run_activity_view([]) == []


def test_run_activity_view_keeps_error_rows() -> None:
    """Сбой в истории виден так же, как в чате."""
    events = [
        _Record(0, EventKind.TOOL_START, _start('c1', 'fetch_public_document')),
        _Record(
            1,
            EventKind.TOOL_ERROR,
            _result('c1', 'fetch_public_document', outcome='error', error_code='source_unavailable'),
        ),
    ]

    rows = run_activity_view(events)

    assert rows[0]['status'] == 'error'
    assert rows[0]['detail'] == 'источник недоступен'


def test_run_activity_view_normalizes_alias_error_code_for_detail() -> None:
    """Строка действия берёт подпись нормализованного кода, а не общий default."""
    events = [
        _Record(0, EventKind.TOOL_START, _start('c1', 'propose_memory_note')),
        _Record(
            1,
            EventKind.TOOL_ERROR,
            _result('c1', 'propose_memory_note', outcome='error', error_code='approval_pending'),
        ),
    ]

    rows = run_activity_view(events)

    assert rows[0]['status'] == 'error'
    assert rows[0]['detail'] == 'данные изменились'


def test_run_activity_view_includes_delegation_card() -> None:
    """«История» показывает карточку субагента, а не теряет `delegation.*`.

    Журнал хранит пять видов `delegation.*` (без `interrupt`), поэтому лента
    завершённого запуска обязана собрать из них ту же карточку, что и живой
    чат.
    """
    events = [
        _Record(0, EventKind.DELEGATION_START, _delegation_start()),
        _Record(1, EventKind.DELEGATION_DELTA, _delegation_delta(text='Проверил опыт. ')),
        _Record(
            2,
            EventKind.DELEGATION_STATUS,
            {'call_id': 'c1', 'subagent': 'quality_reviewer', 'status': 'complete'},
        ),
        _Record(
            3,
            EventKind.DELEGATION_RESULT,
            {
                'call_id': 'c1',
                'subagent': 'quality_reviewer',
                'outcome': 'ok',
                'duration_ms': 900,
                'error_code': '',
                'scope': 'root',
            },
        ),
    ]

    rows = run_activity_view(events)

    assert len(rows) == 1
    assert rows[0]['is_subagent'] == '1'
    assert rows[0]['subagent'] == 'quality_reviewer'
    assert rows[0]['content'] == 'Проверил опыт. '
    assert rows[0]['card_status'] == 'complete'


def test_delegation_has_own_phrasing_and_scope() -> None:
    """Субагент показывается как проверка, а не как инструмент."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.DELEGATION_START,
        payload={'call_id': 'c1', 'subagent': 'quality_reviewer', 'scope': 'root'},
    )
    view.apply(
        seq=1,
        kind=EventKind.DELEGATION_RESULT,
        payload={
            'call_id': 'c1',
            'subagent': 'quality_reviewer',
            'outcome': 'ok',
            'duration_ms': 900,
            'error_code': '',
            'scope': 'root',
        },
    )

    assert view.activity[0]['scope'] == 'delegation'
    assert view.activity[0]['label'] == 'Проверка завершена'
    assert view.activity_severity == 'ok'


def test_delegation_error_is_visible() -> None:
    """Сбой проверки виден в сводке и не выдаётся за успех."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.DELEGATION_START,
        payload={'call_id': 'c1', 'subagent': 'quality_reviewer', 'scope': 'root'},
    )
    view.apply(
        seq=1,
        kind=EventKind.DELEGATION_RESULT,
        payload={
            'call_id': 'c1',
            'subagent': 'quality_reviewer',
            'outcome': 'error',
            'duration_ms': 900,
            'error_code': 'internal',
            'scope': 'root',
        },
    )

    assert view.activity[0]['label'] == 'Проверка не завершена'
    assert view.activity[0]['is_problem'] == '1'


def test_retry_is_visible_in_row_and_summary() -> None:
    """Повтор виден в строке и в сводке, но не превращается в отдельное действие."""
    # Arrange: запуск с одним инструментом, который выполнился со второй попытки.
    view = ChatView()
    view.start_turn('поищи', run_id='run-1')

    # Act: подать старт и результат с номером попытки 2.
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
    view.apply(
        seq=1,
        kind=EventKind.TOOL_RESULT,
        payload=_result('c1', 'search_memory', duration_ms=800, attempt=2),
    )

    # Assert: повтор остаётся свойством строки и одной фразой в сводке.
    assert view.activity[0]['attempts'] == '2'
    assert '1 повтор' in view.activity_summary
    assert 'повторная попытка' not in view.activity_summary


def test_retry_suffix_pluralizes_two_retries() -> None:
    """Два повтора дают форму «2 повтора», а в английской локали — «2 retries»."""
    # Arrange / Act: две лишние попытки сверх первой в обеих локалях.
    ru_view = ChatView(locale='ru')
    ru_view.start_turn('поищи', run_id='run-1')
    ru_view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
    ru_view.apply(
        seq=1,
        kind=EventKind.TOOL_RESULT,
        payload=_result('c1', 'search_memory', duration_ms=800, attempt=3),
    )

    en_view = ChatView(locale='en')
    en_view.start_turn('search', run_id='run-2')
    en_view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
    en_view.apply(
        seq=1,
        kind=EventKind.TOOL_RESULT,
        payload=_result('c1', 'search_memory', duration_ms=800, attempt=3),
    )

    # Assert
    assert '2 повтора' in ru_view.activity_summary
    assert '2 retries' in en_view.activity_summary


def test_active_step_shows_step_number_and_keeps_duration() -> None:
    """Активный шаг подписан номером в списке; длительность и короткая сводка живы."""
    # Arrange / Act: первый шаг завершён, второй ещё выполняется.
    view = ChatView()
    view.start_turn('два шага', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'fetch_public_document')),
            (EventKind.TOOL_RESULT, _result('c1', 'fetch_public_document', duration_ms=400)),
            (EventKind.TOOL_START, _start('c2', 'search_memory')),
        ],
    )

    # Assert: номер шага — его позиция в списке строк, а не счётчик активных.
    assert 'Шаг 2' in view.activity_summary
    assert '0,4 с' in view.activity_summary
    assert 'Ищу в памяти' in view.activity_summary
    assert 'Шаг 2' in view.activity_summary_short
    assert '0,4 с' not in view.activity_summary_short


def test_multiple_active_steps_keep_count_and_step_number() -> None:
    """Несколько активных строк дают счёт действий и номер последнего шага."""
    view = ChatView()
    view.start_turn('параллельно', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'fetch_public_document')),
            (EventKind.TOOL_START, _start('c2', 'search_memory')),
        ],
    )

    assert 'Выполняю 2 действия' in view.activity_summary
    assert 'Шаг 2' in view.activity_summary
    assert '2 действия…' in view.activity_summary_short
    assert 'Шаг 2' in view.activity_summary_short


def test_summary_omits_retry_tail_without_retries() -> None:
    """Первая попытка не даёт хвоста «повтор»: иначе сводка врёт о работе агента."""
    # Arrange: запуск с одним инструментом без повторов.
    view = ChatView()
    view.start_turn('поищи', run_id='run-1')

    # Act: подать старт и результат первой попытки.
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c1', 'search_memory', duration_ms=800))

    # Assert: хвоста нет ни в русской, ни в английской форме.
    assert 'повтор' not in view.activity_summary
    assert 'retry' not in view.activity_summary


def _delegation_start(call_id: str = 'c1', subagent: str = 'quality_reviewer') -> dict[str, object]:
    """Payload начала работы субагента."""
    return {'call_id': call_id, 'subagent': subagent, 'scope': 'root'}


def _delegation_delta(call_id: str = 'c1', text: str = '', seq_in_agent: int = 0) -> dict[str, object]:
    """Payload фрагмента видимого ответа субагента."""
    return {'call_id': call_id, 'subagent': 'quality_reviewer', 'text': text, 'seq_in_agent': seq_in_agent}


def test_delegation_delta_accumulates_content() -> None:
    """ChatView накапливает контент субагента из delegation.delta."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())
    view.apply(
        seq=1, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='Проверил опыт. ', seq_in_agent=0)
    )
    view.apply(seq=2, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='Замечаний нет.', seq_in_agent=1))

    cards = view.subagent_cards
    assert len(cards) == 1
    assert cards[0].name == 'quality_reviewer'
    assert cards[0].content == 'Проверил опыт. Замечаний нет.'
    assert cards[0].status == 'running'
    # Строка ленты остаётся одна: карточка обновляется, а не плодит записи.
    assert len(view.activity) == 1


def test_delegation_reasoning_accumulates_separately() -> None:
    """Reasoning накапливается отдельно от контента."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())
    view.apply(seq=1, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='Ответ субагента.'))
    view.apply(
        seq=2,
        kind=EventKind.DELEGATION_REASONING,
        payload={
            'call_id': 'c1',
            'subagent': 'quality_reviewer',
            'text': 'Сначала смотрю стек. ',
            'collapsed': True,
        },
    )
    view.apply(
        seq=3,
        kind=EventKind.DELEGATION_REASONING,
        payload={'call_id': 'c1', 'subagent': 'quality_reviewer', 'text': 'Потом метрики.', 'collapsed': True},
    )

    card = view.subagent_cards[0]
    assert card.content == 'Ответ субагента.'
    assert card.reasoning == 'Сначала смотрю стек. Потом метрики.'
    assert card.reasoning_collapsed is True


def test_delegation_status_updates_card() -> None:
    """Статус карточки меняется: running → complete."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())
    view.apply(seq=1, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='Отчёт.'))
    view.apply(
        seq=2,
        kind=EventKind.DELEGATION_STATUS,
        payload={'call_id': 'c1', 'subagent': 'quality_reviewer', 'status': 'complete'},
    )

    card = view.subagent_cards[0]
    assert card.status == 'complete'
    assert view.activity[0]['status'] == 'ok'
    assert view.activity[0]['card_status_label'] == 'готово'


def test_delegation_waiting_status_is_visible_as_pause() -> None:
    """Пауза субагента на HITL видна как ожидание решения."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())
    view.apply(
        seq=1,
        kind=EventKind.DELEGATION_STATUS,
        payload={'call_id': 'c1', 'subagent': 'quality_reviewer', 'status': 'waiting'},
    )

    assert view.subagent_cards[0].status == 'waiting'
    assert view.activity[0]['status'] == 'wait'
    assert 'ждёт подтверждения' in view.activity[0]['card_status_label']


def test_delegation_delta_before_start_still_creates_card() -> None:
    """Стрим, пришедший раньше маркера начала, не теряется."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='Ранний фрагмент.'))

    card = view.subagent_cards[0]
    assert card.call_id == 'c1'
    assert card.name == 'quality_reviewer'
    assert card.content == 'Ранний фрагмент.'
    assert view.activity[0]['scope'] == 'delegation'


def test_delegation_content_keeps_head_and_marks_truncation() -> None:
    """Голова отчёта (заголовок и вердикт) остаётся, хвост заменён маркером.

    Раньше срез держал хвост, поэтому длинный отчёт терял начало и выглядел
    оборванной полуфразой — читатель не видел главного вывода проверки.
    """
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())
    view.apply(seq=1, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='a' * 3000))
    view.apply(seq=2, kind=EventKind.DELEGATION_DELTA, payload=_delegation_delta(text='b' * 3000))

    content = view.subagent_cards[0].content
    # Первая дельта несёт заголовок и главный вердикт — она не теряется.
    assert content.startswith('a' * 3000)
    # В пределах лимита показаны первые символы второй дельты, а не её хвост.
    assert content[3000:4000] == 'b' * 1000
    # Хвост заменён явным маркером: обрыв не выглядит случайным.
    assert content.endswith('… [показаны первые 4000 символов]')


def test_total_duration_counts_sub_second_calls() -> None:
    """Сумма считается по миллисекундам: два быстрых вызова дают 0,1 с, а не ноль."""
    view = ChatView()
    view.start_turn('привет', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1')),
            (EventKind.TOOL_RESULT, _result('c1', duration_ms=40)),
            (EventKind.TOOL_START, _start('c2', tool='search_public_web')),
            (EventKind.TOOL_RESULT, _result('c2', tool='search_public_web', duration_ms=60)),
        ],
    )

    assert '0,1 с' in view.activity_summary


def _approval_card(kind: str) -> dict[str, str]:
    """Карточка HITL минимального состава для проекции."""
    return {
        'proposal_id': 'p1',
        'kind': kind,
        'tool': 'send_message' if kind == 'mcp_tool' else '',
        'section': 'mcp_tool' if kind == 'mcp_tool' else 'summary',
        'base_version': 'v1',
        'rationale': 'причина',
        'before_text': 'a',
        'after_text': 'b',
        'origin_subagent': '',
    }


def test_waiting_summary_distinguishes_tool_from_support() -> None:
    """Пауза HITL говорит, что подтверждается: внешний вызов или обращение."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.APPROVAL_REQUESTED,
        payload={'proposal_ids': ['p1']},
        proposals={'p1': _approval_card('mcp_tool')},
    )
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.AWAITING_DECISION.value})

    assert 'внешнего инструмента' in view.activity_summary
    assert 'внешнего инструмента' in view.notice
    assert 'обращения в поддержку' not in view.notice


def test_waiting_summary_for_unknown_kind_does_not_claim_external_tool() -> None:
    """Неизвестный вид предложения не выдаётся за внешний вызов."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.APPROVAL_REQUESTED,
        payload={'proposal_ids': ['p1']},
        proposals={'p1': _approval_card('legacy_kind')},
    )
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.AWAITING_DECISION.value})

    assert 'внешнего инструмента' not in view.activity_summary
    assert 'внешнего инструмента' not in view.notice
    assert 'ждёт' in view.activity_summary


def test_approval_scope_classifies_platform_side_effect_kinds() -> None:
    """Каждый side-effect вид имеет свою ветку ожидания и не смешивается с другим."""
    from src.ui_reflex.projection.chat_format import (  # noqa: PLC0415 - приватный классификатор паузы
        _approval_scope,
        _waiting_notice,
        _waiting_summary,
    )

    cases = {
        'mcp_tool': ('tool', 'инструмент', 'инструмент'),
        'support_issue': ('support', 'поддержк', 'обращен'),
    }
    for kind, (category, notice_marker, summary_marker) in cases.items():
        scope = _approval_scope([{'kind': kind}])
        assert scope == frozenset({category})
        notice = _waiting_notice(scope, 'ru')
        summary, short = _waiting_summary(scope, 'ru')
        assert notice_marker.lower() in notice.lower(), kind
        assert summary_marker.lower() in summary.lower(), kind
        assert short


def test_approval_scope_reports_multiple_actions_without_masking_kind() -> None:
    """Смешанный batch сообщает о нескольких действиях, не выдавая один вид за другой."""
    from src.ui_reflex.projection.chat_format import _approval_scope, _waiting_notice  # noqa: PLC0415 - проверка классификатора

    scope = _approval_scope([{'kind': 'mcp_tool'}, {'kind': 'support_issue'}])
    notice = _waiting_notice(scope, 'ru')

    assert scope == frozenset({'tool', 'support'})
    assert 'нескольких действий' in notice


def _detail_payload(
    *,
    call_id: str = 'c1',
    tool: str = 'search_memory',
    args_preview: str = '',
    result_preview: str = '',
    preview_format: str = 'json',
) -> dict[str, object]:
    """Payload `tool.detail` с маскированными превью."""
    return {
        'call_id': call_id,
        'tool': tool,
        'args_preview': args_preview,
        'result_preview': result_preview,
        'args_truncated': False,
        'result_truncated': False,
        'preview_format': preview_format,
    }


def _detail_view(
    tool: str,
    args_preview: str,
    *,
    locale: str = 'ru',
    result_preview: str = '',
    outcome: str = 'ok',
    preview_format: str = 'json',
) -> ChatView:
    """Собрать строку действия с `tool.detail` в выбранной локали."""
    view = ChatView(locale=locale)
    view.start_turn('проверь', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', tool)),
            (EventKind.TOOL_RESULT, _result('c1', tool, outcome=outcome)),
            (
                EventKind.TOOL_DETAIL,
                _detail_payload(
                    tool=tool, args_preview=args_preview, result_preview=result_preview, preview_format=preview_format
                ),
            ),
        ],
    )
    return view


def test_step_label_uses_masked_detail_query_in_both_locales() -> None:
    """Подпись шага — «действие + объект» из аргументов, на обоих языках."""
    ru = _detail_view('search_memory', '{\n  "limit": 5,\n  "query": "подтверждённые факты"\n}')
    en = _detail_view(
        'search_memory',
        '{"query": "confirmed facts"}',
        locale='en',
    )

    assert ru.activity[0]['label'] == 'Искал в памяти: „подтверждённые факты“'
    assert ru.activity[0]['kind'] == 'memory'
    assert en.activity[0]['label'] == 'Searched memory: “confirmed facts”'
    assert en.activity[0]['kind'] == 'memory'


def test_step_labels_for_web_search_and_public_document() -> None:
    """Веб-поиск и открытие страницы получают человеческие заголовки."""
    web = _detail_view('search_public_web', '{"query": "Python memory"}')
    document = _detail_view(
        'fetch_public_document',
        '{"url": "https://Example.COM/docs/secret-42?token=hidden", "purpose": "docs"}',
    )

    assert web.activity[0]['label'] == 'Искал в интернете: „Python memory“'
    assert web.activity[0]['kind'] == 'search'
    assert document.activity[0]['label'] == 'Открыл страницу: example.com'
    assert 'secret-42' not in document.activity[0]['label']
    assert 'token' not in document.activity[0]['label']
    assert document.activity[0]['kind'] == 'web'


def test_read_document_label_skips_raw_ids() -> None:
    """Документ подписан общим действием, а сырой идентификатор не попадает в заголовок."""
    document = _detail_view('read_document', '{"document_id": "doc-secret-456"}')

    assert document.activity[0]['label'] == 'Действие выполнено'
    assert 'doc-secret-456' not in document.activity[0]['label']
    assert document.activity[0]['kind'] == 'document'


def test_step_label_falls_back_on_missing_broken_json_and_unknown_tool() -> None:
    """Нет/битые аргументы и неизвестный инструмент дают прежнюю локализованную подпись."""
    missing = ChatView(locale='ru')
    missing.start_turn('проверь', run_id='run-1')
    _apply_all(
        missing,
        [
            (EventKind.TOOL_START, _start('c1', 'search_memory')),
            (EventKind.TOOL_RESULT, _result('c1', 'search_memory')),
        ],
    )
    broken = _detail_view('search_memory', '{"query": "broken', preview_format='json')
    numeric = _detail_view('search_memory', '{"query": 42}')
    unknown = _detail_view('mystery_tool', '{"query": "x"}')

    assert missing.activity[0]['label'] == 'Поиск в памяти завершён'
    assert missing.activity[0]['kind'] == 'memory'
    assert broken.activity[0]['label'] == 'Поиск в памяти завершён'
    assert numeric.activity[0]['label'] == 'Поиск в памяти завершён'
    assert unknown.activity[0]['label'] == 'Действие выполнено'
    assert unknown.activity[0]['kind'] == 'generic'
    assert 'mystery_tool' not in unknown.activity[0]['label']


def test_step_label_truncates_long_query_and_drops_line_breaks() -> None:
    """Длинный запрос обрезается с многоточием и не переносится в заголовок строки."""
    long_query = 'подтверждённые факты\n' + 'очень длинный запрос ' * 12
    view = _detail_view('search_memory', '{"query": ' + json.dumps(long_query) + '}')

    label = view.activity[0]['label']
    assert label.startswith('Искал в памяти: „подтверждённые факты')
    assert label.endswith('…“')
    assert '\n' not in label
    assert len(label) <= len('Искал в памяти: „“') + 65


def test_empty_and_cancelled_outcomes_do_not_use_failed_wording() -> None:
    """`empty` и `cancelled` не получают формулировку «Не удалось …»."""
    empty = _detail_view('search_public_web', '{}', outcome='empty')
    cancelled = _detail_view('search_public_web', '{}', outcome='cancelled')
    unknown = _detail_view('search_public_web', '{}', outcome='unknown')

    assert empty.activity[0]['label'] == 'Поиск выполнен'
    assert 'Не удалось' not in empty.activity[0]['label']
    assert cancelled.activity[0]['label'] == 'Действие прервано'
    assert 'Не удалось' not in cancelled.activity[0]['label']
    assert unknown.activity[0]['label'] == 'Результат действия неизвестен'
    assert 'Не удалось' not in unknown.activity[0]['label']


def test_row_kinds_cover_mcp_subagent_and_generic() -> None:
    """Стабильный `kind` строки покрывает категории действия."""
    mcp = _detail_view('mcp__github__search_issues', '{}')
    generic = _detail_view('custom_tool', '{}')
    delegation = ChatView(locale='ru')
    delegation.start_turn('проверь', run_id='run-1')
    delegation.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())

    assert mcp.activity[0]['kind'] == 'mcp'
    assert generic.activity[0]['kind'] == 'generic'
    assert delegation.activity[0]['kind'] == 'subagent'


def test_hidden_label_becomes_full_trace_action() -> None:
    """Скрытые строки не дают тупиковый текст: подпись зовёт раскрыть все шаги."""
    view = ChatView(locale='ru')
    view.start_turn('много', run_id='run-1')
    for index in range(10):
        call_id = f'c{index}'
        view.apply(seq=index, kind=EventKind.TOOL_START, payload=_start(call_id, 'search_memory'))
        view.apply(seq=100 + index, kind=EventKind.TOOL_RESULT, payload=_result(call_id, 'search_memory'))

    assert view.activity_hidden_count == 2
    assert view._hidden_label() == 'Показать все шаги (10)'
