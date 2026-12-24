# ty: ignore[invalid-argument-type]
"""DTO-сериализаторы: allow-list и ISO-время с offset."""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.approvals.dto import Proposal, ProposalStatus
from src.application.conversations.dto import ConversationForkView, ConversationRecord, MessageRecord
from src.application.events import EventEnvelope, EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.ui_reflex.api.dto import (
    iso_datetime,
    serialize_conversation,
    serialize_conversation_fork,
    serialize_event,
    serialize_message,
    serialize_proposal,
    serialize_run,
)


def _run(**overrides: object) -> RunRecord:
    base = {
        'run_id': 'r-1',
        'conversation_id': 'c-1',
        'thread_id': 'thread-secret',
        'user_id': 'u-1',
        'agent_id': 'assistant',
        'status': RunStatus.COMPLETED,
        'provider': 'mistral',
        'model': 'mistral-small',
        'required_credentials': ('llm:mistral',),
        'idempotency_key': 'key-secret',
        'attempt': 3,
        'leased_by': 'worker-secret',
        'resume_payload': {'secret': 'x'},
        'created_at': datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        'updated_at': datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
    }
    base.update(overrides)
    return RunRecord(**base)


def test_serialize_run_never_emits_internal_fields() -> None:
    """Run DTO отдаёт allow-list и `required_credentials`, но не секреты/lease."""
    payload = serialize_run(_run())

    assert payload['run_id'] == 'r-1'
    assert payload['status'] == 'completed'
    assert payload['required_credentials'] == ['llm:mistral']
    for forbidden in (
        'thread_id',
        'user_id',
        'resume_payload',
        'leased_by',
        'attempt',
        'idempotency_key',
        'command_fingerprint',
    ):
        assert forbidden not in payload


def test_serialize_proposal_never_emits_owner_or_batch_internals() -> None:
    """Proposal DTO скрывает владельца и служебные поля batch'а."""
    payload = serialize_proposal(
        Proposal(
            proposal_id='p-1',
            run_id='r-1',
            conversation_id='c-1',
            user_id='u-1',
            profile_id='pf-1',
            section='summary',
            before_text='a',
            after_text='b',
            rationale='why',
            base_version=1,
            proposal_hash='hash',
            batch_id='batch',
            action_index=4,
            status=ProposalStatus.PENDING,
            tool_call_id='tool-secret',
        )
    )

    assert payload['proposal_id'] == 'p-1'
    assert payload['status'] == 'pending'
    for forbidden in ('user_id', 'profile_id', 'tool_call_id', 'batch_id', 'action_index'):
        assert forbidden not in payload


def test_serialize_event_matches_event_envelope_to_dict() -> None:
    """`serialize_event` повторяет `EventEnvelope.to_dict` один-в-один."""
    envelope = EventEnvelope(
        event_id='e-0',
        run_id='r-1',
        conversation_id='c-1',
        seq=0,
        kind=EventKind.RUN_ACCEPTED,
        payload={'status': 'accepted'},
    )
    record = RunEventRecord(
        run_id='r-1',
        seq=0,
        event_id='e-0',
        kind=EventKind.RUN_ACCEPTED,
        payload={'status': 'accepted'},
    )

    assert serialize_event(record, conversation_id='c-1') == envelope.to_dict()


def test_serialize_message_and_conversation_hide_owner() -> None:
    """Message/Conversation DTO не отдают `user_id`/`thread_id`."""
    message = serialize_message(
        MessageRecord(
            conversation_id='c-1',
            message_id='m-1',
            run_id='r-1',
            role='user',
            content='Привет',
            seq=1,
            created_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        )
    )
    conversation = serialize_conversation(
        ConversationRecord(
            conversation_id='c-1',
            user_id='u-1',
            thread_id='thread-secret',
            title='Разговор',
            created_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        )
    )

    assert message['message_id'] == 'm-1'
    assert 'conversation_id' not in message
    assert conversation['conversation_id'] == 'c-1'
    assert 'user_id' not in conversation
    assert 'thread_id' not in conversation


def test_naive_datetime_is_serialized_as_utc() -> None:
    """Naive-время трактуется как UTC и получает offset."""
    payload = serialize_run(_run(created_at=datetime(2026, 12, 10, 9, 0)))  # noqa: DTZ001 - тест naive-времени

    assert payload['created_at'] == '2026-12-10T09:00:00+00:00'


def test_public_iso_datetime_helper_handles_none_and_aware_values() -> None:
    """Единый публичный helper сохраняет `None` и offset осознанного времени."""
    assert iso_datetime(None) is None
    assert iso_datetime(datetime(2026, 12, 10, 9, 0, tzinfo=UTC)) == '2026-12-10T09:00:00+00:00'


def test_serialize_fork_view_hides_source_ids_and_serializes_time() -> None:
    """Сводка ветки отдаёт только тему, выдержку, счётчик и время."""
    payload = serialize_conversation_fork(
        ConversationForkView(
            source_title='Исходный',
            source_excerpt='Ответ',
            message_count=4,
            created_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC),
        )
    )

    assert payload == {
        'source_title': 'Исходный',
        'source_excerpt': 'Ответ',
        'message_count': 4,
        'created_at': '2026-12-10T09:00:00+00:00',
    }
    assert serialize_conversation_fork(None) is None
