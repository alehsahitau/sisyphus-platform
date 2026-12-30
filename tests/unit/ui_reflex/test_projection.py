"""Тесты чистых правил отображения Reflex-чата (без запуска Reflex)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.approvals.dto import Proposal, approval_status_text
from src.application.events import EventKind, RunStatus
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.projection import (
    ChatView,
    approval_view,
    decision_history_view,
    proposal_queue_view,
    run_status_label,
    run_view,
)

_USER = 'usr_1'


def _proposal() -> Proposal:
    """Собрать durable-предложение для карточки."""
    return Proposal(
        proposal_id='prop-1',
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        profile_id=_USER,
        section='mcp_tool',
        before_text='',
        after_text='Новое.',
        rationale='точнее',
        base_version=2,
        proposal_hash='hash-1',
        batch_id='batch-1',
        action_index=0,
        created_at=datetime(2026, 10, 28, tzinfo=UTC),
        updated_at=datetime(2026, 10, 28, tzinfo=UTC),
    )


def test_start_turn_keeps_history_and_resets_pause() -> None:
    """Новый ход добавляет сообщение пользователя и сбрасывает старые карточки."""
    view = ChatView()
    view.start_turn('Первый', run_id='run-1')
    view.approvals.append({'proposal_id': 'old'})

    view.start_turn('Второй', run_id='run-2')

    assert [message['text'] for message in view.messages] == ['Первый', 'Второй']
    assert view.approvals == []
    assert view.run_id == 'run-2'
    assert view.status == RunStatus.ACCEPTED.value
    assert view.is_stopped is False


def test_deltas_accumulate_and_final_replaces_draft() -> None:
    """Дельты дописываются в одно сообщение, финал заменяет черновик."""
    view = ChatView()

    view.apply(seq=0, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Чер'})
    view.apply(seq=1, kind=EventKind.MESSAGE_DELTA, payload={'text': 'новик'})
    view.apply(seq=2, kind=EventKind.MESSAGE_FINAL, payload={'text': 'Финал.'})

    assistant = [message for message in view.messages if message['role'] == 'assistant']
    assert len(assistant) == 1
    assert assistant[0]['text'] == 'Финал.'
    assert view.cursor == 2


def test_reasoning_delta_accumulates_and_collapses_on_answer() -> None:
    """Рассуждения копятся в ходе, видны до ответа и сворачиваются первым токеном."""
    view = ChatView()
    view.start_turn('вопрос', run_id='run-1')

    view.apply(seq=0, kind=EventKind.REASONING_DELTA, payload={'text': 'думаю'})
    view.apply(seq=1, kind=EventKind.REASONING_DELTA, payload={'text': ' дальше'})

    assistant = next(message for message in view.messages if message['role'] == 'assistant')
    thinking = next(item for item in view.timeline if item.get('role') == 'assistant')
    assert assistant['reasoning'] == 'думаю дальше'
    assert thinking['reasoning'] == 'думаю дальше'
    assert thinking['reasoning_collapsed'] == '0'

    view.apply(seq=2, kind=EventKind.MESSAGE_DELTA, payload={'text': 'Ответ'})

    answered = next(item for item in view.timeline if item.get('role') == 'assistant')
    assert answered['reasoning'] == 'думаю дальше'
    assert answered['reasoning_collapsed'] == '1'


def test_cursor_is_monotonic() -> None:
    """Повторное/старое событие не откатывает курсор."""
    view = ChatView()

    view.apply(seq=5, kind=EventKind.RUN_STATUS, payload={'status': 'running'})
    view.apply(seq=3, kind=EventKind.RUN_STATUS, payload={'status': 'running'})

    assert view.cursor == 5


def test_approval_resolved_renders_receipt_and_clears_cards() -> None:
    """`approval.resolved` снимает решённые карточки и даёт строку-квитанцию в ленте."""
    # Arrange
    view = ChatView(locale='ru')
    cards = {'prop-1': approval_view(_proposal())}
    view.apply(seq=0, kind=EventKind.APPROVAL_REQUESTED, payload={'proposal_ids': ['prop-1']}, proposals=cards)

    # Act
    view.apply(
        seq=1,
        kind=EventKind.APPROVAL_RESOLVED,
        payload={
            'proposal_ids': ['prop-1'],
            'decisions': {'prop-1': 'approve'},
            'agent_id': 'assistant',
        },
    )

    # Assert
    assert view.approvals == []
    receipts = [item for item in view.timeline if item['kind'] == 'receipt']
    assert len(receipts) == 1
    assert receipts[0]['tone'] == 'approved'
    assert receipts[0]['label'] == 'Решение: подтверждено'


def test_single_rejected_receipt_has_no_counter() -> None:
    """Одиночный отказ квитируется без счётчика, поля квитанции сохраняются."""
    # Arrange
    view = ChatView(locale='ru')
    view.run_id = 'run-1'

    # Act
    view.apply(
        seq=0,
        kind=EventKind.APPROVAL_RESOLVED,
        payload={
            'proposal_ids': ['prop-1'],
            'decisions': {'prop-1': 'reject'},
            'agent_id': 'assistant',
        },
    )

    # Assert
    receipt = next(item for item in view.timeline if item['kind'] == 'receipt')
    assert receipt == {
        'kind': 'receipt',
        'receipt_id': 'run-1:prop-1',
        'run_id': 'run-1',
        'index': '',
        'label': 'Решение: отклонено',
        'detail': '',
        'tone': 'rejected',
    }


def test_batch_receipt_keeps_counters() -> None:
    """Batch из двух решений сохраняет счётчик в квитанции."""
    # Arrange
    view = ChatView(locale='ru')
    view.run_id = 'run-1'

    # Act
    view.apply(
        seq=0,
        kind=EventKind.APPROVAL_RESOLVED,
        payload={
            'proposal_ids': ['prop-1', 'prop-2'],
            'decisions': {'prop-1': 'approve', 'prop-2': 'approve'},
            'agent_id': 'assistant',
        },
    )

    # Assert
    receipt = next(item for item in view.timeline if item['kind'] == 'receipt')
    assert receipt['label'] == 'Решение: подтверждено (2)'
    assert receipt['tone'] == 'approved'
    assert receipt['receipt_id'] == 'run-1:prop-1,prop-2'
    assert receipt['run_id'] == 'run-1'


def test_approval_resolved_receipt_is_localized_in_english() -> None:
    """Английская локаль показывает английскую квитанцию и смешанный batch."""
    view = ChatView(locale='en')
    view.run_id = 'run-1'

    view.apply(
        seq=0,
        kind=EventKind.APPROVAL_RESOLVED,
        payload={
            'proposal_ids': ['prop-1', 'prop-2'],
            'decisions': {'prop-1': 'approve', 'prop-2': 'reject'},
            'agent_id': 'assistant',
        },
    )

    receipt = next(item for item in view.timeline if item['kind'] == 'receipt')
    assert receipt['label'] == 'Decision: approved (1) · rejected (1)'
    assert 'Подтверждено' not in receipt['label']


def test_approval_resolved_receipt_is_deduplicated() -> None:
    """Повтор квитанции того же batch'а (checkpoint resume) не дублирует строку."""
    view = ChatView()
    view.run_id = 'run-1'
    payload = {
        'proposal_ids': ['prop-1'],
        'decisions': {'prop-1': 'reject'},
        'agent_id': 'assistant',
    }

    view.apply(seq=0, kind=EventKind.APPROVAL_RESOLVED, payload=payload)
    view.apply(seq=1, kind=EventKind.APPROVAL_RESOLVED, payload=payload)

    assert len([item for item in view.timeline if item['kind'] == 'receipt']) == 1


def test_approval_receipts_from_events_restore_journal_rows() -> None:
    """Гидратация после reload восстанавливает семантические квитанции из журнала."""
    from src.application.runs.dto import RunEventRecord  # noqa: PLC0415 - ленивый импорт DTO журнала
    from src.ui_reflex.projection.chat import approval_receipts_from_events  # noqa: PLC0415 - публичная функция

    events = [
        RunEventRecord(
            run_id='run-1',
            seq=4,
            event_id='e4',
            kind=EventKind.APPROVAL_RESOLVED,
            payload={
                'proposal_ids': ['prop-1'],
                'decisions': {'prop-1': 'approve'},
                'agent_id': 'assistant',
            },
        )
    ]

    receipts = approval_receipts_from_events(events, run_id='run-1', locale='en')

    assert receipts == [
        {
            'receipt_id': 'run-1:prop-1',
            'run_id': 'run-1',
            'agent_id': 'assistant',
            'approved': '1',
            'rejected': '0',
            'proposal_ids': 'prop-1',
        }
    ]


def test_approval_cards_are_deduplicated_and_removed() -> None:
    """Карточки не дублируются при replay; решение убирает карточку."""
    view = ChatView()
    cards = {'prop-1': approval_view(_proposal())}

    view.apply(seq=0, kind=EventKind.APPROVAL_REQUESTED, payload={'proposal_ids': ['prop-1']}, proposals=cards)
    view.apply(seq=1, kind=EventKind.APPROVAL_REQUESTED, payload={'proposal_ids': ['prop-1']}, proposals=cards)

    assert [item['proposal_id'] for item in view.approvals] == ['prop-1']
    view.remove_approval('prop-1')
    assert view.approvals == []


def test_missing_proposal_produces_notice() -> None:
    """Если proposal не загрузился, пользователь видит объяснение, а не пустоту."""
    view = ChatView()

    view.apply(seq=0, kind=EventKind.APPROVAL_REQUESTED, payload={'proposal_ids': ['prop-x']}, proposals={})

    assert view.approvals == []
    assert 'Не удалось загрузить' in view.notice


def test_terminal_states_map_to_stop_and_notice() -> None:
    """Терминальные статусы останавливают polling и дают понятное сообщение."""
    view = ChatView()

    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.FAILED.value, 'error': {'code': 'x', 'message': 'Сбой провайдера'}},
    )
    assert view.status == RunStatus.FAILED.value
    assert view.notice == CATALOGS['ru']['errors.internal']
    assert 'Сбой провайдера' not in view.notice
    assert view.is_stopped is True

    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.CANCELLED.value})
    assert view.status == RunStatus.CANCELLED.value
    assert view.notice == CATALOGS['ru']['chat.notice.cancelled']

    view.apply(seq=2, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.AWAITING_DECISION.value})
    assert view.is_stopped is True
    assert view.notice == CATALOGS['ru']['chat.status_awaiting_decision']


def test_terminal_error_localizes_code_reason_and_hides_server_message() -> None:
    """Ошибка терминала: локализованный код + подсказка по причине, без сырого текста."""
    provider = ChatView(locale='ru')
    provider.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={
            'status': RunStatus.FAILED.value,
            'error': {
                'code': 'provider_unavailable',
                'message': 'Провайдер недоступен',
                'details': {'reason': 'invalid_key'},
            },
        },
    )
    assert provider.notice == (
        f'{CATALOGS["ru"]["errors.provider_unavailable"]} '
        f'{CATALOGS["ru"]["error_reasons.provider_unavailable_invalid_key"]}'
    )
    assert 'Провайдер недоступен' not in provider.notice

    expired = ChatView(locale='en')
    expired.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.FAILED.value, 'error': {'code': 'approval_expired', 'message': 'Истекло'}},
    )
    assert expired.notice == (
        f'{CATALOGS["en"]["errors.approval_expired"]} {CATALOGS["en"]["error_hints.approval_expired"]}'
    )

    cancelled = ChatView(locale='en')
    cancelled.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.FAILED.value, 'error': {'code': 'cancelled', 'message': 'Отменён'}},
    )
    assert cancelled.notice == CATALOGS['en']['errors.cancelled']


def test_terminal_error_without_code_falls_back_to_generic() -> None:
    """Ошибка без машинного кода не показывает произвольный серверный текст."""
    view = ChatView(locale='en')

    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.FAILED.value, 'error': {'message': 'Серверный текст'}},
    )

    assert view.notice == CATALOGS['en']['errors.internal']
    assert 'Серверный текст' not in view.notice


def test_terminal_final_text_is_rendered() -> None:
    """`final_text` из terminal-события не теряется, если дельты не сохранялись."""
    view = ChatView()

    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.COMPLETED.value, 'final_text': 'Готовый ответ.'},
    )

    assert view.messages[-1] == {
        'role': 'assistant',
        'text': 'Готовый ответ.',
        'caveat': '',
        'run_id': '',
        'rating': '0',
    }


def test_approval_status_text_localizes_receipt_and_pending_tail() -> None:
    """Квитанция решения локализуется на UI: русский, английский и хвост ожидания."""
    assert (
        approval_status_text(
            'chat.approval.receipt_tool_applied',
            locale='ru',
        )
        == 'Вызов внешнего инструмента подтверждён.'
    )
    assert (
        approval_status_text(
            'chat.approval.receipt_tool_applied',
            locale='en',
        )
        == 'External tool call approved.'
    )
    english = approval_status_text(
        'chat.approval.receipt_tool_rejected',
        pending=True,
        locale='en',
    )
    assert 'отклонён' not in english
    assert english.endswith('Wait for decisions on the remaining cards.')


def test_approval_view_contains_server_side_values() -> None:
    """Карточка строится по серверным `after_text/base_version`, а не по payload модели."""
    card = approval_view(_proposal())

    assert card == {
        'proposal_id': 'prop-1',
        'kind': 'mcp_tool',
        'kind_label': 'внешний инструмент',
        'tool': '',
        'rationale': 'точнее',
        'after_text': 'Новое.',
        'base_version': 'v2',
        'origin_subagent': '',
        'issue_title': '',
        'issue_repo': '',
        'issue_labels': '',
    }


def test_approval_view_exposes_subagent_origin() -> None:
    """Карточка показывает, что вопрос пришёл от субагента, а не от родителя."""
    proposal = _proposal()

    card = approval_view(replace(proposal, origin_subagent='web_researcher'))

    assert card['origin_subagent'] == 'web_researcher'
    assert (
        proposal_queue_view(replace(proposal, origin_subagent='web_researcher'))['origin_subagent'] == 'web_researcher'
    )


def test_unknown_kind_keeps_machine_string_as_label() -> None:
    """Неизвестный вид не локализуется придуманной подписью: код остаётся собой."""
    proposal = replace(_proposal(), evidence={'kind': 'future_kind'})

    card = approval_view(proposal)

    assert card['kind'] == 'future_kind'
    assert card['kind_label'] == 'future_kind'
    assert decision_history_view(proposal)['kind_label'] == 'future_kind'


def test_client_guard_rejects_empty_token() -> None:
    """Пустой client_token — клиент заведомо недоступен (цикл не запускается)."""
    from src.ui_reflex.chat.follow import _client_alive  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    assert _client_alive('') is False


def test_approval_ids_are_extracted_from_events() -> None:
    """ID предложений собираются из `approval.requested` без дублей."""
    from src.application.runs.dto import RunEventRecord  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from src.ui_reflex.chat.hitl import approval_ids  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    records = [
        RunEventRecord(
            run_id='run-1',
            seq=0,
            event_id='e0',
            kind=EventKind.APPROVAL_REQUESTED,
            payload={'proposal_ids': ['prop-1', 'prop-1', 'prop-2']},
        ),
        RunEventRecord(
            run_id='run-1',
            seq=1,
            event_id='e1',
            kind=EventKind.MESSAGE_DELTA,
            payload={'text': 'x'},
        ),
    ]

    assert approval_ids(records) == {'prop-1', 'prop-2'}


def test_start_turn_resets_cursor_for_new_run() -> None:
    """Новый run начинает seq с 0: старый курсор не должен пропускать его события."""
    view = ChatView(cursor=42, run_id='old-run')

    view.start_turn('Новый вопрос', run_id='new-run')

    assert view.cursor == -1
    assert view.run_id == 'new-run'


def test_terminal_clears_approvals_except_awaiting_decision() -> None:
    """После failed/cancelled карточки не остаются кликабельными."""
    card = {'proposal_id': 'prop-1', 'section': 'summary'}
    view = ChatView(approvals=[dict(card)])

    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.FAILED.value})
    assert view.approvals == []

    view = ChatView(approvals=[dict(card)])
    view.apply(seq=1, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.AWAITING_DECISION.value})
    assert [item['proposal_id'] for item in view.approvals] == ['prop-1']


def test_todos_updated_replaces_plan_and_skips_empty_items() -> None:
    """`todos.updated` — снимок целиком; пустые строки в план не попадают."""
    view = ChatView()

    view.apply(
        seq=0,
        kind=EventKind.TODOS_UPDATED,
        payload={
            'todos': [
                {'content': 'Собрать факты', 'status': 'completed'},
                {'content': '  ', 'status': 'pending'},
                {'content': 'Предложить правку', 'status': 'in_progress'},
            ]
        },
    )

    assert view.todos == [
        {'content': 'Собрать факты', 'status': 'completed'},
        {'content': 'Предложить правку', 'status': 'in_progress'},
    ]

    view.apply(seq=1, kind=EventKind.TODOS_UPDATED, payload={'todos': []})
    assert view.todos == []


def test_start_turn_clears_previous_plan() -> None:
    """План прошлого хода не залипает: новый ход начинается с пустой панели."""
    view = ChatView(todos=[{'content': 'Старый шаг', 'status': 'pending'}])

    view.start_turn('Новый вопрос', run_id='run-2')

    assert view.todos == []


def test_proposal_queue_view_adds_run_context() -> None:
    """Карточка «Сегодня» содержит контекст запуска и аргументы вызова."""
    card = proposal_queue_view(_proposal())

    assert card['proposal_id'] == 'prop-1'
    assert card['run_id'] == 'run-1'
    assert card['conversation_id'] == 'conv-1'
    assert card['created_at'] == '28.10 00:00'
    assert card['kind'] == 'mcp_tool'
    assert card['after_text'] == 'Новое.'


def test_run_view_marks_active_and_terminal_runs() -> None:
    """История различает активный и терминальный запуск."""
    from src.application.runs.dto import RunRecord  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    created = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
    active = run_view(
        RunRecord(
            run_id='run-active',
            conversation_id='conv-1',
            thread_id='conv-1',
            user_id=_USER,
            agent_id='assistant',
            status=RunStatus.RUNNING,
            created_at=created,
        )
    )
    failed = run_view(
        RunRecord(
            run_id='run-failed',
            conversation_id='conv-2',
            thread_id='conv-2',
            user_id=_USER,
            agent_id='assistant',
            status=RunStatus.FAILED,
            created_at=created,
            finished_at=created,
            error_code='provider_unavailable',
            error_message='Сбой провайдера',
        )
    )

    assert active['is_active'] == '1'
    assert active['needs_resume'] == '0'
    assert active['agent_id'] == 'assistant'
    assert active['agent_label'] == CATALOGS['ru']['agent_labels.assistant']
    assert active['status_label'] == 'выполняется'
    assert failed['is_active'] == '0'
    assert failed['status_label'] == 'ошибка'
    assert failed['needs_resume'] == '0'
    assert failed['detail'] == CATALOGS['ru']['errors.provider_unavailable']
    assert 'Сбой провайдера' not in failed['detail']
    assert failed['finished_at'] == '28.10 12:00'
    legacy = run_view(
        RunRecord(
            run_id='run-legacy',
            conversation_id='conv-4',
            thread_id='conv-4',
            user_id=_USER,
            agent_id='agent',
            status=RunStatus.FAILED,
            created_at=created,
            error_message='Старый серверный текст',
        ),
        locale='en',
    )
    assert legacy['detail'] == CATALOGS['en']['errors.internal']
    assert 'Старый серверный текст' not in legacy['detail']
    assert legacy['agent_label'] == CATALOGS['en']['agent_labels.default']
    assert (
        run_view(
            RunRecord(
                run_id='run-paused',
                conversation_id='conv-3',
                thread_id='conv-3',
                user_id=_USER,
                agent_id='agent',
                status=RunStatus.AWAITING_DECISION,
                created_at=created,
            ),
            needs_resume=True,
        )['needs_resume']
        == '1'
    )


def test_run_view_shortens_run_id_and_marks_pending_decision() -> None:
    """Строка запуска не отдаёт полный id как текст и знает, чего ждёт запуск."""
    from src.application.runs.dto import RunRecord  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    created = datetime(2026, 11, 15, 6, 29, tzinfo=UTC)
    record = RunRecord(
        run_id='e08f5c96a2f04dc39623e615e2bfab96',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
        status=RunStatus.AWAITING_DECISION,
        created_at=created,
    )

    row = run_view(record, conversation_title='Разбор задачи')

    assert row['run_id'] == 'e08f5c96a2f04dc39623e615e2bfab96'
    assert row['run_id_short'] == 'e08f5c96…'
    assert row['agent_label'] == CATALOGS['ru']['agent_labels.assistant']
    assert row['status_tone'] == 'warning'
    assert row['is_hitl'] == '1'
    assert row['is_active'] == '1'
    assert row['created_at'] == '15.11 06:29'
    # Короткий id не должен съедать символы у идентификаторов короче префикса.
    assert run_view(replace(record, run_id='run-1'))['run_id_short'] == 'run-1'
    assert run_view(replace(record, status=RunStatus.COMPLETED))['status_tone'] == 'success'
    assert run_view(replace(record, status=RunStatus.FAILED))['status_tone'] == 'danger'
    assert run_view(replace(record, status=RunStatus.COMPLETED))['is_hitl'] == '0'
    # Записанные решения без продолжения worker'ом — тоже ожидание HITL.
    assert run_view(replace(record, status=RunStatus.RUNNING), needs_resume=True)['is_hitl'] == '1'


def test_degraded_status_is_reported_as_limited_not_truncated() -> None:
    """`degraded` — не всегда усечение: пользователь видит «с ограничениями»."""
    assert run_status_label(RunStatus.DEGRADED) == 'с ограничениями'
    # Accepted без свободного слота — это очередь, а не старт исполнения.
    assert run_status_label(RunStatus.ACCEPTED) == 'подготовка'


def test_degraded_notice_translates_machine_reason() -> None:
    """Машинный код причины не попадает в текст для пользователя."""
    view = ChatView()
    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.DEGRADED.value, 'degraded_reason': 'required_tool_unavailable'},
    )

    assert 'required_tool_unavailable' not in view.notice
    assert 'обязательных проверок' in view.notice


def test_degraded_history_write_failure_names_the_real_cause() -> None:
    """`history_write_failed` — сбой записи истории, а не предохранитель."""
    view = ChatView(locale='ru')

    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.DEGRADED.value, 'degraded_reason': 'history_write_failed'},
    )

    assert 'журнале запуска' in view.notice
    assert 'предохранител' not in view.notice.lower()
    assert 'часть работы не выполнена' not in view.notice


def test_degraded_history_write_failure_is_translated_in_english() -> None:
    """Та же причина в EN-локали называет журнал запуска, а не safeguard."""
    view = ChatView(locale='en')

    view.apply(
        seq=0,
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.DEGRADED.value, 'degraded_reason': 'history_write_failed'},
    )

    assert 'run log' in view.notice
    assert 'safeguard' not in view.notice.lower()


def test_unknown_terminal_status_is_failed_not_success() -> None:
    """Неизвестный статус от нового продюсера — сбой, а не «готов»."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    view = ChatView(locale='ru')
    view.start_turn('вопрос', run_id='run-unknown-status')

    view.apply(seq=0, kind=EventKind.RUN_TERMINAL, payload={'status': 'paused'})

    assert view.status == RunStatus.FAILED.value
    assert view.is_stopped is True
    assert run_status_label(view.status) != 'готов'
    warnings = [item for item in _parse_json_lines(buf) if item['message'] == 'проекция: неизвестный статус запуска']
    assert warnings, 'неизвестный статус должен оставить WARNING'
    assert warnings[-1]['level'] == 'WARNING'
    assert warnings[-1]['raw_status'] == 'paused'
    assert warnings[-1]['run_id'] == 'run-unknown-status'


def test_pruned_deltas_do_not_look_like_a_lost_event() -> None:
    """Пропуск номеров от удалённых дельт — не WARNING: иначе шумит каждый запуск."""
    # Arrange: дельты расходуют `seq`, но удаляются при терминале (TRANSIENT_EVENT_KINDS).
    clear_log_context()
    buf, _ = _capture_json_logs()
    view = ChatView(locale='ru')
    view.start_turn('вопрос', run_id='run-gap')

    # Act: журнал после терминала приходит с пропусками 1..14.
    view.apply(seq=0, kind=EventKind.RUN_ACCEPTED, payload={'status': RunStatus.ACCEPTED.value})
    view.apply(seq=15, kind=EventKind.MESSAGE_FINAL, payload={'text': 'ответ'})
    view.apply(seq=16, kind=EventKind.RUN_TERMINAL, payload={'status': RunStatus.COMPLETED.value})

    # Assert: событие применено, а пропуск остался диагностикой, не ошибкой.
    assert view.status == RunStatus.COMPLETED.value
    assert view.messages[-1]['text'] == 'ответ'
    records = _parse_json_lines(buf)
    gaps = [item for item in records if item['message'] == 'проекция: пропуск в нумерации событий']
    assert gaps, records
    assert {item['level'] for item in gaps} == {'DEBUG'}
    assert gaps[0]['missing'] == 14
    assert gaps[0]['run_id'] == 'run-gap'


def test_support_issue_card_keeps_server_title_body_and_repo() -> None:
    """Карточка обращения не превращается в diff документа и показывает реальный issue."""
    proposal = replace(
        _proposal(),
        section='support_issue',
        before_text='',
        after_text='<!-- sisyphus-op:abc -->\nbody',
        rationale='[failed] agent: internal',
        evidence={
            'kind': 'support_issue',
            'title': '[failed] agent: internal',
            'repo': 'owner/repo',
            'labels': ['support'],
        },
    )

    card = approval_view(proposal)
    history = decision_history_view(proposal)

    assert card['kind'] == 'support_issue'
    assert card['issue_title'] == '[failed] agent: internal'
    assert card['issue_repo'] == 'owner/repo'
    assert card['issue_labels'] == 'support'
    assert history['kind'] == 'support_issue'
    assert history['section'] == '[failed] agent: internal'
