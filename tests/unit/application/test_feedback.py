"""Оценки ответов: best-effort аннотация Phoenix не влияет на сценарий."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

import pytest

from src.application.conversations.dto import ConversationRecord, MessageFeedbackRecord, MessageRecord
from src.application.conversations.feedback import RateAssistantMessageUseCase
from src.application.errors import InvalidCommandError, NotFoundError

if TYPE_CHECKING:
    from src.application.conversations.ports import ConversationRepositoryPort

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_USER = 'usr_owner'
_CONVERSATION = 'conv-1'
_RUN = 'run-1'
_TRACE = 'a' * 32


class _Conversations:
    """Минимальный ACL-репозиторий разговоров для сценария оценки."""

    def __init__(self, *, conversation: ConversationRecord, message: MessageRecord | None) -> None:
        self._conversation = conversation
        self._message = message

    async def get(self, conversation_id: str) -> ConversationRecord | None:
        return self._conversation if conversation_id == self._conversation.conversation_id else None

    async def get_message_by_run(self, run_id: str, *, role: str) -> MessageRecord | None:
        if self._message is None or role != self._message.role or run_id != self._message.run_id:
            return None
        return self._message


class _FeedbackStore:
    """In-memory оценки с журналом операций."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], MessageFeedbackRecord] = {}
        self.deleted: list[tuple[str, str, str]] = []

    async def upsert(self, feedback: MessageFeedbackRecord, *, now: datetime) -> MessageFeedbackRecord:
        self.items[(feedback.conversation_id, feedback.run_id)] = feedback
        return feedback

    async def delete(self, *, conversation_id: str, run_id: str, user_id: str) -> None:
        self.deleted.append((conversation_id, run_id, user_id))
        self.items.pop((conversation_id, run_id), None)

    async def list_for_conversation(self, *, conversation_id: str, user_id: str) -> dict[str, int]:
        return {
            run_id: item.rating
            for (stored_conversation, run_id), item in self.items.items()
            if stored_conversation == conversation_id and item.user_id == user_id
        }


class _TraceLookup:
    """Lookup trace_id с настраиваемым значением или ошибкой."""

    def __init__(self, trace_id: str | None = _TRACE, *, error: Exception | None = None) -> None:
        self.trace_id = trace_id
        self.error = error
        self.calls: list[str] = []

    async def get_trace_id(self, run_id: str) -> str | None:
        self.calls.append(run_id)
        if self.error is not None:
            raise self.error
        return self.trace_id


class _Annotator:
    """Аннотатор, запоминающий только переданные аргументы."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def annotate(self, *, trace_id: str, run_id: str, rating: int) -> None:
        self.calls.append({'trace_id': trace_id, 'run_id': run_id, 'rating': rating})
        if self.error is not None:
            raise self.error


def _conversation() -> ConversationRecord:
    return ConversationRecord(conversation_id=_CONVERSATION, user_id=_USER, thread_id=_CONVERSATION)


def _message(
    *, conversation_id: str = _CONVERSATION, role: Literal['user', 'assistant'] = 'assistant'
) -> MessageRecord:
    return MessageRecord(
        conversation_id=conversation_id,
        message_id=f'{_RUN}:{role}',
        run_id=_RUN,
        role=role,
        content='Текст ответа ассистента',
    )


def _use_case(
    *,
    conversations: _Conversations | None = None,
    feedback: _FeedbackStore | None = None,
    lookup: _TraceLookup | None = None,
    annotator: _Annotator | None = None,
) -> RateAssistantMessageUseCase:
    resolved_conversations: Any = conversations or _Conversations(conversation=_conversation(), message=_message())
    return RateAssistantMessageUseCase(
        conversations=cast('ConversationRepositoryPort', resolved_conversations),
        feedback=feedback or _FeedbackStore(),
        clock=lambda: _NOW,
        annotator=annotator,
        trace_lookup=lookup,
    )


@pytest.mark.parametrize(
    ('rating', 'stored_rating'),
    [(1, 1), (-1, -1), (0, 0)],
    ids=['like', 'dislike', 'cleared'],
)
async def test_rate_persists_and_annotates_with_allowlisted_args(rating: int, stored_rating: int) -> None:
    """Оценка сохраняется/снимается и уходит в аннотатор только с тремя полями."""
    store = _FeedbackStore()
    lookup = _TraceLookup()
    annotator = _Annotator()
    use_case = _use_case(feedback=store, lookup=lookup, annotator=annotator)

    returned = await use_case.execute(
        user_id=_USER,
        conversation_id=_CONVERSATION,
        run_id=_RUN,
        rating=rating,
    )

    assert returned == stored_rating
    assert lookup.calls == [_RUN]
    assert annotator.calls == [{'trace_id': _TRACE, 'run_id': _RUN, 'rating': stored_rating}]
    assert set(annotator.calls[0]) == {'trace_id', 'run_id', 'rating'}
    if rating == 0:
        assert store.items == {}
        assert store.deleted == [(_CONVERSATION, _RUN, _USER)]
    else:
        assert store.items[(_CONVERSATION, _RUN)].rating == rating


async def test_failed_ownership_or_message_check_does_not_annotate() -> None:
    """Чужая оценка и отсутствующий ответ отклоняются до аннотатора."""
    lookup = _TraceLookup()
    annotator = _Annotator()
    use_case = _use_case(lookup=lookup, annotator=annotator)

    with pytest.raises(NotFoundError):
        await use_case.execute(user_id='usr_other', conversation_id=_CONVERSATION, run_id=_RUN, rating=1)
    with pytest.raises(NotFoundError):
        await use_case.execute(user_id=_USER, conversation_id=_CONVERSATION, run_id='run-missing', rating=1)
    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id=_USER, conversation_id=_CONVERSATION, run_id=_RUN, rating=2)

    assert lookup.calls == []
    assert annotator.calls == []


async def test_foreign_conversation_message_does_not_annotate() -> None:
    """Ответ, привязанный к другому разговору, не оценивается и не аннотируется."""
    conversations = _Conversations(
        conversation=_conversation(),
        message=_message(conversation_id='conv-other'),
    )
    lookup = _TraceLookup()
    annotator = _Annotator()
    use_case = _use_case(conversations=conversations, lookup=lookup, annotator=annotator)

    with pytest.raises(NotFoundError):
        await use_case.execute(user_id=_USER, conversation_id=_CONVERSATION, run_id=_RUN, rating=1)

    assert lookup.calls == []
    assert annotator.calls == []


async def test_missing_trace_skips_annotation_but_keeps_rating() -> None:
    """Запуск без сохранённого trace_id не вызывает HTTP-аннотацию."""
    store = _FeedbackStore()
    lookup = _TraceLookup(trace_id=None)
    annotator = _Annotator()
    use_case = _use_case(feedback=store, lookup=lookup, annotator=annotator)

    returned = await use_case.execute(user_id=_USER, conversation_id=_CONVERSATION, run_id=_RUN, rating=1)

    assert returned == 1
    assert store.items[(_CONVERSATION, _RUN)].rating == 1
    assert lookup.calls == [_RUN]
    assert annotator.calls == []


@pytest.mark.parametrize(
    ('lookup_error', 'annotator_error'),
    [(RuntimeError('lookup failed'), None), (None, RuntimeError('annotation failed'))],
    ids=['lookup-error', 'annotator-error'],
)
async def test_annotation_errors_are_swallowed_with_warning(
    caplog: pytest.LogCaptureFixture,
    lookup_error: Exception | None,
    annotator_error: Exception | None,
) -> None:
    """Сбой lookup или аннотатора не меняет оценку и логирует только error_type."""
    store = _FeedbackStore()
    lookup = _TraceLookup(error=lookup_error)
    annotator = _Annotator(error=annotator_error)
    use_case = _use_case(feedback=store, lookup=lookup, annotator=annotator)

    with caplog.at_level(logging.WARNING, logger='src.application.conversations.feedback'):
        returned = await use_case.execute(user_id=_USER, conversation_id=_CONVERSATION, run_id=_RUN, rating=-1)

    assert returned == -1
    assert store.items[(_CONVERSATION, _RUN)].rating == -1
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__.get('error_type') == 'RuntimeError'
    assert _USER not in warnings[0].getMessage()
    assert 'Текст ответа' not in warnings[0].getMessage()


async def test_without_annotation_dependencies_use_case_still_works() -> None:
    """Конструктор без annotator/lookup сохраняет прежнее поведение."""
    store = _FeedbackStore()
    use_case = RateAssistantMessageUseCase(
        conversations=cast(
            'ConversationRepositoryPort',
            _Conversations(conversation=_conversation(), message=_message()),
        ),
        feedback=store,
        clock=lambda: _NOW,
    )

    assert await use_case.execute(user_id=_USER, conversation_id=_CONVERSATION, run_id=_RUN, rating=1) == 1
    assert store.items[(_CONVERSATION, _RUN)].rating == 1
