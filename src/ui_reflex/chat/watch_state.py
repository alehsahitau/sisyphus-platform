"""Изменения состояния при live-sync: история, карточки, поток и подключение.

`ConversationCore` держит только тонкие делегаты: механика шага watcher'а
живёт здесь как функции над state, чтобы `conversation.py` не превращался в
god-модуль. Модуль импортирует прикладные запросы и проекцию, но не Reflex.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from src.application.errors import ApplicationError
from src.application.events import RunStatus
from src.application.shared.query_limits import MAX_EVENT_PAGE
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import feedback as chat_feedback, fork_groups as chat_fork_groups, hitl as chat_hitl
from src.ui_reflex.chat.composer_guards import retry_block_reason
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.chat.history_rows import history_message_row
from src.ui_reflex.chat.watcher import CONNECTED
from src.ui_reflex.i18n import resolve
from src.ui_reflex.projection import approval_view, terminal_restore_notice

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    'AttachOutcome',
    'attach_run',
    'cards_for_events',
    'merge_history_rows',
    'reload_history_messages',
    'restart_stream',
    'restore_terminal',
    'restore_terminal_view',
    'resume_stream',
    'retry_turn',
    'run_activity_events',
    'stop_watcher',
    'sync_pending_cards',
]

_log = get_logger(__name__)

#: Исход подключения к запуску: чужой/пропущенный/переигранный/продолженный.
AttachOutcome = Literal['stale', 'skip', 'replay', 'resume']


def merge_history_rows(
    page_rows: list[dict[str, Any]],
    local: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Дописать к странице истории локальные ответы, которых в ней нет.

    История не содержит незавершённый ответ ассистента, а при сбое записи
    истории — и финальный: без этих строк перечитывание истории стёрло бы
    уже показанный пользователю текст. Порядок и текст берутся со страницы;
    из локальной ленты переносятся только ответы ассистента с чужим `run_id`.
    """
    persisted = {
        str(row.get('run_id') or '') for row in page_rows if row.get('role') == 'assistant' and row.get('run_id')
    }
    tail = [
        dict(row) for row in local if row.get('role') == 'assistant' and str(row.get('run_id') or '') not in persisted
    ]
    return [*page_rows, *tail]


async def cards_for_events(
    state: Any, container: Any, *, user_id: str, events: Sequence[Any]
) -> dict[str, dict[str, str]]:
    """Загрузить карточки HITL для событий страницы; сбой не рвёт чат."""
    proposal_ids = tuple(chat_hitl.approval_ids(list(events)))
    if not proposal_ids:
        return {}
    try:
        proposals = await container.get_proposals_query.execute(
            proposal_ids=proposal_ids,
            actor_user_id=user_id,
        )
    except Exception as exc:  # noqa: BLE001 - карточки не должны рвать чтение запуска
        _log.error(
            'reflex: карточки HITL не загружены',
            extra={
                'conversation_id': state._conversation_id,
                'proposal_ids': list(proposal_ids),
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        return {}
    return {proposal.proposal_id: approval_view(proposal, locale=state.locale) for proposal in proposals}


async def reload_history_messages(state: Any, container: Any, *, user_id: str) -> bool:
    """Перечитать историю и слить её с уже показанной лентой.

    Возвращает `False`, если разговор сменился или история не прочитана:
    тогда память наблюдения не двигается и следующий тик повторит попытку.
    """
    conversation_id = state._conversation_id
    if not conversation_id:
        return False
    try:
        page = await container.get_conversation_page_query.execute(
            user_id=user_id,
            conversation_id=conversation_id,
        )
    except Exception as exc:  # noqa: BLE001 - история не должна убивать наблюдение
        _log.warning(
            'reflex: история разговора не перечитана',
            extra={'conversation_id': conversation_id, 'error_type': type(exc).__name__},
        )
        return False
    ratings = await chat_feedback.load_feedback(
        container,
        user_id=user_id,
        conversation_id=conversation_id,
    )
    page_rows = [
        history_message_row(item, rating=str(ratings.get(item.run_id, 0)))
        for item in page.messages
        if not item.is_system_origin
    ]
    # Исходы ходов (отмена/ошибка) не хранятся в app.messages: переносим их из
    # уже показанной ленты, чтобы перечитывание истории не теряло строку статуса.
    local_outcomes = {
        str(row.get('run_id') or ''): (str(row.get('terminal_status') or ''), str(row.get('terminal_detail') or ''))
        for row in state._messages
        if row.get('role') == 'user' and row.get('terminal_status')
    }
    for row in page_rows:
        outcome = local_outcomes.get(str(row.get('run_id') or ''))
        if outcome is not None:
            row['terminal_status'], row['terminal_detail'] = outcome
    rows = merge_history_rows(page_rows, [dict(item) for item in state._messages])
    message_seq = page.messages[-1].seq if page.messages else 0
    async with state:
        if state._conversation_id != conversation_id:
            return False
        state._messages = rows
        state._sync(state._view())
    _log.debug(
        'reflex: история перечитана',
        extra={'conversation_id': conversation_id, 'rows': len(rows), 'message_seq': message_seq},
    )
    await chat_fork_groups.refresh_fork_groups(state, container, user_id)
    return True


async def sync_pending_cards(
    state: Any,
    container: Any,
    *,
    user_id: str,
    pending_ids: Sequence[str],
) -> None:
    """Привести набор карточек HITL к серверному `pending_proposal_ids`.

    Ошибка загрузки новой карточки оставляет текущие: удаление безопасно
    только по подтверждённому сервером набору, а следующий тик повторит
    синхронизацию по расхождению наборов.
    """
    conversation_id = state._conversation_id
    current = {str(card.get('proposal_id') or ''): dict(card) for card in state.approvals}
    missing = tuple(proposal_id for proposal_id in pending_ids if proposal_id not in current)
    fetched: dict[str, dict[str, str]] = {}
    if missing:
        try:
            proposals = await container.get_proposals_query.execute(
                proposal_ids=missing,
                actor_user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - карточки повторятся следующим тиком
            _log.warning(
                'reflex: карточки HITL не синхронизированы',
                extra={'conversation_id': conversation_id, 'error_type': type(exc).__name__},
            )
            return
        fetched = {proposal.proposal_id: approval_view(proposal, locale=state.locale) for proposal in proposals}
    desired: list[dict[str, str]] = []
    added = 0
    for proposal_id in pending_ids:
        card = current.get(proposal_id) or fetched.get(proposal_id)
        if card is None:
            continue
        if proposal_id not in current:
            added += 1
        desired.append(dict(card))
    removed = len(set(current) - set(pending_ids))
    async with state:
        if state._conversation_id != conversation_id:
            return
        state.approvals = desired
    _log.debug(
        'reflex: карточки синхронизированы',
        extra={'conversation_id': conversation_id, 'added': added, 'removed': removed},
    )


def restart_stream(state: Any, run_id: str) -> None:
    """Сбросить потоковый слой, не трогая историю и карточки."""
    view = state._view()
    view.restart_stream(run_id)
    state._sync(view)


def resume_stream(state: Any, run_id: str, status: str) -> None:
    """Продолжить поток того же запуска, не переигрывая журнал.

    Курсор и накопленный текст сохраняются: пауза HITL не обнуляет ответ,
    а новый статус — серверный факт, а не догадка клиента.
    """
    previous = state.status
    view = state._view()
    view.run_id = run_id
    view.status = status
    view.assistant_index = -1
    state._sync(view)
    if previous == RunStatus.AWAITING_DECISION.value:
        state._notify(resolve('chat.watch.continued_elsewhere', state.locale), 'info')
        _log.info(
            'reflex: решение принято в другом клиенте',
            extra={
                'conversation_id': state._conversation_id,
                'run_id': run_id,
                'previous_status': previous,
            },
        )


async def attach_run(state: Any, container: Any, *, user_id: str, run_id: str) -> AttachOutcome:
    """Подключиться к запуску, о котором узнал watcher.

    `replay` — чужой/потерянный запуск: история перечитана, поток начинается
    с чистого курсора. `resume` — продолжение того же запуска после паузы:
    курсор и текст сохраняются. `skip` — подключаться не к чему, следующий
    тик увидит новое состояние сервера.
    """
    async with state:
        conversation_id = state._conversation_id
        fresh = state._run_id != run_id
        if state._following_run_id == run_id:
            return 'skip'
    if fresh and not await reload_history_messages(state, container, user_id=user_id):
        return 'skip'
    try:
        run_state = await container.get_conversation_run_query.execute(
            conversation_id=conversation_id,
            actor_user_id=user_id,
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: запуск для подключения не прочитан',
            extra={'conversation_id': conversation_id, 'run_id': run_id, 'code': exc.code},
        )
        # Переход не зафиксирован: следующий тик повторит подключение.
        return 'stale'
    snapshot = run_state.active
    if (
        snapshot is None
        or snapshot.run.run_id != run_id
        or snapshot.run.status.value == RunStatus.AWAITING_DECISION.value
    ):
        return 'skip'
    cards = await cards_for_events(state, container, user_id=user_id, events=snapshot.events) if fresh else {}
    # Фоновая задача watcher'а не может менять state без захвата блокировки:
    # прямое присвоение даёт `ImmutableStateError` и переход теряется.
    async with state:
        if state._conversation_id != conversation_id:
            return 'stale'
        # Связь подтверждена раньше применения шага: notice «продолжение в другом
        # клиенте» не должен быть затёрт снятием признака «финал неизвестен».
        state.connection_status = CONNECTED
        if state._detached_notice:
            state._detached_notice = False
            state.notice = ''
            state.notice_kind = 'info'
        chat_fork_groups.stop_fork_groups_watch(state)
        if fresh:
            restart_stream(state, run_id)
            state._apply_snapshot(snapshot, cards)
            outcome: AttachOutcome = 'replay'
        else:
            resume_stream(state, run_id, snapshot.run.status.value)
            outcome = 'resume'
    _log.info(
        'reflex: подключение к запуску',
        extra={
            'user_id': user_id,
            'conversation_id': conversation_id,
            'run_id': run_id,
            'status': snapshot.run.status.value,
            'source': 'watch',
        },
    )
    return outcome


#: Сколько страниц журнала дочитывать при восстановлении шагов после reload.
#: Предел ограничивает объём чтения: старые ходы остаются за «Историей».
_HYDRATION_MAX_PAGES = 5


async def run_activity_events(query: Any, *, run_id: str, user_id: str) -> list[Any]:
    """Дочитать журнал одного запуска постранично, не выгружая всю историю."""
    events: list[Any] = []
    cursor = -1
    for _ in range(_HYDRATION_MAX_PAGES):
        page = await query.execute(run_id=run_id, actor_user_id=user_id, after_seq=cursor, limit=MAX_EVENT_PAGE)
        events.extend(page.events)
        if not page.events or page.next_seq <= cursor:
            break
        cursor = page.next_seq
        if cursor >= page.run.last_seq:
            break
    return events


async def retry_turn(state: Any, run_id: str) -> Any:
    """Повторить ход: отправить тот же текст реплики новым запуском."""
    if state._run_id and state.status in BUSY_STATUSES:
        return
    source = next(
        (
            item
            for item in reversed(state._messages)
            if item.get('role') == 'user' and str(item.get('run_id') or '') == run_id
        ),
        None,
    )
    if source is None:
        return
    prompt = str(source.get('text') or '')
    if not prompt:
        return
    block_key = retry_block_reason(state, source)
    if block_key:
        state._notify(resolve(block_key, state.locale), 'info')
        return
    async for event in state._send_prompt(prompt):
        yield event


def restore_terminal_view(state: Any, terminal: Any) -> None:
    """Вернуть исход разговора из durable-записей после reload.

    Статус читается из `app.runs`, причина — из кода payload `run.terminal`
    или кода записи запуска; сырой серверный текст не показывается. Ответ не
    переигрывается: он уже в `app.messages` с оговоркой. Статус не
    «улучшается»: `failed`/`cancelled`/`degraded` остаются собой.
    """
    run = terminal.run
    payload: dict[str, Any] = dict(terminal.event.payload) if terminal.event is not None else {}
    state.status = run.status.value
    state._run_id = run.run_id
    # Терминальный запуск не имеет ожидающих решений: карточка, решённая
    # другим клиентом, не должна остаться кликабельной.
    state.approvals = []
    text, kind = terminal_restore_notice(
        state.status, payload, run.error_code or '', run.error_message or '', state.locale
    )
    if text:
        state._notify(text, kind)
    view = state._view()
    context = payload.get('context')
    view.context_snapshot = dict(context) if isinstance(context, dict) else {}
    if state.status in {RunStatus.CANCELLED.value, RunStatus.FAILED.value, RunStatus.INTERRUPTED.value}:
        detail = '' if state.status == RunStatus.CANCELLED.value else text
        view.record_terminal_outcome(state.status, detail, run_id=run.run_id)
    state._sync(view)


async def restore_terminal(state: Any, container: Any, *, user_id: str) -> bool:
    """Восстановить терминальный исход, когда активный запуск исчез."""
    conversation_id = state._conversation_id
    try:
        run_state = await container.get_conversation_run_query.execute(
            conversation_id=conversation_id,
            actor_user_id=user_id,
        )
    except ApplicationError as exc:
        _log.warning(
            'reflex: терминальный исход не прочитан',
            extra={'conversation_id': conversation_id, 'code': exc.code},
        )
        return False
    if run_state.active is not None or run_state.terminal is None:
        return False
    async with state:
        if state._conversation_id != conversation_id:
            return False
        restore_terminal_view(state, run_state.terminal)
    completed = run_state.terminal.run.status.value == RunStatus.COMPLETED.value
    if completed:
        await chat_fork_groups.watch_fork_groups_after_terminal(state, container, user_id)
    else:
        await chat_fork_groups.refresh_fork_groups(state, container, user_id)
    return True


def stop_watcher(state: Any) -> None:
    """Остановить наблюдение за разговором и забыть его эпизод.

    Поколение отсекает запоздалые тики старой задачи; память эпизода
    очищается, чтобы новый разговор не унаследовал чужие триггеры.
    """
    state._watch_generation += 1
    state._watch_conversation_id = ''
    state._watching_conversation_id = ''
    state._watch_message_seq = -1
    state._watch_latest = ''
    state._watch_attached = {}
