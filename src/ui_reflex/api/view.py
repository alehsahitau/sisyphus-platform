"""Серверная view-модель разговора для тонкого клиента (стратегия a2).

Редукцию выполняет сервер: подписи, diff, маскированные превью и локализованные
оговорки собираются здесь, клиент только рисует. Web продолжает жить на
проекции/state — view это отдельный additive HTTP-контракт.

Правила отображения импортируются только через публичный путь
`src.ui_reflex.projection`: раскладка модулей внутри пакета может меняться,
контракт импорта — нет.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.application.citations import citations_from_metadata
from src.application.errors import InvalidCommandError
from src.application.runs.queue import MAX_QUEUED_MESSAGE_CHARS, MAX_QUEUED_MESSAGES
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.application.shared.query_limits import MAX_CONVERSATION_PAGE, MAX_EVENT_PAGE
from src.application.subagent_tasks.common import BACKGROUND_TASKS_WINDOW
from src.application.tool_events import sanitize_server_label, split_mcp_tool
from src.infrastructure.logging import get_logger
from src.ui_reflex.api.dto import (
    API_VERSION,
    iso_datetime,
    serialize_background_task,
    serialize_conversation,
    serialize_conversation_fork,
)
from src.ui_reflex.api.limits import DEFAULT_CONVERSATION_PAGE, DEFAULT_EVENT_PAGE, MAX_JSON_BODY_BYTES
from src.ui_reflex.api.writes.limits import MAX_DECISION_COMMENT_CHARS, MAX_WRITE_FIELD_CHARS
from src.ui_reflex.i18n import DEFAULT_LOCALE, LOCALES, resolve
from src.ui_reflex.projection import (
    ACTIVITY_LIMIT,
    MAX_ARGS_PREVIEW,
    MAX_CARD_TEXT,
    MAX_RESULT_PREVIEW,
    RUN_STATUS_TONES,
    STOP_STATUSES,
    ChatView,
    approval_view,
    background_tasks_state_key,
    run_status_label,
    terminal_restore_notice,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.approvals.dto import Proposal
    from src.application.conversations.dto import ConversationState, MessageRecord, RunRef
    from src.application.conversations.read_models import ConversationSnapshot
    from src.application.conversations.snapshot import GetConversationSnapshotQuery
    from src.application.conversations.state import GetConversationStateQuery
    from src.application.runs.dto import (
        ConversationRunState,
        RunEventRecord,
        RunRecord,
        TerminalRun,
    )
    from src.application.runs.queries import GetConversationRunQuery, GetRunSnapshotQuery
    from src.application.subagent_tasks.dto import SubagentTaskView
    from src.application.subagent_tasks.queries import ListSubagentTasksQuery

__all__ = [
    'PROTOCOL_VERSION',
    'VIEW_EVENTS_MAX',
    'VIEW_MESSAGES_MAX',
    'VIEW_SCHEMA_VERSION',
    'ViewResult',
    'assemble_view',
    'build_view',
    'capabilities_payload',
    'etag_value',
    'view_locale',
]

_log = get_logger(__name__)

#: Версия протокола: ломающее изменение маршрута, auth или набора эндпоинтов.
PROTOCOL_VERSION = 1

#: Версия схемы view: удаление/переименование/смена типа поля.
VIEW_SCHEMA_VERSION = 1

#: Размер страницы истории не больше общего предела истории.
VIEW_MESSAGES_MAX = MAX_CONVERSATION_PAGE

#: Предел переигрываемого журнала активного запуска: защита от гигантского run.
VIEW_EVENTS_MAX = 5000

#: Статус пункта плана → ключ подписи; неизвестный статус отдаётся как есть.
_TODO_STATUS_KEYS: dict[str, str] = {
    'pending': 'chat.activity.todo_pending',
    'in_progress': 'chat.activity.todo_in_progress',
    'completed': 'chat.activity.todo_completed',
}

#: Класс риска MCP-инструмента: producer его не пишет, поэтому MVP отдаёт `unknown`.
_RISK_CLASSES: frozenset[str] = frozenset({'read', 'write', 'destructive'})

#: Управляющие последовательности терминала и bidi-override. `\n`, `\t`, `\r`
#: сохраняются: это разметка Markdown-текста, а не управление терминалом.
_CONTROL = re.compile(
    r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?'  # OSC
    r'|\x1b[P^_][^\x1b]*(?:\x1b\\)?'  # DCS/PM/APC/SOS
    r'|\x1b\[[0-?]*[ -/]*[@-~]'  # CSI
    r'|\x1b[@-_]'  # прочие двухсимвольные ESC
    r'|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]'  # C0/C1 кроме \t \n \r
    r'|[\u200e\u200f\u202a-\u202e\u2066-\u2069]'  # bidi-переопределения
)


@dataclass(frozen=True, slots=True)
class ViewResult:
    """Результат сборки view: `304` без тела либо полный ответ с ETag."""

    status: int
    cursor: str
    body: dict[str, Any] | None = None


def capabilities_payload() -> dict[str, Any]:
    """Машинный контракт сервера: версии, локали, лимиты и фичи.

    Значения лимитов импортируются у владельцев: вторая копия разошлась бы с
    фактическим рендером и валидацией запросов.
    """
    return {
        'ok': True,
        'api_version': API_VERSION,
        'protocol_version': PROTOCOL_VERSION,
        'view_schema_version': VIEW_SCHEMA_VERSION,
        'locales': list(LOCALES),
        'auth': {'schemes': ['bearer', 'cookie'], 'requires_principal': True},
        'limits': {
            'turn_prompt_chars': MAX_TURN_PROMPT_CHARS,
            'queue_message_chars': MAX_QUEUED_MESSAGE_CHARS,
            'queued_messages': MAX_QUEUED_MESSAGES,
            'decision_comment_chars': MAX_DECISION_COMMENT_CHARS,
            'write_field_chars': MAX_WRITE_FIELD_CHARS,
            'json_body_bytes': MAX_JSON_BODY_BYTES,
            'conversation_page_default': DEFAULT_CONVERSATION_PAGE,
            'conversation_page_max': MAX_CONVERSATION_PAGE,
            'event_page_default': DEFAULT_EVENT_PAGE,
            'event_page_max': MAX_EVENT_PAGE,
            'view_messages_max': VIEW_MESSAGES_MAX,
            'view_events_max': VIEW_EVENTS_MAX,
            'activity_rows': ACTIVITY_LIMIT,
            'card_text_chars': MAX_CARD_TEXT,
            'tool_args_preview_chars': MAX_ARGS_PREVIEW,
            'tool_result_preview_chars': MAX_RESULT_PREVIEW,
        },
        'features': {
            'view_models': True,
            'turn_queue': True,
            'steer': True,
            'cancel': True,
            'hitl_decisions': True,
            'idempotent_turns': True,
            'tokens': True,
            'locale_query': True,
            'background_tasks': True,
            'sse': True,
        },
    }


def etag_value(cursor: str) -> str:
    """Strong ETag: значение курсора в кавычках."""
    return f'"{cursor}"'


def view_locale(raw: str | None, principal_locale: str | None) -> str:
    """Выбрать язык view: явный query, иначе язык аккаунта, иначе RU.

    Raises:
        InvalidCommandError: Если `locale` задан явно и не поддерживается.
    """
    if raw:
        if raw not in LOCALES:
            raise InvalidCommandError(
                'Язык интерфейса не поддерживается.',
                details={'reason': 'invalid_locale', 'locale': raw},
            )
        return raw
    if principal_locale and principal_locale in LOCALES:
        return principal_locale
    return DEFAULT_LOCALE


def clamp_message_limit(raw: int) -> int:
    """Привести размер страницы истории к `1..VIEW_MESSAGES_MAX`."""
    return max(1, min(raw, VIEW_MESSAGES_MAX))


async def build_view(  # noqa: PLR0913 - запросы передаются явно, чтобы не тянуть composition root
    *,
    conversation_id: str,
    actor_user_id: str,
    locale: str,
    message_limit: int,
    if_none_match: str,
    state_query: GetConversationStateQuery,
    snapshot_query: GetConversationSnapshotQuery,
    run_query: GetConversationRunQuery,
    run_snapshot_query: GetRunSnapshotQuery,
    background_tasks_query: ListSubagentTasksQuery | None = None,
) -> ViewResult:
    """Собрать view разговора владельца либо подтвердить совпадение курсора.

    Сначала читается короткое состояние: совпавший `If-None-Match` отвечает
    `304` без сборки ленты. Иначе полный view собирается из одного снимка
    `REPEATABLE READ`, а недостающий хвост активного журнала дочитывается
    страницами до `VIEW_EVENTS_MAX`.

    Raises:
        InvalidCommandError: Пустой путь/actor.
        NotFoundError: Разговор чужой, отсутствует или удалён.
    """
    limit = clamp_message_limit(message_limit)
    state = await state_query.execute(conversation_id=conversation_id, actor_user_id=actor_user_id)
    background_tasks_key = background_tasks_state_key(state)
    cursor = state_cursor(state, locale)
    if _matches_etag(if_none_match, cursor):
        _log.debug(
            'api: view не изменился',
            extra={'conversation_id': conversation_id, 'locale': locale, 'status': 304},
        )
        return ViewResult(status=304, cursor=cursor)

    snapshot = await snapshot_query.execute(
        conversation_id=conversation_id,
        actor_user_id=actor_user_id,
        message_limit=limit,
        event_limit=MAX_EVENT_PAGE,
        after_seq=-1,
    )
    journal, truncated = await _complete_journal(
        snapshot,
        actor_user_id=actor_user_id,
        run_snapshot_query=run_snapshot_query,
    )
    terminal = await _terminal_run(snapshot, actor_user_id=actor_user_id, run_query=run_query)
    background_tasks = await _load_background_tasks(
        background_tasks_query,
        actor_user_id=actor_user_id,
        conversation_id=conversation_id,
    )
    body, cursor = assemble_view(
        snapshot=snapshot,
        journal=journal,
        truncated=truncated,
        terminal=terminal,
        message_limit=limit,
        locale=locale,
        background_tasks=background_tasks,
        background_tasks_key=background_tasks_key,
        now=datetime.now(tz=UTC),
    )
    _log.debug(
        'api: view собран',
        extra={
            'conversation_id': conversation_id,
            'run_id': _run_id_of(body),
            'locale': locale,
            'messages': len(snapshot.messages),
            'events': len(journal),
            'truncated': truncated,
        },
    )
    return ViewResult(status=200, cursor=cursor, body=body)


def state_cursor(state: ConversationState, locale: str) -> str:
    """Курсор по короткому состоянию: дешёвый precheck до полной сборки."""
    return _cursor(
        conversation_id=state.conversation_id,
        locale=locale,
        message_seq=state.message_seq,
        updated_at=iso_datetime(state.updated_at),
        active=_ref_payload(state.active_run),
        latest=_ref_payload(state.latest_run),
        pending=list(state.pending_proposal_ids),
        queue_count=state.queue_count,
        background_tasks=background_tasks_state_key(state),
    )


async def _load_background_tasks(
    query: ListSubagentTasksQuery | None,
    *,
    actor_user_id: str,
    conversation_id: str,
) -> tuple[SubagentTaskView, ...]:
    """Прочитать owner-scoped задачи разговора; сбой не ломает view."""
    if query is None:
        return ()
    try:
        return await query.execute(
            user_id=actor_user_id,
            parent_conversation_id=conversation_id,
            limit=BACKGROUND_TASKS_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001 - карточки задач не должны ронять разговор
        _log.warning(
            'api: фоновые задачи разговора не прочитаны',
            extra={
                'conversation_id': conversation_id,
                'user_id': actor_user_id,
                'code': getattr(exc, 'code', ''),
                'error_type': type(exc).__name__,
            },
        )
        return ()


def assemble_view(  # noqa: PLR0913 - явные зависимости view
    *,
    snapshot: ConversationSnapshot,
    journal: Sequence[RunEventRecord] | None = None,
    truncated: bool = False,
    terminal: TerminalRun | None = None,
    message_limit: int = DEFAULT_CONVERSATION_PAGE,
    locale: str = DEFAULT_LOCALE,
    background_tasks: Sequence[SubagentTaskView] = (),
    background_tasks_key: str = '',
    now: datetime | None = None,
) -> tuple[dict[str, Any], str]:
    """Собрать тело view из согласованного снимка и переигранного журнала.

    HITL-карточки берутся из `snapshot.pending_proposals`, а не из результата
    переигрывания: снимок — авторитетный список на момент чтения.

    Returns:
        Пару «тело ответа, курсор»; курсор считается из того же снимка, что и
        тело, поэтому гонки «тело старее ETag» нет.
    """
    limit = clamp_message_limit(message_limit)
    active = snapshot.active_run
    latest = snapshot.latest_run
    run = active or latest
    events = tuple(journal) if journal is not None else snapshot.events
    view, cards = _replay(snapshot=snapshot, events=events, run=run, active=active is not None, locale=locale)
    moment = now or datetime.now(tz=UTC)
    if not background_tasks_key and background_tasks:
        background_tasks_key = '|'.join(
            f'{task.task_id}:{task.generation}:{task.public_status}:{task.updated_at or task.finished_at or ""}'
            for task in background_tasks
        )
    task_cards = [serialize_background_task(task, locale=locale, now=moment) for task in background_tasks]
    for card in task_cards:
        card['title'] = _clean(str(card.get('title') or ''))

    view.cursor = max(view.cursor, snapshot.next_seq)
    notice, notice_kind = _notice(active=active, terminal=terminal, view=view, status=view.status, locale=locale)
    cursor = _cursor(
        conversation_id=snapshot.conversation.conversation_id,
        locale=locale,
        message_seq=snapshot.message_seq,
        updated_at=iso_datetime(snapshot.conversation.updated_at),
        active=_run_payload(active, extra_max=view.cursor),
        latest=_run_payload(latest),
        pending=[proposal.proposal_id for proposal in snapshot.pending_proposals],
        queue_count=snapshot.queue_count,
        background_tasks=background_tasks_key,
    )
    body: dict[str, Any] = {
        'ok': True,
        'schema_version': VIEW_SCHEMA_VERSION,
        'protocol_version': PROTOCOL_VERSION,
        'view_cursor': cursor,
        'locale': locale,
        'conversation': serialize_conversation(snapshot.conversation),
        'fork': serialize_conversation_fork(snapshot.fork),
        'run_status': {
            'run_id': run.run_id if run is not None else '',
            'status': view.status,
            'status_label': run_status_label(view.status, locale),
            'status_tone': RUN_STATUS_TONES.get(view.status, 'neutral'),
            'active': active is not None,
            'terminal': bool(run is not None and run.is_terminal),
            'notice': {'text': _clean(notice), 'kind': notice_kind},
            'answer_caveat': _clean(_answer_caveat(view, active=active, terminal=terminal)),
            'required_credentials': list(run.required_credentials) if run is not None else [],
        },
        'stream': _stream_payload(view),
        'queue': {
            'count': snapshot.queue_count,
            'limit': MAX_QUEUED_MESSAGES,
            'has_more': snapshot.queue_count > MAX_QUEUED_MESSAGES,
        },
        'background_tasks': task_cards,
        'todos': _todos(view.todos, locale=locale),
        'history': {
            'message_seq': snapshot.message_seq,
            'limit': limit,
            'has_more': snapshot.has_more_messages,
            'next_before_seq': snapshot.next_before_seq,
        },
        'truncated': truncated,
        'timeline': _timeline(view, messages=snapshot.messages, cards=cards, locale=locale),
    }
    return body, cursor


def _replay(
    *,
    snapshot: ConversationSnapshot,
    events: Sequence[RunEventRecord],
    run: RunRecord | None,
    active: bool,
    locale: str,
) -> tuple[ChatView, dict[str, dict[str, str]]]:
    """Собрать проекцию: история, карточки и переигрывание журнала.

    Терминальный запуск не переигрывается: его ответ уже лежит в истории, а
    replay добавил бы второй пузырь. Активный (включая паузу HITL) — переигрывается
    целиком, чтобы блок действий описывал текущий ход.
    """
    view = ChatView(locale=locale, logger=_log)
    view.messages = [_reducer_message(message) for message in snapshot.messages]
    cards = {proposal.proposal_id: _reducer_card(proposal, locale=locale) for proposal in snapshot.pending_proposals}
    view.approvals = [dict(card) for card in cards.values()]
    if run is None:
        return view, cards
    view.run_id = run.run_id
    if not active:
        view.status = run.status.value
        return view, cards
    for event in events:
        view.apply(seq=event.seq, kind=event.kind, payload=event.payload, proposals=cards)
    if view.status not in STOP_STATUSES:
        # Журнал мог не содержать финального статуса: состояние запуска важнее.
        view.status = run.status.value
    return view, cards


async def _complete_journal(
    snapshot: ConversationSnapshot,
    *,
    actor_user_id: str,
    run_snapshot_query: GetRunSnapshotQuery,
) -> tuple[tuple[RunEventRecord, ...], bool]:
    """Дочитать журнал активного запуска до `VIEW_EVENTS_MAX`.

    Returns:
        События для переигрывания и признак усечения: `truncated=True`, если
        до конца журнала не дошли. История и финальный ответ при этом остаются
        достоверными — неполным может быть только блок действий.
    """
    active = snapshot.active_run
    events = list(snapshot.events)
    if active is None:
        return tuple(events), False
    cursor = snapshot.next_seq
    while cursor < active.last_seq and len(events) < VIEW_EVENTS_MAX:
        page = await run_snapshot_query.execute(
            run_id=active.run_id,
            actor_user_id=actor_user_id,
            after_seq=cursor,
            limit=MAX_EVENT_PAGE,
        )
        if not page.events:
            break
        kept = list(page.events[: VIEW_EVENTS_MAX - len(events)])
        events.extend(kept)
        if kept:
            cursor = kept[-1].seq
        if len(kept) < len(page.events) or page.next_seq <= cursor:
            # Страница обрезана пределом или не продвинула курсор: дальше не читаем.
            break
        cursor = page.next_seq
    return tuple(events), cursor < active.last_seq


async def _terminal_run(
    snapshot: ConversationSnapshot,
    *,
    actor_user_id: str,
    run_query: GetConversationRunQuery,
) -> TerminalRun | None:
    """Причина терминального исхода: `degraded_reason` живёт только в payload."""
    if snapshot.active_run is not None:
        return None
    latest = snapshot.latest_run
    if latest is None or not latest.is_terminal:
        return None
    state: ConversationRunState = await run_query.execute(
        conversation_id=snapshot.conversation.conversation_id,
        actor_user_id=actor_user_id,
    )
    return state.terminal


def _notice(
    *,
    active: RunRecord | None,
    terminal: TerminalRun | None,
    view: ChatView,
    status: str,
    locale: str,
) -> tuple[str, str]:
    """Служебное сообщение: пауза/исход запуска без переигрывания ответа."""
    if active is not None:
        return view.notice, view.notice_kind
    if terminal is None:
        return view.notice, view.notice_kind
    payload: Mapping[str, Any] = terminal.event.payload if terminal.event is not None else {}
    return terminal_restore_notice(
        status,
        payload,
        error_code=terminal.run.error_code or '',
        error_message=terminal.run.error_message or '',
        locale=locale,
    )


def _answer_caveat(view: ChatView, *, active: RunRecord | None, terminal: TerminalRun | None) -> str:
    """Оговорка к ответу: сохранённая в `run.terminal` авторитетнее локальной."""
    if active is None and terminal is not None and terminal.event is not None:
        stored = terminal.event.payload.get('answer_caveat')
        if isinstance(stored, str) and stored:
            return stored
    return view.answer_caveat


def _stream_payload(view: ChatView) -> dict[str, Any]:
    """Указатель на потоковую строку: текст остаётся в `timeline`."""
    for item in view.timeline:
        if item['kind'] != 'message' or not item['streaming']:
            continue
        text = _clean(item['text'])
        key = _message_key(item['run_id'], item['role'], '')
        return {
            'run_id': item['run_id'],
            'message_key': key,
            'text_sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
            'chars': len(text),
        }
    return {'run_id': '', 'message_key': '', 'text_sha256': '', 'chars': 0}


def _timeline(
    view: ChatView,
    *,
    messages: Sequence[MessageRecord],
    cards: Mapping[str, dict[str, str]],
    locale: str,
) -> list[dict[str, Any]]:
    """Плоская лента: сообщения, группа шагов и HITL-карточки в конце.

    Карточки стоят после сообщений и шагов: подтверждение относится к текущему
    ходу, но не разрывает уже прочитанный ответ.
    """
    items: list[dict[str, Any]] = []
    for item in view.timeline:
        if item['kind'] == 'receipt':
            # Квитанция — UI-строка той же журнальной проекции: wire-схема
            # view v1 не расширяется, иначе тонкий клиент получит неизвестный kind.
            continue
        if item['kind'] == 'message':
            items.append(_message_dto(item, messages=messages))
        else:
            items.append(_activity_dto(view, run_id=item['run_id']))
    for proposal_id, card in cards.items():
        items.append(_approval_dto(card, proposal_id=proposal_id, locale=locale))
    return items


def _message_dto(item: Mapping[str, Any], *, messages: Sequence[MessageRecord]) -> dict[str, Any]:
    """Сообщение ленты: `message_id` и `seq` есть только у сохранённой истории.

    `index` — позиция строки в `ChatView.messages`: история копируется один в
    один, а переигрывание только дописывает синтезированный ответ в конец,
    поэтому индекс сопоставляется с сохранённой записью без второй карты.
    `citations` добавляются только при непустом проверенном списке.
    """
    index = _to_int(item.get('index'))
    record = messages[index] if 0 <= index < len(messages) else None
    if record is not None:
        key = _message_key(record.run_id, record.role, record.message_id)
    else:
        key = _message_key(item['run_id'], item['role'], '')
    payload: dict[str, Any] = {
        'kind': 'message',
        'key': key,
        'message_id': record.message_id if record is not None else None,
        'run_id': item['run_id'],
        'role': item['role'],
        'seq': record.seq if record is not None else None,
        'text': _clean(item['text']),
        'caveat': _clean(item['caveat']),
        'streaming': item['streaming'] == '1',
        'created_at': iso_datetime(record.created_at) if record is not None else None,
    }
    if item.get('continuation') == '1':
        payload['continuation'] = True
    citations = record.citations if record is not None else ()
    if not citations:
        citations = citations_from_metadata({'citations': item.get('citations')})
    if citations:
        payload['citations'] = [citation.to_metadata() for citation in citations]
    return payload


def _activity_dto(view: ChatView, *, run_id: str) -> dict[str, Any]:
    """Группа шагов запуска с готовыми подписями и превью."""
    return {
        'kind': 'activity',
        'key': f'activity:{run_id}',
        'run_id': run_id,
        'summary': _clean(view.activity_summary),
        'summary_short': _clean(view.activity_summary_short),
        'severity': view.activity_severity,
        'hidden_count': view.activity_hidden_count,
        'rows': [_row_dto(row) for row in view.activity],
    }


def _row_dto(row: Mapping[str, Any]) -> dict[str, Any]:
    """Строка действия: у субагента добавляется карточка, у остальных нет."""
    payload: dict[str, Any] = {
        'kind': 'subagent' if row.get('is_subagent') == '1' else 'tool',
        'key': f'call:{row["row_id"]}',
        'call_id': row['row_id'],
        'tool_id': row.get('tool', ''),
        'label': _clean(row.get('label', '')),
        'status': row.get('status', ''),
        'status_label': _clean(row.get('status_label', '')),
        'detail': _clean(row.get('detail', '')),
        'duration': _clean(row.get('duration', '')),
        'duration_ms': _to_int(row.get('duration_ms')),
        'attempts': max(1, _to_int(row.get('attempts'))),
        'attempts_label': _clean(row.get('attempts_label', '')),
        'is_problem': row.get('is_problem') == '1',
        'affects': row.get('affects', ''),
        'args_preview': _clean(row.get('args_preview', '')),
        'result_preview': _clean(row.get('result_preview', '')),
        'args_truncated': row.get('args_truncated') == '1',
        'result_truncated': row.get('result_truncated') == '1',
        'preview_format': row.get('preview_format', 'text'),
        'server_label': _clean(row.get('server_label', '')),
        'scope': row.get('scope', 'root'),
    }
    if payload['kind'] == 'subagent':
        payload.update(
            {
                'subagent': row.get('subagent', ''),
                'card_status': row.get('card_status', ''),
                'card_status_label': _clean(row.get('card_status_label', '')),
                'content': _clean(row.get('content', '')),
                'reasoning': _clean(row.get('reasoning', '')),
                'reasoning_collapsed': row.get('reasoning_collapsed', '1') == '1',
            }
        )
    return payload


def _approval_dto(card: Mapping[str, str], *, proposal_id: str, locale: str) -> dict[str, Any]:
    """HITL-карточка: готовые поля отображения без `evidence` и объектов рантайма."""
    kind = card['kind'] or 'mcp_tool'
    section = card['section']
    payload: dict[str, Any] = {
        'kind': 'approval',
        'key': f'approval:{proposal_id}',
        'proposal_id': proposal_id,
        'run_id': card.get('run_id', ''),
        'card_kind': kind,
        'kind_label': _clean(card['kind_label']),
        'title': _clean(_approval_title(kind, card, section)),
        'section': section,
        'section_label': _clean(section),
        'rationale': _clean(card.get('rationale', '')),
        'origin_subagent': card.get('origin_subagent', ''),
        'details': [],
    }
    if kind == 'mcp_tool':
        payload.update(_mcp_fields(card, locale=locale))
    else:
        payload['details'] = _details(kind, card, locale=locale)
    review_verdict = card.get('review_verdict', '')
    if review_verdict:
        payload.update(
            {
                'review_verdict': _clean(review_verdict),
                'review_status': _clean(card.get('review_status', '')),
                'review_findings': _clean(card.get('review_findings', '')),
                'review_evidence_refs': _clean(card.get('review_evidence_refs', '')),
                'review_applies_to_current': card.get('review_applies_to_current', '0') == '1',
            }
        )
    return payload


def _approval_title(kind: str, card: Mapping[str, str], section: str) -> str:
    """Заголовок карточки: вид плюс конкретный объект подтверждения."""
    subject = {
        'mcp_tool': _mcp_operation(card.get('tool', '')),
        'support_issue': card.get('issue_title', ''),
    }.get(kind, section)
    label = card['kind_label']
    return f'{label}: {subject}' if subject else label


def _mcp_fields(card: Mapping[str, str], *, locale: str) -> dict[str, Any]:
    """Поля внешнего вызова: сервер, операция, аргументы и класс риска."""
    args_text = card.get('after_text', '')
    risk = card.get('risk', '')
    risk = risk if risk in _RISK_CLASSES else 'unknown'
    return {
        'server_label': _clean(card.get('server_label', '') or _mcp_server(card.get('tool', ''))),
        'operation': _mcp_operation(card.get('tool', '')),
        # Аргументы не маскируются PII: подтверждение показывает именно то, что
        # уйдёт в инструмент. Producer уже ограничил объём и оставил маркер.
        'args_text': _clean(args_text),
        'args_truncated': args_text.endswith('\n…'),
        'risk': risk,
        'risk_label': resolve(f'workspace.mcp.risk_{risk}', locale)
        if risk != 'unknown'
        else resolve('view.approval.risk_unknown', locale),
        'not_instruction': resolve('view.approval.not_instruction', locale),
    }


def _details(kind: str, card: Mapping[str, str], *, locale: str) -> list[dict[str, str]]:
    """Плоский список подтверждаемых параметров для обращения в поддержку."""
    del kind
    rows: list[tuple[str, str, str, str]] = [
        ('chat.approval.issue_body', card.get('after_text', ''), 'text', ''),
        ('chat.approval.issue_labels', card.get('issue_labels', ''), 'text', 'value'),
    ]
    return [
        {'label': resolve(key, locale), 'value': _clean(value), 'format': fmt}
        for key, value, fmt, condition in rows
        if condition != 'value' or value
    ]


def _todos(todos: Sequence[Mapping[str, str]], *, locale: str) -> list[dict[str, str]]:
    """План задачи: неизвестный статус отдаётся как есть, а не как «готово»."""
    return [
        {
            'content': _clean(item.get('content', '')),
            'status': item.get('status', ''),
            'status_label': _todo_label(item.get('status', ''), locale),
        }
        for item in todos
    ]


def _todo_label(status: str, locale: str) -> str:
    """Подпись статуса пункта плана."""
    key = _TODO_STATUS_KEYS.get(status)
    return resolve(key, locale) if key is not None else status


def _message_key(run_id: str, role: str, message_id: str) -> str:
    """Стабильный ключ строки ленты."""
    if run_id:
        return f'run:{run_id}:{role}'
    return f'msg:{message_id}'


def _reducer_message(message: MessageRecord) -> dict[str, Any]:
    """Строка сообщения в форме `ChatView.messages`."""
    row: dict[str, Any] = {
        'role': message.role,
        'text': message.content,
        'caveat': message.caveat,
        'run_id': message.run_id,
        'rating': '0',
    }
    if message.role == 'assistant' and message.metadata.get('origin') == 'subagent_followup':
        row['origin'] = 'subagent_followup'
    citations = message.citations
    if citations:
        row['citations'] = [citation.to_metadata() for citation in citations]
    return row


def _review_card_fields_from_view(view: Mapping[str, Any]) -> dict[str, str]:
    """Прокинуть поля вердикта ревью из проекции в карточку чата."""
    keys = (
        'review_verdict',
        'review_status',
        'review_findings',
        'review_evidence_refs',
        'review_applies_to_current',
    )
    return {key: str(view[key]) for key in keys if key in view}


def _reducer_card(proposal: Proposal, *, locale: str) -> dict[str, str]:
    """Карточка в форме `ChatView.approvals` (без `evidence` и владельца)."""
    view = approval_view(proposal, locale=locale)
    return {
        'proposal_id': proposal.proposal_id,
        'run_id': proposal.run_id,
        'kind': view['kind'],
        'kind_label': view['kind_label'],
        'tool': view['tool'],
        'server_label': _mcp_server(view['tool']),
        'section': proposal.section,
        'rationale': view['rationale'],
        'before_text': proposal.before_text,
        'after_text': proposal.after_text,
        'base_version': str(proposal.base_version),
        'proposal_hash': proposal.proposal_hash,
        'origin_subagent': proposal.origin_subagent,
        'risk': str(proposal.evidence.get('risk') or ''),
        'issue_title': view['issue_title'],
        'issue_repo': view['issue_repo'],
        'issue_labels': view['issue_labels'],
        **_review_card_fields_from_view(view),
    }


def _mcp_server(tool: str) -> str:
    """Санитизированное имя MCP-сервера (не URL и не секрет)."""
    parsed = split_mcp_tool(tool)
    return sanitize_server_label(parsed[0]) if parsed is not None else ''


def _mcp_operation(tool: str) -> str:
    """Операция внешнего инструмента: хвост `mcp__<server>__<tool>`."""
    parsed = split_mcp_tool(tool)
    return parsed[1] if parsed is not None else tool


def _run_payload(run: RunRecord | None, *, extra_max: int = -1) -> dict[str, Any] | None:
    """Ссылка на запуск в каноническом payload курсора."""
    if run is None:
        return None
    return {'run_id': run.run_id, 'status': run.status.value, 'last_seq': max(run.last_seq, extra_max)}


def _ref_payload(run: RunRef | None) -> dict[str, Any] | None:
    """Ссылка на запуск из короткого состояния."""
    if run is None:
        return None
    return {'run_id': run.run_id, 'status': run.status.value, 'last_seq': run.last_seq}


def _cursor(  # noqa: PLR0913 - канонический payload курсора
    *,
    conversation_id: str,
    locale: str,
    message_seq: int,
    updated_at: str | None,
    active: dict[str, Any] | None,
    latest: dict[str, Any] | None,
    pending: list[str],
    queue_count: int,
    background_tasks: str = '',
) -> str:
    """Непрозрачный курсор `v1:<sha256>` от канонического JSON.

    В курсор входят ровно те поля, которые меняют тело view; лимиты страниц —
    нет: они влияют на объём, но не на смысл.
    """
    payload = {
        'v': VIEW_SCHEMA_VERSION,
        'conversation_id': conversation_id,
        'locale': locale,
        'message_seq': message_seq,
        'updated_at': updated_at,
        'active': active,
        'latest': latest,
        'pending': pending,
        'queue_count': queue_count,
        'background_tasks': background_tasks,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return f'v1:{hashlib.sha256(canonical.encode("utf-8")).hexdigest()}'


def _matches_etag(if_none_match: str, cursor: str) -> bool:
    """Сравнить `If-None-Match` с курсором (weak-форма и список допустимы)."""
    for candidate in if_none_match.split(','):
        value = candidate.strip()
        if value.startswith('W/'):
            value = value[2:].strip()
        if value.strip('"') == cursor:
            return True
    return False


def _run_id_of(body: Mapping[str, Any]) -> str:
    """Идентификатор запуска из тела view (для лога сборки)."""
    status = body.get('run_status')
    return str(status.get('run_id', '')) if isinstance(status, Mapping) else ''


def _to_int(raw: object) -> int:
    """Целое из строкового поля строки действия; мусор — `0`."""
    text = str(raw)
    return int(text) if text.isdigit() else 0


def _clean(text: str) -> str:
    """Снять управляющие последовательности и bidi-override, сохранив переносы."""
    return _CONTROL.sub('', text)
