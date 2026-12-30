"""Редуктор чата: события запуска → сообщения, HITL-карточки и действия агента.

Публичная граница сохранена: `ChatView` собирает поля и применяет события,
а activity-трекинг и форматирование строк живут в `chat_activity`/`chat_format`.
Правила отображения не импортируют UI-фреймворки.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from src.application.citations import citations_from_payloads
from src.application.events import (
    ApprovalRequestedPayload,
    ApprovalResolvedPayload,
    EventKind,
    MessageDeltaPayload,
    MessageFinalPayload,
    ReasoningDeltaPayload,
    RunStatus,
    RunStatusPayload,
    RunTerminalPayload,
    TodosUpdatedPayload,
)
from src.application.i18n import DEFAULT_LOCALE
from src.ui_reflex.i18n.errors import error_hint, translate_error
from src.ui_reflex.projection.chat_activity import _ChatActivityMixin
from src.ui_reflex.projection.chat_common import (
    _ACTIVITY_EVENTS,
    _LIVE_STATUSES,
    _OUTCOME_STATUSES,
    _TIMELINE_LIVE,
    _TIMELINE_STEPS,
    ACTIVITY_LIMIT,
    MAX_CARD_TEXT,
    STOP_STATUSES,
    ReducerLogger,
    _catalog_status,
    _t,
)
from src.ui_reflex.projection.chat_format import (
    _activity_summary,
    _approval_scope,
    _assistant_anchors,
    _last_answer_indexes,
    _message_item,
    _outcome_layout,
    _receipt_item,
    _terminal_notice,
    _waiting_notice,
)
from src.ui_reflex.projection.types import SubagentCardView

if TYPE_CHECKING:
    from src.application.tool_events import (
        DelegationDeltaPayload,
        DelegationReasoningPayload,
        DelegationResultPayload,
        DelegationStartPayload,
        DelegationStatusPayload,
        ToolDetailPayload,
        ToolResultPayload,
        ToolStartPayload,
    )

__all__ = [
    'ACTIVITY_LIMIT',
    'MAX_CARD_TEXT',
    'STOP_STATUSES',
    'ChatView',
    'activity_group_from_events',
    'approval_receipts_from_events',
    'run_activity_view',
    'terminal_notice',
    'terminal_restore_notice',
]


def _activity_group_has_details(
    rows: Sequence[Mapping[str, Any]],
    *,
    hidden_label: str,
    active: str,
) -> str:
    """Есть ли у группы раскрытие: скрытые строки, превью строки или активность."""
    if active == '1' or hidden_label:
        return '1'
    return '1' if any(str(row.get('has_details') or '0') == '1' for row in rows) else '0'


@dataclass(slots=True)
class ChatView(_ChatActivityMixin):
    """Проекция одного разговора: сообщения, карточки, статус и курсор.

    Attributes:
        messages: Сообщения `{role, text}` в порядке появления.
        approvals: Ожидающие подтверждения карточки HITL.
        todos: План задачи из `todos.updated` (`{content, status}`).
        status: Текущий статус запуска (`idle` до первого хода).
        notice: Служебное сообщение (ошибка/пауза/деградация/отмена).
        notice_kind: Тон сообщения — `error`, `success` или `info`; задаёт заливку.
        cursor: Последний применённый `seq`.
        run_id: Активный запуск (`''`, если исполнения нет).
        assistant_index: Индекс потокового сообщения ассистента (`-1`, если нет).
        activity: Видимые строки действий агента (не больше лимита).
        activity_summary: Свёрнутая строка для широкого экрана.
        activity_summary_short: Свёрнутая строка для узкого экрана.
        activity_severity: Тональность сводки (`running/ok/warn/error/wait/unknown`).
        activity_announce: Текст для скринридера (меняется только на значимых шагах).
        activity_hidden_count: Сколько строк скрыто сверх лимита.
        answer_caveat: Системная оговорка к ответу, если проверка не выполнена.
        subagent_cards: Карточки субагентов, собранные из строк действий.
        timeline: Плоская лента сообщений, групп шагов и квитанций HITL.
        receipts: Журнальные квитанции решений HITL (`approved`/`rejected` по batch'у).
        decision_notes: Owner-scoped подробности решений по `proposal_id`:
            причина отклонения для квитанций.
        locale: Язык интерфейса аккаунта для серверных текстов проекции.
    """

    messages: list[dict[str, Any]] = field(default_factory=list)
    context_snapshot: dict[str, Any] | None = None
    approvals: list[dict[str, str]] = field(default_factory=list)
    todos: list[dict[str, str]] = field(default_factory=list)
    receipts: list[dict[str, str]] = field(default_factory=list)
    decision_notes: dict[str, dict[str, str]] = field(default_factory=dict)
    status: str = 'idle'
    notice: str = ''
    notice_kind: str = 'info'
    cursor: int = -1
    run_id: str = ''
    assistant_index: int = -1
    locale: str = DEFAULT_LOCALE
    activity: list[dict[str, Any]] = field(default_factory=list)
    activity_summary: str = ''
    activity_summary_short: str = ''
    activity_severity: str = 'idle'
    activity_announce: str = ''
    activity_hidden_count: int = 0
    answer_caveat: str = ''
    _activity_rows: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)
    _activity_calls: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    #: Завершённые группы шагов: их строки и сводки переживают следующий ход.
    _archived_groups: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)
    logger: ReducerLogger = field(
        # По умолчанию stdlib: пакет не знает о форматтерах приложения.
        default_factory=lambda: logging.getLogger('src.ui_reflex.projection.chat'),
        repr=False,
        compare=False,
    )

    @property
    def has_activity(self) -> bool:
        """Вернуть `True`, если есть что показывать в блоке действий."""
        return bool(self.activity_rows_shown)

    @property
    def activity_rows_shown(self) -> list[dict[str, Any]]:
        """Строки, которые сейчас видит пользователь."""
        return self.activity

    @property
    def timeline(self) -> list[dict[str, Any]]:
        """Плоская лента разговора: сообщения, группы шагов и квитанции HITL.

        Каждый ход несёт собственную группу шагов и журнальные квитанции
        решений: они стоят перед ответом того же запуска, а завершённые ходы не
        теряют след при отправке следующего сообщения. Группа без ответа
        (текущий ход) замыкает ленту.
        """
        anchors = _assistant_anchors(self.messages)
        answer_indexes = _last_answer_indexes(self.messages)
        end = len(self.messages)
        slots: dict[int, list[dict[str, Any]]] = {}
        for group in self._group_headers():
            slots.setdefault(anchors.get(group['run_id'], end), []).append(group)
        receipts: dict[int, list[dict[str, Any]]] = {}
        for receipt in self.receipts:
            receipts.setdefault(anchors.get(receipt['run_id'], end), []).append(
                _receipt_item(receipt, self.locale, self.decision_notes)
            )
        archived_reasoning = {
            str(group.get('run_id') or ''): str(group.get('reasoning') or '')
            for group in self._archived_groups
            if group.get('reasoning')
        }
        outcomes, status_by_index = _outcome_layout(self.messages, answer_indexes, self.locale)
        live = self._live_item()
        live_at = anchors.get(self.run_id, end) if live is not None else -1
        items: list[dict[str, Any]] = []
        for index, message in enumerate(self.messages):
            items.extend(slots.pop(index, []))
            items.extend(receipts.pop(index, []))
            if live is not None and index == live_at:
                items.append(live)
            reasoning = str(message.get('reasoning') or '')
            collapsed = str(message.get('reasoning_collapsed') or '1') == '1'
            if not reasoning and message.get('role') == 'assistant':
                fallback = archived_reasoning.get(str(message.get('run_id') or ''))
                if fallback:
                    reasoning = fallback
                    collapsed = True
            run_key = str(message.get('run_id') or '')
            items.append(
                _message_item(
                    index,
                    message,
                    streaming=self._streams(message),
                    reasoning=reasoning,
                    reasoning_collapsed=collapsed,
                    outcome=outcomes.get(run_key, ''),
                )
            )
            status_item = status_by_index.get(index)
            if status_item is not None:
                items.append(status_item)
        items.extend(slots.pop(end, []))
        items.extend(receipts.pop(end, []))
        if live is not None and live_at == end:
            items.append(live)
        return items

    def record_terminal_outcome(self, status: str, detail: str = '', *, run_id: str = '') -> None:
        """Привязать терминальный исход хода к последней реплике пользователя.

        Статус хранится на сообщении пользователя того же `run_id`: после
        следующего хода он остаётся в истории, а `timeline` рисует под репликой
        компактную строку причины вместо «осиротевшего» вопроса.
        """
        if status not in _OUTCOME_STATUSES:
            return
        target = run_id or self.run_id
        if not target:
            return
        for message in reversed(self.messages):
            if message.get('role') == 'user' and str(message.get('run_id') or '') == target:
                message['terminal_status'] = status
                message['terminal_detail'] = detail
                return

    def _streams(self, message: Mapping[str, Any]) -> bool:
        """Дописывается ли сейчас именно это сообщение.

        Признак живёт на конкретном пузыре, а не на всём экране: сглаживать
        хвост можно только там, куда приходят дельты. Завершённая история
        после reload, share-срез и прошлые ходы остаются без признака; ответ
        возобновлённого запуска его сохраняет, потому что снова получает
        дельты.
        """
        return bool(
            str(message.get('role') or '') == 'assistant'
            and self.run_id
            and str(message.get('run_id') or '') == self.run_id
            and not self.is_stopped
        )

    def _group_headers(self) -> list[dict[str, str]]:
        """Заголовки групп: завершённые ходы, затем текущий.

        Группа-носитель рассуждений без строк шагов в ленту не выводится:
        её текст показывается блоком самого сообщения.
        """
        headers = [self._group_header(group) for group in self._archived_groups if group.get('rows')]
        current = self._current_group()
        if current is not None:
            headers.append(self._group_header(current))
        return headers

    def _sample_labels(self) -> tuple[str, str]:
        """Подписи неполной выборки строк и оставшихся за ней проблем."""
        shown = len(self.activity)
        total = len(self._activity_rows)
        if shown >= total:
            return '', ''
        shown_problem_ids = {str(row.get('row_id') or '') for row in self.activity if row.get('is_problem') == '1'}
        if shown_problem_ids:
            sample_label = _t('chat.activity.sample_problems', self.locale, shown=shown, total=total)
        else:
            sample_label = _t('chat.activity.sample_recent', self.locale, shown=shown, total=total)
        hidden_problems = sum(
            1
            for row in self._activity_rows
            if row.get('is_problem') == '1' and str(row.get('row_id') or '') not in shown_problem_ids
        )
        problems_note = (
            _t('chat.activity.problems_left', self.locale, count=hidden_problems) if hidden_problems > 0 else ''
        )
        return sample_label, problems_note

    def _current_group(self) -> dict[str, Any] | None:
        """Группа шагов текущего запуска вместе со строками и признаком активности."""
        if not self.activity:
            return None
        sample_label, problems_note = self._sample_labels()
        all_rows = self._activity_rows or self.activity
        single = '1' if len(all_rows) == 1 else '0'
        summary_kind = str(all_rows[0].get('kind') or 'generic') if single == '1' else 'generic'
        hidden_label = self._hidden_label()
        return {
            'kind': _TIMELINE_STEPS,
            'run_id': self._steps_run_id(),
            'summary': self.activity_summary,
            'summary_short': self.activity_summary_short,
            'severity': self.activity_severity,
            'hidden_label': hidden_label,
            'active': '1',
            'rows': [dict(row) for row in self.activity],
            'single': single,
            'summary_kind': summary_kind,
            'has_details': _activity_group_has_details(self.activity, hidden_label=hidden_label, active='1'),
            'sample_label': sample_label,
            'problems_note': problems_note,
        }

    def _has_assistant_text(self) -> bool:
        """Есть ли у текущего запуска уже непустой текст ответа ассистента."""
        return any(
            str(message.get('role') or '') == 'assistant'
            and str(message.get('run_id') or '') == self.run_id
            and str(message.get('text') or '').strip()
            for message in self.messages
        )

    def _live_item(self) -> dict[str, str] | None:
        """Живая сводка активного запуска, пока у него ещё нет видимых шагов."""
        if self.status not in _LIVE_STATUSES or not self.run_id or self.activity:
            return None
        if self._has_assistant_text():
            return None
        summary, short, severity = _activity_summary(
            self._activity_rows,
            status=self.status,
            waiting=False,
            scope=_approval_scope(self.approvals),
            locale=self.locale,
        )
        if not summary:
            base = 'chat.activity.processing' if self.status == RunStatus.RUNNING.value else 'chat.activity.accepted'
            summary = _t(base, self.locale)
            short = _t(f'{base}_short', self.locale)
            severity = 'running'
        return {
            'kind': _TIMELINE_LIVE,
            'run_id': self.run_id,
            'summary': summary,
            'summary_short': short,
            'severity': severity,
        }

    def _hidden_label(self) -> str:
        """Подпись о скрытых строках группы: действие раскрытия, а не тупик."""
        if self.activity_hidden_count <= 0:
            return ''
        return _t('chat.activity.hidden', self.locale, count=len(self._activity_rows))

    def _group_header(self, group: Mapping[str, Any]) -> dict[str, str]:
        """Поля группы для клиента: строки передаются отдельной картой."""
        rows = group.get('rows') or []
        if not isinstance(rows, (list, tuple)):
            rows = []
        single = group.get('single')
        if not isinstance(single, str) or single not in {'0', '1'}:
            single = '1' if len(rows) == 1 else '0'
        summary_kind = str(group.get('summary_kind') or '')
        if not summary_kind:
            summary_kind = str(rows[0].get('kind') or 'generic') if single == '1' and rows else 'generic'
        active = str(group.get('active') or '0')
        hidden_label = str(group.get('hidden_label') or '')
        has_details = group.get('has_details')
        if not isinstance(has_details, str) or has_details not in {'0', '1'}:
            has_details = _activity_group_has_details(rows, hidden_label=hidden_label, active=active)
        return {
            'kind': _TIMELINE_STEPS,
            'run_id': str(group.get('run_id') or ''),
            'summary': str(group.get('summary') or ''),
            'summary_short': str(group.get('summary_short') or ''),
            'severity': str(group.get('severity') or ''),
            'hidden_label': hidden_label,
            'active': active,
            'reasoning': str(group.get('reasoning') or ''),
            'single': single,
            'summary_kind': summary_kind,
            'has_details': has_details,
            'sample_label': str(group.get('sample_label') or ''),
            'problems_note': str(group.get('problems_note') or ''),
        }

    def group_headers(self) -> list[dict[str, str]]:
        """Заголовки завершённых групп для хранения в state."""
        return [self._group_header(group) for group in self._archived_groups]

    def group_rows(self) -> dict[str, list[dict[str, Any]]]:
        """Строки завершённых групп по `run_id` для отрисовки в ленте."""
        return {
            str(group.get('run_id') or ''): [dict(row) for row in group.get('rows') or []]
            for group in self._archived_groups
        }

    def _archive_current_group(self) -> None:
        """Закрепить группу текущего хода перед началом следующего запуска."""
        group = self._current_group()
        if group is None:
            return
        group['active'] = '0'
        group['has_details'] = _activity_group_has_details(
            group.get('rows') or [],
            hidden_label=str(group.get('hidden_label') or ''),
            active='0',
        )
        self._archived_groups.append(group)

    def _steps_run_id(self) -> str:
        """Запуск, которому принадлежат строки действий.

        Строка помнит свой запуск: после отмены `run_id` проекта обнуляется, а
        группа обязана остаться при своём ответе, а не уехать под него.
        """
        for row in self._activity_rows:
            run_id = str(row.get('run_id') or '')
            if run_id:
                return run_id
        return self.run_id

    @property
    def subagent_cards(self) -> list[SubagentCardView]:
        """Карточки субагентов в порядке появления.

        Данные карточки живут в строке `activity`, а не в отдельном поле:
        `ChatState` пересобирает проекцию из своих переменных на каждом опросе,
        поэтому поле вне строк потерялось бы вместе с накопленным текстом.
        """
        return [
            SubagentCardView(
                call_id=row['row_id'],
                name=row.get('subagent', ''),
                status=row.get('card_status', ''),
                content=row.get('content', ''),
                reasoning=row.get('reasoning', ''),
                reasoning_collapsed=row.get('reasoning_collapsed', '1') == '1',
            )
            for row in self._activity_rows
            if row.get('is_subagent') == '1'
        ]

    @property
    def is_stopped(self) -> bool:
        """Вернуть `True`, если новые события для этого запуска не ожидаются."""
        return self.status in STOP_STATUSES

    def _warn_unknown_status(self, raw_status: str) -> None:
        """Сообщить о статусе вне каталога: молчаливое «готов» скрывает сбой."""
        self.logger.warning(
            'проекция: неизвестный статус запуска',
            extra={'run_id': self.run_id, 'raw_status': raw_status[:64]},
        )

    def start_turn(self, prompt: str, *, run_id: str) -> None:
        """Начать новый пользовательский ход (историю сообщений не стираем)."""
        self._archive_current_group()
        self.messages.append({'role': 'user', 'text': prompt, 'caveat': '', 'run_id': run_id, 'rating': '0'})
        self.approvals = []
        # План прошлого хода не должен «залипать» до первого todos.updated нового.
        self.todos = []
        self.status = RunStatus.ACCEPTED.value
        self.notice = ''
        self.run_id = run_id
        self.assistant_index = -1
        self._reset_activity()
        # Новый run начинает свою последовательность seq с 0: старый курсор
        # иначе пропустит начало (run.accepted/дельты/карточку).
        self.cursor = -1

    def restart_stream(self, run_id: str) -> None:
        """Начать чтение чужого/потерянного запуска с чистого потокового слоя.

        Снимок нового запуска нумерует `seq` с нуля, поэтому старый курсор
        отбросил бы начало. История и карточки не трогаются: удаляется только
        незавершённый ответ этого запуска, а финал приходит из истории.
        """
        self._archive_current_group()
        self.messages = [
            message
            for message in self.messages
            if not (message.get('role') == 'assistant' and message.get('run_id') == run_id)
        ]
        self.run_id = run_id
        self.cursor = -1
        self.assistant_index = -1
        self.todos = []
        self._reset_activity()

    def apply(  # noqa: C901, PLR0912 - плоский диспетчер каталога событий
        self,
        *,
        seq: int,
        kind: EventKind,
        payload: Mapping[str, Any],
        proposals: Mapping[str, dict[str, str]] | None = None,
    ) -> None:
        """Применить одно событие журнала/стрима.

        Args:
            seq: Монотонный номер события.
            kind: Тип события из каталога.
            payload: Машинный payload (без объектов рантайма).
            proposals: Заранее загруженные карточки по `proposal_id`.
        """
        if seq <= self.cursor:
            # Событие уже применено: контракт `EventEnvelope` требует дедупа,
            # иначе при «дочитать диапазон» дельты удвоятся.
            self.logger.debug('проекция: событие уже применено', extra={'seq': seq, 'cursor': self.cursor})
            return
        if self.cursor >= 0 and seq != self.cursor + 1:
            # Дельты расходуют `seq`, но удаляются при терминале, поэтому
            # журнал завершённого запуска идёт с пропусками. Это контракт, а не
            # ошибка: WARNING срабатывал бы на каждом стриминговом запуске.
            self.logger.debug(
                'проекция: пропуск в нумерации событий',
                extra={
                    'expected_seq': self.cursor + 1,
                    'seq': seq,
                    'missing': seq - self.cursor - 1,
                    'run_id': self.run_id,
                },
            )
        self.cursor = seq
        # Payload из JSONB не валидируется `from_dict`: сужение к TypedDict своего
        # kind делается один раз в диспетчере, дальше помощники видят поля схемы.
        if kind in {EventKind.RUN_ACCEPTED, EventKind.RUN_STATUS}:
            self._run_status(cast('RunStatusPayload', payload))
        elif kind is EventKind.MESSAGE_DELTA:
            self._delta(cast('MessageDeltaPayload', payload))
        elif kind is EventKind.REASONING_DELTA:
            self._reasoning(cast('ReasoningDeltaPayload', payload))
        elif kind is EventKind.MESSAGE_FINAL:
            self._final(cast('MessageFinalPayload', payload))
        elif kind is EventKind.TODOS_UPDATED:
            self._set_todos(cast('TodosUpdatedPayload', payload))
        elif kind is EventKind.APPROVAL_REQUESTED:
            self._add_approvals(cast('ApprovalRequestedPayload', payload), proposals or {})
            self._activity_wait()
        elif kind is EventKind.APPROVAL_RESOLVED:
            self._approval_resolved(cast('ApprovalResolvedPayload', payload))
        elif kind is EventKind.TOOL_START:
            self._tool_start(cast('ToolStartPayload', payload))
        elif kind in {EventKind.TOOL_RESULT, EventKind.TOOL_ERROR}:
            self._tool_finish(cast('ToolResultPayload', payload))
        elif kind is EventKind.TOOL_DETAIL:
            self._activity_detail(cast('ToolDetailPayload', payload))
        elif kind is EventKind.DELEGATION_START:
            self._delegation_start(cast('DelegationStartPayload', payload))
        elif kind is EventKind.DELEGATION_DELTA:
            self._delegation_append(cast('DelegationDeltaPayload', payload), field='content')
        elif kind is EventKind.DELEGATION_REASONING:
            self._delegation_append(cast('DelegationReasoningPayload', payload), field='reasoning')
        elif kind is EventKind.DELEGATION_STATUS:
            self._delegation_status(cast('DelegationStatusPayload', payload))
        elif kind is EventKind.DELEGATION_RESULT:
            self._delegation_finish(cast('DelegationResultPayload', payload))
        elif kind is EventKind.RUN_TERMINAL:
            self._terminal(cast('RunTerminalPayload', payload))
        else:
            self.logger.debug(
                'проекция: тип события не обработан',
                extra={'event_kind': str(kind), 'seq': seq, 'run_id': self.run_id},
            )

    def _run_status(self, payload: RunStatusPayload) -> None:
        """Обновить статус запуска; `steering` сбрасывает недописанный ответ."""
        raw_status = str(payload.get('status') or '')
        if raw_status:
            status = _catalog_status(raw_status)
            if status:
                self.status = status
            else:
                # Старый UI с новым значением enum не должен показывать успех:
                # неизвестный статус — контрактный сбой, а не завершение.
                self._warn_unknown_status(raw_status)
                self.status = RunStatus.FAILED.value
        if payload.get('steering'):
            # Прерванный ради очереди ответ не считается частью финала:
            # продолжаем с чистой строки, а не склеиваем два ответа.
            self._reset_partial_answer()

    def _delta(self, payload: MessageDeltaPayload) -> None:
        """Дописать фрагмент модельного ответа."""
        self._append_delta(str(payload.get('text') or ''))

    def _reasoning(self, payload: ReasoningDeltaPayload) -> None:
        """Дописать фрагмент рассуждений в текущий ответ хода."""
        self._append_reasoning(str(payload.get('text') or ''))

    def _final(self, payload: MessageFinalPayload) -> None:
        """Заменить текст ответа финальным и прикрепить проверенные citations."""
        text = str(payload.get('text') or '')
        citations = citations_from_payloads(payload.get('citations'))
        if not text:
            return
        self._set_text(text)
        if citations:
            message = self.messages[self._assistant_slot()]
            message['citations'] = [citation.to_metadata() for citation in citations]

    def _set_todos(self, payload: TodosUpdatedPayload) -> None:
        """Заменить план задачи (снимок приходит целиком, а не дельтой)."""
        items = payload.get('todos')
        if not isinstance(items, (list, tuple)):
            return
        self.todos = [
            {'content': str(item.get('content') or ''), 'status': str(item.get('status') or 'pending')}
            for item in items
            if isinstance(item, Mapping) and str(item.get('content') or '').strip()
        ]

    def remove_approval(self, proposal_id: str) -> None:
        """Убрать решённую карточку."""
        self.approvals = [item for item in self.approvals if item['proposal_id'] != proposal_id]

    def _reset_partial_answer(self) -> None:
        """Очистить недописанный ответ ассистента текущего запуска."""
        if not 0 <= self.assistant_index < len(self.messages):
            return
        message = self.messages[self.assistant_index]
        if message.get('role') == 'assistant' and message.get('run_id') == self.run_id:
            message['text'] = ''

    def _assistant_slot(self) -> int:
        """Индекс сообщения ассистента текущего запуска; создаёт его при отсутствии.

        После reload история уже содержит ответ, а replay приходит с `run_id`:
        новый пузырь дублировал бы ленту и терял сохранённую оценку. Поэтому
        существующее сообщение того же запуска переиспользуется.
        """
        if 0 <= self.assistant_index < len(self.messages):
            message = self.messages[self.assistant_index]
            if message.get('role') == 'assistant' and message.get('run_id') == self.run_id:
                return self.assistant_index
        for index, message in enumerate(self.messages):
            if message.get('role') == 'assistant' and message.get('run_id') == self.run_id:
                self.assistant_index = index
                return index
        self.messages.append({'role': 'assistant', 'text': '', 'caveat': '', 'run_id': self.run_id, 'rating': '0'})
        self.assistant_index = len(self.messages) - 1
        return self.assistant_index

    def _append_delta(self, delta: str) -> None:
        """Дописать дельту в потоковое сообщение ассистента."""
        if not delta:
            return
        message = self.messages[self._assistant_slot()]
        message['text'] += delta
        if message.get('reasoning'):
            # Первый токен ответа закрывает рассуждения: подробности прячутся
            # до клика, а ответ остаётся главным в ленте.
            message['reasoning_collapsed'] = '1'

    def _append_reasoning(self, delta: str) -> None:
        """Дописать фрагмент рассуждений; хвост сверх лимита заменяется маркером."""
        if not delta:
            return
        message = self.messages[self._assistant_slot()]
        existing = str(message.get('reasoning') or '')
        if len(existing) > MAX_CARD_TEXT:
            return
        combined = existing + delta
        if len(combined) <= MAX_CARD_TEXT:
            message['reasoning'] = combined
        else:
            marker = _t('chat.activity.reasoning_truncated', self.locale, limit=MAX_CARD_TEXT)
            message['reasoning'] = combined[:MAX_CARD_TEXT] + marker
        if 'reasoning_collapsed' not in message:
            message['reasoning_collapsed'] = '1' if str(message.get('text') or '') else '0'

    def reasoning_for_run(self, run_id: str) -> str:
        """Вернуть накопленные рассуждения ответа указанного запуска."""
        for message in reversed(self.messages):
            if message.get('role') == 'assistant' and str(message.get('run_id') or '') == run_id:
                return str(message.get('reasoning') or '')
        return ''

    def _set_text(self, text: str) -> None:
        """Заменить текст сообщения ассистента (финал может быть короче черновика)."""
        if not text:
            return
        message = self.messages[self._assistant_slot()]
        message['text'] = text
        if message.get('reasoning'):
            message['reasoning_collapsed'] = '1'

    def _add_approvals(
        self,
        payload: ApprovalRequestedPayload,
        proposals: Mapping[str, dict[str, str]],
    ) -> None:
        """Добавить карточки подтверждения без дублей."""
        known = {item['proposal_id'] for item in self.approvals}
        for proposal_id in payload.get('proposal_ids') or []:
            key = str(proposal_id)
            if key in known:
                continue
            card = proposals.get(key)
            if card is None:
                self.logger.warning(
                    'проекция: карточка HITL не загружена',
                    extra={'proposal_id': key, 'run_id': self.run_id},
                )
                self.notice = _t('chat.notice.approval_failed', self.locale)
                self.notice_kind = 'error'
                continue
            self.approvals.append(dict(card))
            known.add(key)

    def _approval_resolved(self, payload: ApprovalResolvedPayload) -> None:
        """Снять решённые карточки и добавить журнальную квитанцию batch'а."""
        raw_ids = payload.get('proposal_ids')
        proposal_ids = [str(item) for item in raw_ids if str(item)] if isinstance(raw_ids, (list, tuple)) else []
        raw_decisions = payload.get('decisions')
        decisions = raw_decisions if isinstance(raw_decisions, Mapping) else {}
        for proposal_id in proposal_ids:
            self.remove_approval(proposal_id)
        if not proposal_ids:
            return
        approved = sum(1 for proposal_id in proposal_ids if str(decisions.get(proposal_id) or '') == 'approve')
        rejected = sum(1 for proposal_id in proposal_ids if str(decisions.get(proposal_id) or '') == 'reject')
        if approved + rejected != len(proposal_ids) or approved + rejected == 0:
            self.logger.warning(
                'проекция: approval.resolved без полного набора решений',
                extra={
                    'run_id': self.run_id,
                    'proposals': len(proposal_ids),
                    'decided': approved + rejected,
                },
            )
            self._refresh_activity()
            return
        receipt_id = f'{self.run_id}:{",".join(proposal_ids)}'
        if not any(item['receipt_id'] == receipt_id for item in self.receipts):
            self.receipts.append(
                {
                    'receipt_id': receipt_id,
                    'run_id': self.run_id,
                    'agent_id': str(payload.get('agent_id') or ''),
                    'approved': str(approved),
                    'rejected': str(rejected),
                    'proposal_ids': ','.join(proposal_ids),
                }
            )
        self._refresh_activity()

    def _terminal(self, payload: RunTerminalPayload) -> None:
        """Зафиксировать терминальный статус, финальный текст и сообщение."""
        context = payload.get('context')
        self.context_snapshot = dict(context) if isinstance(context, Mapping) else {}
        # Отсутствующий статус — не успех: контракт нарушен, честнее показать сбой.
        raw_status = payload.get('status')
        status = _catalog_status(raw_status) if raw_status else ''
        if status:
            self.status = status
        else:
            if raw_status:
                self._warn_unknown_status(str(raw_status))
            else:
                self.logger.warning('проекция: run.terminal без статуса', extra={'run_id': self.run_id})
            self.status = RunStatus.FAILED.value
        text, kind = _terminal_notice(self.status, payload, self.locale)
        if not text and self.status == RunStatus.AWAITING_DECISION.value:
            text, kind = _waiting_notice(_approval_scope(self.approvals), self.locale), 'info'
        if text:
            self.notice = text
            self.notice_kind = kind
        if self.status in _OUTCOME_STATUSES:
            detail = '' if self.status == RunStatus.CANCELLED.value else text
            self.record_terminal_outcome(self.status, detail)
        final_text = payload.get('final_text')
        if final_text:
            self._set_text(str(final_text))
        # После остановки подтверждать нечего: карточки не должны оставаться
        # кликабельными (proposals уже expired/rejected).
        if self.status != RunStatus.AWAITING_DECISION.value:
            self.approvals = []
        self.assistant_index = -1
        self._activity_settle()
        caveat = payload.get('answer_caveat')
        if isinstance(caveat, str) and caveat:
            # Серверная формулировка авторитетнее локальной: она же сохранена.
            self.answer_caveat = caveat


def terminal_notice(status: str, payload: Mapping[str, Any], locale: str = DEFAULT_LOCALE) -> tuple[str, str]:
    """Служебное сообщение терминального статуса: текст и тон.

    Публичная граница принимает payload из хранилища (JSONB журнала), поэтому
    сужение к объявленной схеме делается здесь; `error` всё равно проверяется
    на `Mapping`, потому что старая запись могла не иметь поля. Типизированная
    форма — у `_terminal_notice`, которую использует живой редуктор.

    Returns:
        Пару `(текст, тон)`; пустой текст — сообщать нечего.
    """
    return _terminal_notice(status, cast('RunTerminalPayload', payload), locale)


def terminal_restore_notice(
    status: str,
    payload: Mapping[str, Any],
    error_code: str = '',
    error_message: str = '',
    locale: str = DEFAULT_LOCALE,
) -> tuple[str, str]:
    """Сообщение терминального исхода с фолбэком на код записи запуска.

    Событие `run.terminal` могло не сохраниться; тогда причина есть только в
    `app.runs`. Сырой серверный текст не показывается: при отсутствии кода
    пользователь получает общее сообщение на своём языке.

    Returns:
        Пару `(текст, тон)`; пустой текст — сообщать нечего.
    """
    text, kind = terminal_notice(status, payload, locale)
    if text:
        return text, kind
    if error_code or error_message:
        hint = error_hint(str(error_code or ''), locale)
        base = translate_error(str(error_code or ''), locale)
        return f'{base} {hint}'.strip(), 'error'
    return '', kind


def _replay_activity(view: ChatView, events: Iterable[Any]) -> None:
    """Переиграть в проекцию только события шагов; остальная лента живёт отдельно."""
    for record in events:
        kind = getattr(record, 'kind', None)
        if kind not in _ACTIVITY_EVENTS:
            continue
        view.apply(seq=int(getattr(record, 'seq', 0)), kind=kind, payload=dict(record.payload))


def _activity_logger(logger: ReducerLogger | None) -> ReducerLogger:
    """Логгер проекции: stdlib-дефолт пакета, если сервер свой не передал."""
    return logger or logging.getLogger('src.ui_reflex.projection.chat')


def run_activity_view(
    events: Iterable[Any],
    *,
    locale: str = DEFAULT_LOCALE,
    logger: ReducerLogger | None = None,
    all_rows: bool = False,
) -> list[dict[str, Any]]:
    """Собрать строки действий по журналу запуска.

    Журнал хранит только безопасные payload, поэтому лента в «Истории»
    строится по тем же правилам, что и live-блок в чате, включая карточки
    субагентов (`delegation.*`). По умолчанию возвращается видимое окно
    `ACTIVITY_LIMIT`; `all_rows=True` отдаёт полный список для раскрытия шагов.
    `logger=None` — stdlib-дефолт пакета; сервер передаёт прикладной логгер.
    """
    view = ChatView(locale=locale, logger=_activity_logger(logger))
    _replay_activity(view, events)
    if all_rows:
        return [dict(row) for row in view._activity_rows]
    return view.activity


def approval_receipts_from_events(
    events: Iterable[Any],
    *,
    run_id: str = '',
    locale: str = DEFAULT_LOCALE,
    logger: ReducerLogger | None = None,
) -> list[dict[str, str]]:
    """Собрать журнальные квитанции HITL для восстановления ленты после reload."""
    view = ChatView(locale=locale, logger=_activity_logger(logger))
    view.run_id = run_id
    for record in events:
        if getattr(record, 'kind', None) is not EventKind.APPROVAL_RESOLVED:
            continue
        view.apply(seq=int(getattr(record, 'seq', 0)), kind=EventKind.APPROVAL_RESOLVED, payload=dict(record.payload))
    return [dict(item) for item in view.receipts]


def activity_group_from_events(
    events: Iterable[Any],
    *,
    run_id: str,
    locale: str = DEFAULT_LOCALE,
    logger: ReducerLogger | None = None,
) -> dict[str, Any] | None:
    """Собрать группу шагов завершённого запуска по его журналу.

    Восстанавливает след одного хода после reload: читаются только события
    этого `run_id`, поэтому история целиком в состояние не выгружается.
    Возвращает `None`, если у запуска не было шагов.
    """
    view = ChatView(locale=locale, logger=_activity_logger(logger))
    view.run_id = run_id
    _replay_activity(view, events)
    reasoning = view.reasoning_for_run(run_id)
    group = view._current_group()
    if group is None:
        if not reasoning:
            return None
        # Группа без строк шагов нужна только как носитель рассуждений хода:
        # заголовок сохраняет текст в состоянии, а лента не рисует пустую группу.
        group = {
            'kind': _TIMELINE_STEPS,
            'run_id': run_id,
            'summary': '',
            'summary_short': '',
            'severity': '',
            'hidden_label': '',
            'active': '0',
            'rows': [],
            'single': '0',
            'summary_kind': 'generic',
            'has_details': '0',
            'sample_label': '',
            'problems_note': '',
        }
    else:
        group = dict(group)
        group['active'] = '0'
        group['has_details'] = _activity_group_has_details(
            group.get('rows') or [],
            hidden_label=str(group.get('hidden_label') or ''),
            active='0',
        )
    group['active'] = '0'
    group['reasoning'] = reasoning
    return group
