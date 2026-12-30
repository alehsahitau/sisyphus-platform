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


def test_finished_tool_gives_ok_summary_without_duration() -> None:
    """Завершённый вызов даёт человеческое название шага без служебного времени."""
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
    assert view.activity_summary == 'Поиск в памяти'
    assert view.activity_summary_short == 'Поиск в памяти'
    assert '4,2' not in view.activity_summary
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
    view.start_turn('поищи в интернете', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='search_public_web')),
            (
                EventKind.TOOL_ERROR,
                _result(
                    tool='search_public_web',
                    outcome='error',
                    error_code='source_unavailable',
                    affects='web_search',
                ),
            ),
        ],
    )

    assert view.activity_severity == 'error'
    assert 'источник недоступен' in view.activity_summary
    assert view.activity[0]['is_problem'] == '1'
    assert view.answer_caveat == 'Не удалось проверить: веб-поиск.'


def test_empty_result_is_not_an_error() -> None:
    """«Ничего не найдено» не красит запуск в ошибку."""
    view = ChatView()
    view.start_turn('найди в памяти', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='search_memory')),
            (
                EventKind.TOOL_RESULT,
                _result(tool='search_memory', outcome='empty'),
            ),
        ],
    )

    assert view.activity[0]['status'] == 'empty'
    assert view.activity_severity == 'ok'
    assert view.answer_caveat == ''


def test_unknown_outcome_is_never_success() -> None:
    """Неизвестный исход write-инструмента нельзя показывать как успех."""
    view = ChatView()
    view.start_turn('подтверди обращение', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start(tool='propose_support_issue')),
            (
                EventKind.TOOL_RESULT,
                _result(tool='propose_support_issue', outcome='unknown', error_code='unknown_outcome'),
            ),
        ],
    )

    assert view.activity_severity == 'error'
    assert view.activity[0]['status'] == 'unknown'
    assert 'Не удалось подтвердить изменение.' in view.activity[0]['detail']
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

    assert len(view.activity) == 3
    assert view.activity_hidden_count == 7
    assert [row['row_id'] for row in view.activity] == ['c0', 'c8', 'c9']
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
    assert view.activity[0]['label'] == 'Действие прервано'
    assert view.activity_severity == 'unknown'
    assert view.activity_summary == 'Остановлено'
    assert view.activity_summary_short == 'Остановлено'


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
        payload={'status': RunStatus.DEGRADED.value, 'answer_caveat': 'Не удалось проверить: веб-поиск.'},
    )

    assert view.answer_caveat == 'Не удалось проверить: веб-поиск.'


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
    assert group['summary'] == 'Поиск в памяти'
    assert group['single'] == '1'
    assert group['summary_kind'] == 'memory'
    assert group['has_details'] == '0'
    assert group['sample_label'] == ''
    assert group['problems_note'] == ''


def test_activity_group_from_events_is_none_without_steps() -> None:
    """Запуск без шагов не получает пустую группу в ленте."""
    assert activity_group_from_events([], run_id='run-9') is None


def test_run_activity_view_is_empty_for_retentioned_run() -> None:
    """Если журнал вычищен, лента пустая, а не выдуманная."""
    assert run_activity_view([]) == []


def test_run_activity_view_keeps_error_rows() -> None:
    """Сбой в истории виден так же, как в чате."""
    events = [
        _Record(0, EventKind.TOOL_START, _start('c1', 'search_public_web')),
        _Record(
            1,
            EventKind.TOOL_ERROR,
            _result('c1', 'search_public_web', outcome='error', error_code='source_unavailable'),
        ),
    ]

    rows = run_activity_view(events)

    assert rows[0]['status'] == 'error'
    assert rows[0]['detail'] == 'источник недоступен'


def test_run_activity_view_normalizes_alias_error_code_for_detail() -> None:
    """Строка действия берёт подпись нормализованного кода, а не общий default."""
    events = [
        _Record(0, EventKind.TOOL_START, _start('c1', 'propose_support_issue')),
        _Record(
            1,
            EventKind.TOOL_ERROR,
            _result('c1', 'propose_support_issue', outcome='error', error_code='approval_pending'),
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
            {'call_id': 'c1', 'subagent': 'researcher', 'status': 'complete'},
        ),
        _Record(
            3,
            EventKind.DELEGATION_RESULT,
            {
                'call_id': 'c1',
                'subagent': 'researcher',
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
    assert rows[0]['subagent'] == 'researcher'
    assert rows[0]['subagent_kind'] == 'researcher'
    assert rows[0]['label'] == 'Проверка специалиста'
    assert rows[0]['preview_line'] == 'Проверил опыт.'
    assert rows[0]['has_details'] == '1'
    assert rows[0]['content'] == 'Проверил опыт. '
    assert rows[0]['card_status'] == 'complete'


def test_delegation_has_own_phrasing_and_scope() -> None:
    """Субагент показывается как проверка, а не как инструмент."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.DELEGATION_START,
        payload={'call_id': 'c1', 'subagent': 'researcher', 'scope': 'root'},
    )
    view.apply(
        seq=1,
        kind=EventKind.DELEGATION_RESULT,
        payload={
            'call_id': 'c1',
            'subagent': 'researcher',
            'outcome': 'ok',
            'duration_ms': 900,
            'error_code': '',
            'scope': 'root',
        },
    )

    assert view.activity[0]['scope'] == 'delegation'
    assert view.activity[0]['label'] == 'Проверка специалиста'
    assert view.activity[0]['subagent_kind'] == 'researcher'
    assert view.activity[0]['show_affects'] == '0'
    assert view.activity_severity == 'ok'
    assert view.activity_summary == 'Проверка специалиста'


def test_delegation_error_is_visible() -> None:
    """Сбой проверки виден в сводке и не выдаётся за успех."""
    view = ChatView()
    view.start_turn('проверь', run_id='run-1')
    view.apply(
        seq=0,
        kind=EventKind.DELEGATION_START,
        payload={'call_id': 'c1', 'subagent': 'researcher', 'scope': 'root'},
    )
    view.apply(
        seq=1,
        kind=EventKind.DELEGATION_RESULT,
        payload={
            'call_id': 'c1',
            'subagent': 'researcher',
            'outcome': 'error',
            'duration_ms': 900,
            'error_code': 'internal',
            'scope': 'root',
        },
    )

    assert view.activity[0]['label'] == 'Проверка специалиста'
    assert view.activity[0]['subagent_kind'] == 'researcher'
    assert view.activity[0]['is_problem'] == '1'


def test_retry_is_visible_only_in_row_not_summary() -> None:
    """Повтор остаётся свойством строки: сводка не показывает попытки и время."""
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

    # Assert: строка помнит попытку, а сводка — только название действия.
    assert view.activity[0]['attempts'] == '2'
    assert view.activity[0]['attempts_label'] == '· 2 попытки'
    assert view.activity_summary == 'Поиск в памяти'
    assert 'повтор' not in view.activity_summary


def test_retry_is_omitted_from_summary_in_both_locales() -> None:
    """Попытки и длительность не попадают в сводку ни на одном языке."""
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
    assert ru_view.activity_summary == 'Поиск в памяти'
    assert en_view.activity_summary == 'Memory search'
    assert ru_view.activity[0]['attempts'] == '3'
    assert en_view.activity[0]['attempts'] == '3'
    assert 'повтор' not in ru_view.activity_summary
    assert 'retry' not in en_view.activity_summary


def test_active_step_shows_label_without_step_number_or_duration() -> None:
    """Активный шаг подписан своим действием: без номеров, счётчиков и времени."""
    # Arrange / Act: первый шаг завершён, второй ещё выполняется.
    view = ChatView()
    view.start_turn('два шага', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'search_memory')),
            (EventKind.TOOL_RESULT, _result('c1', 'search_memory', duration_ms=400)),
            (EventKind.TOOL_START, _start('c2', 'search_memory')),
        ],
    )

    # Assert: сводка называет текущее действие, короткая форма без многоточия.
    assert view.activity_summary == 'Ищу в памяти…'
    assert view.activity_summary_short == 'Ищу в памяти'
    assert 'Шаг' not in view.activity_summary
    assert '0,4' not in view.activity_summary


def test_multiple_active_steps_use_check_summary() -> None:
    """Две одновременные проверки называют себя словами, без «Шаг N»."""
    view = ChatView()
    view.start_turn('параллельно', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'search_memory')),
            (EventKind.TOOL_START, _start('c2', 'search_memory')),
        ],
    )

    assert view.activity_summary == 'Идут две проверки'
    assert view.activity_summary_short == 'Идут две проверки'
    assert 'Шаг' not in view.activity_summary
    assert 'длительн' not in view.activity_summary


def test_three_active_checks_pluralize_without_step_number() -> None:
    """Три и более активных действия дают числовую форму без номера шага."""
    view = ChatView()
    view.start_turn('параллельно', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'search_memory')),
            (EventKind.TOOL_START, _start('c2', 'search_memory')),
            (EventKind.TOOL_START, _start('c3', 'search_public_web')),
        ],
    )

    assert view.activity_summary == 'Идут 3 проверки'
    assert view.activity_summary_short == 'Идут 3 проверки'
    assert 'Шаг' not in view.activity_summary


def test_summary_omits_retry_tail_without_retries() -> None:
    """Первая попытка не даёт хвоста «повтор»: иначе сводка врёт о работе агента."""
    # Arrange: запуск с одним инструментом без повторов.
    view = ChatView()
    view.start_turn('поищи', run_id='run-1')

    # Act: подать старт и результат первой попытки.
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
    view.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c1', 'search_memory', duration_ms=800))

    # Assert: хвоста нет ни в русской, ни в английской форме.
    assert view.activity_summary == 'Поиск в памяти'
    assert 'повтор' not in view.activity_summary
    assert 'retry' not in view.activity_summary


def _delegation_start(call_id: str = 'c1', subagent: str = 'researcher') -> dict[str, object]:
    """Payload начала работы субагента."""
    return {'call_id': call_id, 'subagent': subagent, 'scope': 'root'}


def _delegation_delta(call_id: str = 'c1', text: str = '', seq_in_agent: int = 0) -> dict[str, object]:
    """Payload фрагмента видимого ответа субагента."""
    return {'call_id': call_id, 'subagent': 'researcher', 'text': text, 'seq_in_agent': seq_in_agent}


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
    assert cards[0].name == 'researcher'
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
            'subagent': 'researcher',
            'text': 'Сначала смотрю стек. ',
            'collapsed': True,
        },
    )
    view.apply(
        seq=3,
        kind=EventKind.DELEGATION_REASONING,
        payload={'call_id': 'c1', 'subagent': 'researcher', 'text': 'Потом метрики.', 'collapsed': True},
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
        payload={'call_id': 'c1', 'subagent': 'researcher', 'status': 'complete'},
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
        payload={'call_id': 'c1', 'subagent': 'researcher', 'status': 'waiting'},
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
    assert card.name == 'researcher'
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


def test_multiple_done_steps_use_work_summary_without_duration() -> None:
    """Несколько завершённых вызовов дают «Ход работы», а время остаётся в строках."""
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

    assert view.activity_summary == 'Ход работы'
    assert view.activity_summary_short == 'Ход работы'
    assert '0,1' not in view.activity_summary
    assert [row['duration'] for row in view.activity] == ['<0,1 с', '<0,1 с']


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
    tool = ChatView()
    tool.start_turn('проверь', run_id='run-1')
    tool.apply(
        seq=0,
        kind=EventKind.APPROVAL_REQUESTED,
        payload={'proposal_ids': ['p1']},
        proposals={'p1': _approval_card('mcp_tool')},
    )
    tool.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.AWAITING_DECISION.value})

    assert 'внешнего инструмента' in tool.activity_summary
    assert 'внешнего инструмента' in tool.notice

    support = ChatView()
    support.start_turn('проверь', run_id='run-2')
    support.apply(
        seq=0,
        kind=EventKind.APPROVAL_REQUESTED,
        payload={'proposal_ids': ['p1']},
        proposals={'p1': _approval_card('support_issue')},
    )
    support.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.AWAITING_DECISION.value})

    assert 'обращения' in support.activity_summary
    assert 'обращения' in support.notice


def test_approval_scope_classifies_every_side_effect_kind() -> None:
    """Каждый side-effect вид имеет свою ветку ожидания."""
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
    """Смешанный batch называет несколько действий обобщённо."""
    from src.ui_reflex.projection.chat_format import _approval_scope, _waiting_notice  # noqa: PLC0415 - проверка классификатора

    scope = _approval_scope([{'kind': 'support_issue'}, {'kind': 'mcp_tool'}])
    notice = _waiting_notice(scope, 'ru')

    assert scope == frozenset({'support', 'tool'})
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


def test_step_label_is_human_operation_without_query_in_both_locales() -> None:
    """Подпись шага — название операции без запроса и аргументов, на обоих языках."""
    ru = _detail_view('search_memory', '{\n  "limit": 5,\n  "query": "подтверждённые факты"\n}')
    en = _detail_view(
        'search_memory',
        '{"query": "confirmed facts"}',
        locale='en',
    )

    assert ru.activity[0]['label'] == 'Поиск в памяти'
    assert ru.activity[0]['kind'] == 'memory'
    assert 'подтверждённые факты' not in ru.activity[0]['label']
    assert ru.activity[0]['preview_quote'] == ''
    assert ru.activity[0]['preview_title'] == ''
    assert en.activity[0]['label'] == 'Memory search'
    assert en.activity[0]['kind'] == 'memory'


def test_step_labels_for_web_search_and_public_document() -> None:
    """Веб-поиск и страница получают человеческие названия без URL."""
    web = _detail_view('search_public_web', '{"query": "Python"}')
    document = _detail_view(
        'fetch_public_document',
        '{"url": "https://Example.COM/page/secret-42?token=hidden", "purpose": "research"}',
    )

    assert web.activity[0]['label'] == 'Поиск в интернете'
    assert web.activity[0]['kind'] == 'search'
    assert document.activity[0]['label'] == 'Страница открыта'
    assert document.activity[0]['preview_kind'] == 'page'
    assert document.activity[0]['preview_title'] == 'example.com'
    assert document.activity[0]['preview_source'] == 'Страница'
    assert 'secret-42' not in json.dumps(
        [document.activity[0][key] for key in ('label', 'preview_title', 'preview_quote', 'preview_line')],
        ensure_ascii=False,
    )
    assert 'token' not in document.activity[0]['preview_title']
    assert document.activity[0]['kind'] == 'web'


def test_step_label_is_operation_without_raw_document_ids() -> None:
    """Документ подписан операцией; сырые id не попадают в превью."""
    document_id = _detail_view('read_document', '{"document_id": "doc-secret-456"}')

    assert document_id.activity[0]['label'] == 'Документ прочитан'
    assert document_id.activity[0]['preview_kind'] == 'document'
    assert document_id.activity[0]['preview_title'] == 'Документ'
    assert 'doc-secret-456' not in document_id.activity[0]['preview_line']
    assert document_id.activity[0]['kind'] == 'document'


def test_step_label_falls_back_on_missing_broken_json_and_unknown_tool() -> None:
    """Нет/битые аргументы и неизвестный инструмент дают локализованную подпись."""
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

    assert missing.activity[0]['label'] == 'Поиск в памяти'
    assert missing.activity[0]['kind'] == 'memory'
    assert broken.activity[0]['label'] == 'Поиск в памяти'
    assert numeric.activity[0]['label'] == 'Поиск в памяти'
    assert unknown.activity[0]['label'] == 'Действие'
    assert unknown.activity[0]['kind'] == 'generic'
    assert 'mystery_tool' not in unknown.activity[0]['label']


def test_plain_result_preview_is_normalized_and_truncated_without_tags() -> None:
    """Обычный текст результата становится цитатой без разметки и переносов."""
    long_text = '<b>Первый</b> фрагмент\n' + 'очень длинный текст результата ' * 20
    view = _detail_view('mystery_tool', '{"query": "сырые аргументы"}', result_preview=long_text)

    row = view.activity[0]
    quote = row['preview_quote']
    assert row['preview_kind'] == 'text'
    assert row['preview_source'] == 'Фрагмент результата'
    assert quote.startswith('Первый фрагмент')
    assert quote.endswith('…')
    assert '<b>' not in quote
    assert '\n' not in quote
    assert len(quote) <= 240
    assert len(row['preview_line']) <= 96
    assert 'сырые аргументы' not in json.dumps(
        [row[key] for key in ('label', 'preview_title', 'preview_quote', 'preview_line')],
        ensure_ascii=False,
    )


def test_broken_json_result_does_not_leak_into_preview() -> None:
    """Битый или обрезанный JSON результата скрывается, а не показывается сырым."""
    view = _detail_view('mystery_tool', '{}', result_preview='{"status": "ok", "data": {"id": "secret-1"')

    row = view.activity[0]
    assert row['preview_kind'] == 'none'
    assert row['preview_quote'] == ''
    assert row['preview_title'] == ''
    assert row['preview_items'] == []
    assert row['preview_line'] == ''
    assert 'secret-1' not in json.dumps(
        [row[key] for key in ('label', 'preview_title', 'preview_subtitle', 'preview_quote', 'preview_line')],
        ensure_ascii=False,
    )


def test_empty_and_cancelled_outcomes_do_not_use_failed_wording() -> None:
    """`empty`, `cancelled` и `unknown` не получают формулировку «Не удалось …»."""
    empty = _detail_view('search_memory', '{}', outcome='empty')
    cancelled = _detail_view('search_public_web', '{}', outcome='cancelled')
    unknown = _detail_view('search_public_web', '{}', outcome='unknown')

    assert empty.activity[0]['label'] == 'В памяти совпадений нет'
    assert empty.activity[0]['preview_kind'] == 'none'
    assert 'Не удалось' not in empty.activity[0]['label']
    assert cancelled.activity[0]['label'] == 'Действие прервано'
    assert 'Не удалось' not in cancelled.activity[0]['label']
    assert unknown.activity[0]['label'] == 'Результат действия неизвестен'
    assert 'Не удалось' not in unknown.activity[0]['label']


def test_row_kinds_cover_mcp_document_subagent_and_generic() -> None:
    """Стабильный `kind` строки покрывает категории действия."""
    mcp = _detail_view('mcp__github__search_issues', '{}')
    document = _detail_view('read_document', '{"document_id": "doc-1"}')
    generic = _detail_view('custom_tool', '{}')
    delegation = ChatView(locale='ru')
    delegation.start_turn('проверь', run_id='run-1')
    delegation.apply(seq=0, kind=EventKind.DELEGATION_START, payload=_delegation_start())

    assert mcp.activity[0]['kind'] == 'mcp'
    assert document.activity[0]['kind'] == 'document'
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

    assert view.activity_hidden_count == 7
    assert view._hidden_label() == 'Показать все шаги (10)'


def _envelope_result(data: object) -> str:
    """JSON-envelope результата инструмента в форме ACI."""
    return json.dumps({'status': 'ok', 'data': data}, ensure_ascii=False)


def _preview_detail_view(
    tool: str,
    *,
    result_preview: str = '',
    args_preview: str = '{}',
    outcome: str = 'ok',
    result_truncated: bool = False,
    locale: str = 'ru',
    affects: str = '',
) -> ChatView:
    """Строка действия с `tool.detail` результата для проверки превью."""
    detail = {
        **_detail_payload(tool=tool, args_preview=args_preview, result_preview=result_preview),
        'result_truncated': result_truncated,
    }
    view = ChatView(locale=locale)
    view.start_turn('проверь', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', tool, affects=affects)),
            (EventKind.TOOL_RESULT, _result('c1', tool, outcome=outcome)),
            (EventKind.TOOL_DETAIL, detail),
        ],
    )
    return view


def _preview_fields(row: dict[str, object]) -> str:
    """Только поля превью строки: сырые args/result для совместимости не в счёте."""
    keys = (
        'label',
        'preview_kind',
        'preview_title',
        'preview_subtitle',
        'preview_quote',
        'preview_source',
        'preview_items',
        'preview_line',
        'preview_version',
    )
    return json.dumps([row[key] for key in keys], ensure_ascii=False)


def test_memory_preview_lists_safe_fragments_and_marks_truncation() -> None:
    """Поиск в памяти раскрывает записи без locator-ов и разметки."""
    result = _envelope_result(
        {
            'items': [
                {
                    'path': 'topics/launch.md',
                    'locator': 'memory:topics/launch.md@rev3',
                    'excerpt': '<b>Координировал</b>\nзапуск сервиса',
                },
                {
                    'path': 'MEMORY.md',
                    'locator': 'memory:MEMORY.md@rev3',
                    'excerpt': 'Развитие витрины данных',
                },
                {
                    'path': '12345678.md',
                    'locator': 'memory:12345678.md@rev3',
                    'excerpt': 'Третий фрагмент',
                },
                {
                    'path': 'fourth.md',
                    'locator': 'memory:fourth.md@rev3',
                    'excerpt': 'Лишний фрагмент',
                },
            ],
            'memory_revision': 3,
        }
    )
    view = _preview_detail_view('search_memory', result_preview=result, result_truncated=True)

    row = view.activity[0]
    assert row['label'] == 'Поиск в памяти'
    assert row['preview_kind'] == 'memory'
    assert row['preview_source'] == 'Из памяти'
    assert row['preview_truncated'] == '1'
    assert row['show_affects'] == '0'
    assert row['has_details'] == '1'
    items = row['preview_items']
    assert isinstance(items, list)
    assert len(items) == 3
    assert items[0] == {'label': 'launch', 'text': 'Координировал запуск сервиса'}
    assert items[1] == {'label': 'MEMORY', 'text': 'Развитие витрины данных'}
    assert items[2] == {'label': 'Память', 'text': 'Третий фрагмент'}
    assert row['preview_line'] == 'Координировал запуск сервиса'
    rendered = _preview_fields(row)
    assert 'locator' not in rendered
    assert '@rev3' not in rendered
    assert 'memory:' not in rendered
    assert '12345678' not in rendered
    assert '<b>' not in rendered


def test_memory_empty_outcome_has_no_invented_quotes() -> None:
    """Пустая выдача поиска памяти говорит «совпадений нет» и не показывает цитат."""
    view = _preview_detail_view(
        'search_memory',
        outcome='empty',
        result_preview=_envelope_result({'items': [{'path': 'MEMORY.md', 'excerpt': 'Не должно попасть'}]}),
    )

    row = view.activity[0]
    assert row['label'] == 'В памяти совпадений нет'
    assert row['preview_kind'] == 'none'
    assert row['preview_items'] == []
    assert row['preview_quote'] == ''
    assert row['preview_line'] == ''
    assert row['has_details'] == '0'
    assert 'Не должно попасть' not in _preview_fields(row)


def test_memory_plain_text_result_is_quoted_with_source() -> None:
    """Старая текстовая выдача памяти даёт цитату с подписью источника."""
    view = _preview_detail_view('search_memory', result_preview='Запуск платёжного сервиса\nи развитие витрины')

    row = view.activity[0]
    assert row['preview_kind'] == 'memory'
    assert row['preview_quote'] == 'Запуск платёжного сервиса и развитие витрины'
    assert row['preview_source'] == 'Из памяти'
    assert row['preview_line'] == 'Запуск платёжного сервиса и развитие витрины'
    assert row['has_details'] == '1'


def test_document_preview_shows_cover_fields_without_links_or_ids() -> None:
    """Документ показывает заголовок, формат и версию, но не тело и id."""
    result = _envelope_result(
        {
            'filename': 'secret_notes.docx',
            'mime_type': 'application/pdf',
            'version': 3,
            'text': 'Приватный текст документа',
            'artifact_ref': 'export:secret_notes.docx',
        }
    )
    view = _preview_detail_view(
        'read_document',
        result_preview=result,
        args_preview='{"document_id": "doc-secret", "version": 3, "format": "pdf"}',
    )

    row = view.activity[0]
    assert row['label'] == 'Документ прочитан'
    assert row['preview_kind'] == 'document'
    assert row['preview_title'] == 'Документ'
    assert row['preview_subtitle'] == 'PDF'
    assert row['preview_version'] == '3'
    assert row['preview_quote'] == ''
    assert row['preview_source'] == 'Документ'
    assert row['show_affects'] == '0'
    assert row['has_details'] == '1'
    rendered = _preview_fields(row)
    assert 'secret_notes' not in rendered
    assert 'doc-secret' not in rendered
    assert 'Приватный текст' not in rendered
    assert 'export:' not in rendered


def test_read_document_preview_is_document_cover_without_body() -> None:
    """Чтение документа даёт обложку и не цитирует тело."""
    result = _envelope_result(
        {
            'document_id': 'doc-secret',
            'filename': 'notes.pdf',
            'mime_type': 'application/pdf',
            'text': 'Приватный текст документа',
            'locator': 'chars:0-100',
        }
    )
    view = _preview_detail_view('read_document', result_preview=result)

    row = view.activity[0]
    assert row['label'] == 'Документ прочитан'
    assert row['preview_kind'] == 'document'
    assert row['preview_title'] == 'Документ'
    assert row['preview_subtitle'] == 'PDF'
    assert row['preview_quote'] == ''
    rendered = _preview_fields(row)
    assert 'doc-secret' not in rendered
    assert 'Приватный текст' not in rendered


def test_document_plain_text_result_is_quoted_as_fragment() -> None:
    """Старый текстовый результат документа становится фрагментом без структуры."""
    view = _preview_detail_view('read_document', result_preview='Текст документа сохранён без разметки')

    row = view.activity[0]
    assert row['preview_kind'] == 'document'
    assert row['preview_title'] == 'Документ'
    assert row['preview_quote'] == 'Текст документа сохранён без разметки'
    assert row['show_affects'] == '0'


def test_page_preview_uses_only_host_and_safe_text_fragment() -> None:
    """Страница показывает хост и короткий фрагмент текста без пути и query."""
    long_text = '<h1>Сводка</h1>\n' + 'Описание материала ' * 30
    result = _envelope_result(
        {
            'url': 'https://docs.example.com/page/secret-42?token=hidden',
            'final_url': 'https://docs.example.com/final/secret',
            'text': long_text,
            'content_hash': 'abc',
        }
    )
    view = _preview_detail_view('fetch_public_document', result_preview=result, result_truncated=True)

    row = view.activity[0]
    assert row['preview_kind'] == 'page'
    assert row['preview_title'] == 'docs.example.com'
    assert row['preview_source'] == 'Страница'
    assert row['preview_quote'].startswith('Сводка Описание материала')
    assert len(row['preview_quote']) <= 240
    assert row['preview_truncated'] == '1'
    assert row['show_affects'] == '0'
    rendered = _preview_fields(row)
    assert 'secret-42' not in rendered
    assert 'token' not in rendered
    assert 'content_hash' not in rendered


def test_subagent_kinds_and_labels_cover_known_roles() -> None:
    """Роль субагента определяется по имени; внутреннее имя в подпись не попадает."""
    cases = {
        'researcher': ('researcher', 'Проверка специалиста'),
        'general_purpose': ('researcher', 'Проверка специалиста'),
        'code_worker': ('code', 'Работа с кодом'),
        'data_analyst': ('data', 'Анализ данных'),
        'doc_analyst': ('doc', 'Анализ документов'),
        'integration_worker': ('integration', 'Помощь с сервисами'),
        'mystery_agent': ('default', 'Помощь специалиста'),
    }
    for name, (kind, label) in cases.items():
        view = ChatView(locale='ru')
        view.start_turn('проверь', run_id='run-1')
        view.apply(
            seq=0,
            kind=EventKind.DELEGATION_START,
            payload={'call_id': 'c1', 'subagent': name, 'scope': 'root'},
        )
        row = view.activity[0]
        assert row['subagent_kind'] == kind, name
        assert row['label'] == label, name
        assert row['show_affects'] == '0'
        assert name not in row['label']


def test_group_fields_describe_sample_problems_and_hidden_rows() -> None:
    """Группа сообщает выборку 3, оставшиеся проблемы и раскрытие."""
    view = ChatView(locale='ru')
    view.start_turn('много', run_id='run-1')
    events: list[tuple[EventKind, dict[str, object]]] = []
    for index in range(7):
        call_id = f'c{index}'
        events.append((EventKind.TOOL_START, _start(call_id, 'search_memory')))
        outcome = 'error' if index < 5 else 'ok'
        events.append(
            (
                EventKind.TOOL_RESULT,
                _result(call_id, 'search_memory', outcome=outcome, error_code='timeout' if outcome == 'error' else ''),
            )
        )
    _apply_all(view, events)
    group = view._current_group()
    header = view._group_header(group) if group is not None else {}

    assert group is not None
    assert [row['row_id'] for row in view.activity] == ['c2', 'c3', 'c4']
    assert group['single'] == '0'
    assert group['summary_kind'] == 'generic'
    assert group['has_details'] == '1'
    assert group['sample_label'] == 'Проблемы и последние шаги · 3 из 7'
    assert group['problems_note'] == 'Ещё проблем: 2'
    assert group['hidden_label'] == 'Показать все шаги (7)'
    assert header['single'] == '0'
    assert header['summary_kind'] == 'generic'
    assert header['has_details'] == '1'
    assert header['sample_label'] == 'Проблемы и последние шаги · 3 из 7'
    assert header['problems_note'] == 'Ещё проблем: 2'


def test_group_fields_for_recent_sample_and_single_step() -> None:
    """Без проблем выборка подписана «Последние N из M», одиночная группа знает kind."""
    view = ChatView(locale='ru')
    view.start_turn('много', run_id='run-1')
    for index in range(5):
        call_id = f'c{index}'
        view.apply(seq=index, kind=EventKind.TOOL_START, payload=_start(call_id, 'search_memory'))
        view.apply(seq=10 + index, kind=EventKind.TOOL_RESULT, payload=_result(call_id, 'search_memory'))
    group = view._current_group()

    assert group is not None
    assert [row['row_id'] for row in view.activity] == ['c2', 'c3', 'c4']
    assert group['sample_label'] == 'Последние 3 из 5'
    assert group['problems_note'] == ''
    assert group['single'] == '0'
    assert group['summary_kind'] == 'generic'
    assert group['hidden_label'] == 'Показать все шаги (5)'

    single = ChatView(locale='ru')
    single.start_turn('один', run_id='run-2')
    single.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
    single.apply(seq=1, kind=EventKind.TOOL_RESULT, payload=_result('c1', 'search_memory'))
    single_group = single._current_group()

    assert single_group is not None
    assert single_group['single'] == '1'
    assert single_group['summary_kind'] == 'memory'
    assert single_group['summary'] == 'Поиск в памяти'
    assert single_group['has_details'] == '1'
    assert single_group['sample_label'] == ''


def test_visible_rows_prefer_active_steps_before_recent_ones() -> None:
    """После проблем и ожидания выборка добирает активные строки, затем последние."""
    view = ChatView(locale='ru')
    view.start_turn('много', run_id='run-1')
    view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c0', 'search_public_web'))
    for index in range(1, 6):
        call_id = f'c{index}'
        view.apply(seq=index, kind=EventKind.TOOL_START, payload=_start(call_id, 'search_memory'))
        view.apply(seq=10 + index, kind=EventKind.TOOL_RESULT, payload=_result(call_id, 'search_memory'))

    assert [row['row_id'] for row in view.activity] == ['c0', 'c4', 'c5']
    assert view.activity_summary == 'Ищу в интернете…'
    assert view.activity_severity == 'running'
    assert view.activity_hidden_count == 3


def test_known_affects_show_provenance_only_when_preview_does_not_name_source() -> None:
    """Провенанс не дублирует источник в memory-превью и виден у обычного действия."""
    memory = _preview_detail_view(
        'search_memory',
        result_preview=_envelope_result({'items': [{'path': 'MEMORY.md', 'excerpt': 'Факт'}]}),
    )
    note = _preview_detail_view(
        'propose_memory_note',
        result_preview='{"status": "ok", "data": {}}',
        affects='memory',
    )

    memory_row = memory.activity[0]
    assert memory_row['preview_kind'] == 'memory'
    assert memory_row['show_affects'] == '0'
    assert memory_row['has_details'] == '1'
    note_row = note.activity[0]
    assert note_row['preview_kind'] == 'none'
    assert note_row['show_affects'] == '1'
    assert note_row['has_details'] == '1'


def test_terminal_run_statuses_drive_summary_without_counts_or_duration() -> None:
    """Терминальные статусы дают человеческую сводку и честную тональность."""
    cases = [
        (RunStatus.CANCELLED.value, 'Остановлено', 'Остановлено', 'unknown'),
        (RunStatus.INTERRUPTED.value, 'Выполнение прервано', 'Прервано', 'unknown'),
        (RunStatus.FAILED.value, 'Выполнение завершилось ошибкой', 'Ошибка', 'error'),
        (RunStatus.DEGRADED.value, 'Завершено с ограничениями', 'С ограничениями', 'warn'),
    ]
    for status, summary, short, severity in cases:
        view = ChatView(locale='ru')
        view.start_turn('проверь', run_id='run-1')
        view.apply(seq=0, kind=EventKind.TOOL_START, payload=_start('c1', 'search_memory'))
        view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': status})

        assert view.activity_summary == summary, status
        assert view.activity_summary_short == short, status
        assert view.activity_severity == severity, status
        assert 'Шаг' not in view.activity_summary, status
        assert 'повтор' not in view.activity_summary, status


def test_empty_activity_summary_for_running_accepted_and_idle() -> None:
    """Без строк сводка говорит о подготовке/обработке, а покой остаётся пустым."""
    from src.ui_reflex.projection.chat_format import _activity_summary  # noqa: PLC0415 - проверка сводки без строк

    assert _activity_summary([], status=RunStatus.RUNNING.value, waiting=False, locale='ru') == (
        'Обрабатываю запрос…',
        'Обрабатываю…',
        'running',
    )
    assert _activity_summary([], status=RunStatus.ACCEPTED.value, waiting=False, locale='ru') == (
        'В очереди на выполнение',
        'В очереди',
        'running',
    )
    assert _activity_summary([], status=RunStatus.COMPLETED.value, waiting=False, locale='ru') == ('', '', 'idle')


def test_failed_action_summary_names_last_error_reason() -> None:
    """Сводка проблем берёт причину последнего сбоя, а не общий текст."""
    view = ChatView(locale='ru')
    view.start_turn('проверь', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'fetch_public_document')),
            (
                EventKind.TOOL_RESULT,
                _result('c1', 'fetch_public_document', outcome='error', error_code='timeout'),
            ),
            (EventKind.TOOL_START, _start('c2', 'search_public_web')),
            (
                EventKind.TOOL_RESULT,
                _result('c2', 'search_public_web', outcome='error', error_code='source_unavailable'),
            ),
        ],
    )

    assert view.activity_severity == 'error'
    assert view.activity_summary == 'Не удалось выполнить: источник недоступен'
    assert view.activity_summary_short == 'Сбой: источник недоступен'


def test_unknown_outcome_summary_is_error_without_duration_or_retry() -> None:
    """Неизвестный исход write-вызова не выдаётся за успех и не считает попытки."""
    view = ChatView(locale='ru')
    view.start_turn('подтверди', run_id='run-1')
    _apply_all(
        view,
        [
            (EventKind.TOOL_START, _start('c1', 'propose_support_issue')),
            (
                EventKind.TOOL_RESULT,
                _result('c1', 'propose_support_issue', outcome='unknown', error_code='unknown_outcome', attempt=2),
            ),
        ],
    )

    assert view.activity_severity == 'error'
    assert view.activity_summary == 'Результат действия неизвестен'
    assert view.activity_summary_short == 'Результат неизвестен'
    assert 'повтор' not in view.activity_summary
    assert 'Шаг' not in view.activity_summary
