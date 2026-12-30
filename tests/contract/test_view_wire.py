"""Wire-контракт серверной view-модели: allow-list, ключи и golden-снимок.

Golden-файл копируется в репозиторий тонкого клиента: изменение формы DTO без
повышения `view_schema_version` ломает рендерер, поэтому фиксируется явно.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.read_models import ConversationSnapshot
from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.ui_reflex.api import view as view_module
from src.ui_reflex.api.dto import API_VERSION
from src.ui_reflex.api.limits import DEFAULT_CONVERSATION_PAGE, DEFAULT_EVENT_PAGE, MAX_JSON_BODY_BYTES
from src.ui_reflex.api.writes.limits import MAX_DECISION_COMMENT_CHARS, MAX_WRITE_FIELD_CHARS
from src.ui_reflex.projection import ACTIVITY_LIMIT, MAX_ARGS_PREVIEW, MAX_CARD_TEXT, MAX_RESULT_PREVIEW

_FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'view_model'
_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

_TOP_LEVEL = frozenset(
    {
        'ok',
        'schema_version',
        'protocol_version',
        'view_cursor',
        'locale',
        'conversation',
        'fork',
        'run_status',
        'stream',
        'queue',
        'todos',
        'history',
        'truncated',
        'timeline',
        'background_tasks',
    }
)
_RUN_STATUS = frozenset(
    {
        'run_id',
        'status',
        'status_label',
        'status_tone',
        'active',
        'terminal',
        'notice',
        'answer_caveat',
        'required_credentials',
    }
)
_STREAM = frozenset({'run_id', 'message_key', 'text_sha256', 'chars'})
_MESSAGE = frozenset(
    {'kind', 'key', 'message_id', 'run_id', 'role', 'seq', 'text', 'caveat', 'streaming', 'created_at'}
)
_ACTIVITY = frozenset({'kind', 'key', 'run_id', 'summary', 'summary_short', 'severity', 'hidden_count', 'rows'})
_ROW = frozenset(
    {
        'kind',
        'key',
        'call_id',
        'tool_id',
        'label',
        'status',
        'status_label',
        'detail',
        'duration',
        'duration_ms',
        'attempts',
        'attempts_label',
        'is_problem',
        'affects',
        'args_preview',
        'result_preview',
        'args_truncated',
        'result_truncated',
        'preview_format',
        'server_label',
        'scope',
    }
)
_SUBAGENT_ROW = _ROW | {'subagent', 'card_status', 'card_status_label', 'content', 'reasoning', 'reasoning_collapsed'}
_APPROVAL = frozenset(
    {
        'kind',
        'key',
        'proposal_id',
        'run_id',
        'card_kind',
        'kind_label',
        'title',
        'section',
        'section_label',
        'rationale',
        'origin_subagent',
        'details',
    }
)
_APPROVAL_MCP_TOOL = _APPROVAL | {
    'server_label',
    'operation',
    'args_text',
    'args_truncated',
    'risk',
    'risk_label',
    'not_instruction',
}
_DETAIL = frozenset({'label', 'value', 'format'})


def _event(seq: int, kind: EventKind, payload: dict[str, Any]) -> RunEventRecord:
    return RunEventRecord(run_id='r-1', seq=seq, event_id=f'e-{seq}', kind=kind, payload=payload)


def _canonical_snapshot() -> tuple[ConversationSnapshot, tuple[RunEventRecord, ...]]:
    """Разговор со всей лентой: сообщения, шаги, субагент, план и две карточки."""
    conversation = ConversationRecord(
        conversation_id='c-1',
        user_id='u-1',
        thread_id='thread-secret',
        title='Разговор',
        agent_id='assistant',
        created_at=_NOW,
        updated_at=_NOW,
    )
    messages = (
        MessageRecord(
            conversation_id='c-1',
            message_id='m-1',
            run_id='r-1',
            role='user',
            content='Проверь задачу',
            seq=41,
            created_at=_NOW,
        ),
        MessageRecord(
            conversation_id='c-1',
            message_id='m-2',
            run_id='r-0',
            role='assistant',
            content='Готово',
            caveat='Не удалось проверить: память.',
            seq=42,
            created_at=_NOW,
        ),
    )
    run = RunRecord(
        run_id='r-1',
        conversation_id='c-1',
        thread_id='thread-secret',
        user_id='u-1',
        agent_id='assistant',
        status=RunStatus.AWAITING_DECISION,
        last_seq=9,
        required_credentials=('llm:openai',),
        resume_payload={'secret': 'x'},
        created_at=_NOW,
        updated_at=_NOW,
    )
    proposals = (
        Proposal(
            proposal_id='p-1',
            run_id='r-1',
            conversation_id='c-1',
            user_id='u-1',
            profile_id='pf-1',
            section='support_issue',
            before_text='',
            after_text='Тело обращения',
            rationale='Обращение в поддержку',
            base_version=0,
            proposal_hash='d2a0c1e2f3a4b5c6d7e8f9a0b1c2d3e4',
            action_index=1,
            batch_id='batch',
            status=ProposalStatus.PENDING,
            evidence={
                'kind': 'support_issue',
                'title': 'Ошибка запуска',
                'repo': 'owner/repo',
                'labels': ['support'],
            },
        ),
        Proposal(
            proposal_id='p-2',
            run_id='r-1',
            conversation_id='c-1',
            user_id='u-1',
            profile_id='pf-1',
            section='mcp_tool',
            before_text='',
            after_text='{\n  "title": "Баг"\n}',
            rationale='Вызов внешнего инструмента',
            base_version=0,
            proposal_hash='aa11bb22cc33dd44ee55ff66aa77bb88',
            action_index=2,
            batch_id='batch',
            status=ProposalStatus.PENDING,
            evidence={'kind': 'mcp_tool', 'tool': 'mcp__github__create_issue', 'args_sha256': 'a', 'args_keys': []},
        ),
    )
    journal = (
        _event(0, EventKind.RUN_ACCEPTED, {'status': RunStatus.RUNNING.value}),
        _event(
            1,
            EventKind.TOOL_START,
            {
                'call_id': 'c1',
                'tool': 'search_memory',
                'scope': 'root',
                'attempt': 1,
                'affects': 'memory',
                'server_label': '',
            },
        ),
        _event(
            2,
            EventKind.TOOL_RESULT,
            {
                'call_id': 'c1',
                'tool': 'search_memory',
                'scope': 'root',
                'attempt': 1,
                'outcome': 'ok',
                'duration_ms': 300,
                'error_code': '',
                'retry': 'none',
                'affects': 'memory',
                'server_label': '',
            },
        ),
        _event(
            3,
            EventKind.TOOL_DETAIL,
            {
                'call_id': 'c1',
                'tool': 'search_memory',
                'args_preview': '{"query": "план"}',
                'result_preview': 'память',
                'args_truncated': False,
                'result_truncated': True,
                'preview_format': 'json',
            },
        ),
        _event(
            4,
            EventKind.DELEGATION_START,
            {'call_id': 'c2', 'subagent': 'researcher', 'scope': 'root'},
        ),
        _event(
            5,
            EventKind.DELEGATION_STATUS,
            {'call_id': 'c2', 'subagent': 'researcher', 'status': 'complete'},
        ),
        _event(
            6,
            EventKind.DELEGATION_RESULT,
            {
                'call_id': 'c2',
                'subagent': 'researcher',
                'scope': 'root',
                'outcome': 'ok',
                'duration_ms': 120,
                'error_code': '',
            },
        ),
        _event(
            7,
            EventKind.TODOS_UPDATED,
            {'todos': [{'content': 'Проверить задачу', 'status': 'in_progress'}]},
        ),
        _event(8, EventKind.APPROVAL_REQUESTED, {'proposal_ids': ['p-1', 'p-2']}),
    )
    snapshot = ConversationSnapshot(
        conversation=conversation,
        messages=messages,
        has_more_messages=True,
        next_before_seq=7,
        message_seq=42,
        active_run=run,
        latest_run=run,
        events=journal,
        next_seq=8,
        pending_proposals=proposals,
        queue_count=1,
    )
    return snapshot, journal


def _canonical_body(locale: str = 'ru') -> dict[str, Any]:
    """Собрать view для golden-снимка из фиксированного разговора."""
    snapshot, journal = _canonical_snapshot()
    body, _cursor = view_module.assemble_view(
        snapshot=snapshot,
        journal=journal,
        terminal=None,
        message_limit=DEFAULT_CONVERSATION_PAGE,
        locale=locale,
    )
    return body


def _dump_capabilities() -> dict[str, Any]:
    return view_module.capabilities_payload()


def test_view_top_level_keys_are_allowlisted() -> None:
    """Верхний уровень view не расширяется молча."""
    assert set(_canonical_body()) == _TOP_LEVEL
    assert set(_canonical_body()['run_status']) == _RUN_STATUS
    assert set(_canonical_body()['stream']) == _STREAM


def test_message_activity_and_approval_dtos_have_stable_keys() -> None:
    """У каждого вида элемента ленты свой закрытый набор ключей."""
    timeline = _canonical_body()['timeline']
    messages = [item for item in timeline if item['kind'] == 'message']
    activities = [item for item in timeline if item['kind'] == 'activity']
    approvals = [item for item in timeline if item['kind'] == 'approval']

    assert messages
    assert activities
    assert approvals
    assert all(set(item) == _MESSAGE for item in messages)
    assert all(set(item) == _ACTIVITY for item in activities)
    rows = activities[0]['rows']
    assert {item['kind'] for item in rows} == {'tool', 'subagent'}
    for row in rows:
        assert set(row) == (_SUBAGENT_ROW if row['kind'] == 'subagent' else _ROW)
    by_kind = {item['card_kind']: item for item in approvals}
    assert set(by_kind['support_issue']) == _APPROVAL
    assert set(by_kind['mcp_tool']) == _APPROVAL_MCP_TOOL
    assert all(set(detail) == _DETAIL for item in approvals for detail in item['details'])


def test_view_never_contains_user_thread_secrets_or_resume_payload() -> None:
    """В тело view не попадают владелец, контекст графа и секреты запуска."""
    text = json.dumps(_canonical_body(), ensure_ascii=False)

    for forbidden in ('thread-secret', 'resume_payload', 'run_secrets', '"user_id"'):
        assert forbidden not in text


def test_capabilities_versions_match_constants() -> None:
    """Версии протокола и схемы — те же константы, что проверяет сервер."""
    payload = _dump_capabilities()

    assert payload['api_version'] == API_VERSION
    assert payload['protocol_version'] == view_module.PROTOCOL_VERSION
    assert payload['view_schema_version'] == view_module.VIEW_SCHEMA_VERSION
    assert payload['locales'] == ['ru', 'en']
    assert payload['auth'] == {'schemes': ['bearer', 'cookie'], 'requires_principal': True}


def test_capabilities_limits_reuse_owner_constants() -> None:
    """Лимиты в capabilities берутся у владельцев, а не объявляются второй копией."""
    limits = _dump_capabilities()['limits']

    assert limits['activity_rows'] == ACTIVITY_LIMIT
    assert limits['card_text_chars'] == MAX_CARD_TEXT
    assert limits['tool_args_preview_chars'] == MAX_ARGS_PREVIEW
    assert limits['tool_result_preview_chars'] == MAX_RESULT_PREVIEW
    assert limits['conversation_page_default'] == DEFAULT_CONVERSATION_PAGE
    assert limits['event_page_default'] == DEFAULT_EVENT_PAGE
    assert limits['json_body_bytes'] == MAX_JSON_BODY_BYTES
    assert limits['decision_comment_chars'] == MAX_DECISION_COMMENT_CHARS
    assert limits['write_field_chars'] == MAX_WRITE_FIELD_CHARS
    assert limits['view_messages_max'] == view_module.VIEW_MESSAGES_MAX
    assert limits['view_events_max'] == view_module.VIEW_EVENTS_MAX


def test_message_with_citations_exposes_closed_refs_in_view_only_when_present() -> None:
    """`citations` сообщения попадают во view только при непустых валидных ссылках."""
    snapshot, journal = _canonical_snapshot()
    messages = list(snapshot.messages)
    messages[1] = MessageRecord(
        conversation_id=messages[1].conversation_id,
        message_id=messages[1].message_id,
        run_id=messages[1].run_id,
        role=messages[1].role,
        content=messages[1].content,
        caveat=messages[1].caveat,
        seq=messages[1].seq,
        created_at=messages[1].created_at,
        metadata={
            'citations': [
                {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev2', 'status': 'confirmed'},
                {'kind': 'memory', 'ref': 'memory:MEMORY.md@rev2', 'status': 'confirmed', 'text': 'PII'},
            ]
        },
    )
    with_refs = ConversationSnapshot(
        conversation=snapshot.conversation,
        messages=tuple(messages),
        has_more_messages=snapshot.has_more_messages,
        next_before_seq=snapshot.next_before_seq,
        message_seq=snapshot.message_seq,
        active_run=snapshot.active_run,
        latest_run=snapshot.latest_run,
        events=snapshot.events,
        next_seq=snapshot.next_seq,
        pending_proposals=snapshot.pending_proposals,
        queue_count=snapshot.queue_count,
    )

    body, _cursor = view_module.assemble_view(
        snapshot=with_refs,
        journal=journal,
        terminal=None,
        message_limit=DEFAULT_CONVERSATION_PAGE,
        locale='ru',
    )

    messages_view = [item for item in body['timeline'] if item['kind'] == 'message']
    assert messages_view[1]['citations'] == [{'kind': 'memory', 'ref': 'memory:MEMORY.md@rev2', 'status': 'confirmed'}]
    assert set(messages_view[1]) == _MESSAGE | {'citations'}
    assert 'citations' not in messages_view[0]


def test_view_schema_version_is_one() -> None:
    """Схема view и протокол начинаются с версии 1."""
    body = _canonical_body()

    assert body['schema_version'] == 1
    assert body['protocol_version'] == 1
    assert body['schema_version'] == _dump_capabilities()['view_schema_version']


def test_view_cursor_is_deterministic_for_same_snapshot() -> None:
    """Курсор — чистая функция снимка: одинаковый вход даёт одинаковый ETag."""
    snapshot, journal = _canonical_snapshot()

    first, first_cursor = view_module.assemble_view(snapshot=snapshot, journal=journal, locale='ru')
    second, second_cursor = view_module.assemble_view(snapshot=snapshot, journal=journal, locale='ru')

    assert first == second
    assert first_cursor == second_cursor
    assert first_cursor.startswith('v1:')
    assert first['view_cursor'] == first_cursor


def test_golden_view_fixture_matches_serializer() -> None:
    """Golden-файл совпадает с сериализатором: форма DTO не дрейфует."""
    expected = json.loads((_FIXTURES / 'view_ru.json').read_text(encoding='utf-8'))
    capabilities = json.loads((_FIXTURES / 'capabilities.json').read_text(encoding='utf-8'))

    assert _canonical_body() == expected
    assert _dump_capabilities() == capabilities
