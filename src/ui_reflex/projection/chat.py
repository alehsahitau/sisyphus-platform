"""Редуктор чата: события запуска → сообщения, HITL-карточки и действия агента.

Правила отображения (дельты, финал, карточки подтверждения, отмена) живут здесь
как чистые функции и не импортируют Reflex, поэтому `state.py` только
синхронизирует результат с `rx.State`. Адаптеры рабочей области — в
`projection.workspace`; общие структуры данных — в `projection.types`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, cast

from src.application.events import (
    ApprovalRequestedPayload,
    EventKind,
    MessageDeltaPayload,
    MessageFinalPayload,
    RunStatus,
    RunStatusPayload,
    RunTerminalPayload,
    TodosUpdatedPayload,
)
from src.application.tool_events import (
    DelegationDeltaPayload,
    DelegationReasoningPayload,
    DelegationResultPayload,
    DelegationStartPayload,
    DelegationStatusPayload,
    ToolDetailPayload,
    ToolResultPayload,
    ToolStartPayload,
    answer_caveat as _caveat_text,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.i18n.plural import plural
from src.ui_reflex.projection.types import SubagentCardView

_log = get_logger(__name__)

__all__ = [
    'STOP_STATUSES',
    'ChatView',
    'run_activity_view',
    'terminal_notice',
]

#: Причина деградации → ключ каталога (машинные коды не показываем).
_DEGRADED_REASON_KEYS: dict[str, str] = {
    'budget_finalize': 'chat.degraded.budget_finalize',
    'model_call_limit': 'chat.degraded.model_call_limit',
    'tool_call_limit': 'chat.degraded.tool_call_limit',
    'stuck_loop': 'chat.degraded.stuck_loop',
    'token_budget': 'chat.degraded.token_budget',
    'time_budget': 'chat.degraded.time_budget',
    'cost_budget': 'chat.degraded.cost_budget',
    'history_write_failed': 'chat.degraded.history_write_failed',
    'required_tool_unavailable': 'chat.degraded.required_tool_unavailable',
    'unconfirmed_write': 'chat.degraded.unconfirmed_write',
    'tool_error': 'chat.degraded.tool_error',
    'step_budget': 'chat.degraded.step_budget',
    'subagent_step_budget': 'chat.degraded.subagent_step_budget',
}
_DEGRADED_DEFAULT_KEY = 'chat.degraded.default'


#: Статусы, после которых polling прекращается (`awaiting_decision` — пауза).
STOP_STATUSES: frozenset[str] = frozenset(
    {
        RunStatus.AWAITING_DECISION.value,
        RunStatus.COMPLETED.value,
        RunStatus.DEGRADED.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
        RunStatus.INTERRUPTED.value,
    }
)


#: Инструменты с собственной подписью; остальные получают `generic`.
_TOOL_NAMES: frozenset[str] = frozenset(
    {
        'search_memory',
        'propose_memory',
        'propose_procedure',
        'fetch_public_document',
        'search_public_web',
    }
)

#: Префикс ключей подписи инструмента: `chat.tool.<name>.<stage>`.
_TOOL_KEY_PREFIX = {name: f'chat.tool.{name}' for name in _TOOL_NAMES}
_GENERIC_KEY_PREFIX = 'chat.tool.generic'
_MCP_KEY_PREFIX = 'chat.tool.mcp'

#: Вызов субагента: отдельная формулировка, чтобы не путать с инструментом.
_DELEGATION_TOOL = 'task'
_DELEGATION_KEY_PREFIX = 'chat.tool.delegation'

#: Причина сбоя → ключ каталога для интерфейса.
_ERROR_KEYS: dict[str, str] = {
    'source_unavailable': 'chat.tool_error.source_unavailable',
    'timeout': 'chat.tool_error.timeout',
    'rate_limited': 'chat.tool_error.rate_limited',
    'not_found': 'chat.tool_error.not_found',
    'access_denied': 'chat.tool_error.access_denied',
    'auth_required': 'chat.tool_error.auth_required',
    'unsupported_format': 'chat.tool_error.unsupported_format',
    'version_conflict': 'chat.tool_error.version_conflict',
    'invalid_input': 'chat.tool_error.invalid_input',
    'unknown_outcome': 'chat.tool_error.unknown_outcome',
    'limit_reached': 'chat.tool_error.limit_reached',
}
_ERROR_DEFAULT_KEY = 'chat.tool_error.default'

#: Сколько строк действия держим в чате; остальное уходит в историю запуска.
_ACTIVITY_LIMIT = 8

#: Виды элементов плоской ленты: сообщение и группа шагов запуска.
_TIMELINE_MESSAGE = 'message'
_TIMELINE_STEPS = 'steps'

#: Границы округления длительности: быстрее — «<0,1 с», дольше — целые секунды.
_FAST_MS = 100
_TEN_SECONDS_MS = 10_000

#: Статусы строки действия.
_ROW_RUNNING = 'running'
_ROW_OK = 'ok'
_ROW_EMPTY = 'empty'
_ROW_ERROR = 'error'
_ROW_CANCELLED = 'cancelled'
_ROW_UNKNOWN = 'unknown'
_ROW_WAIT = 'wait'

#: Статус карточки субагента → (статус строки, ключ подписи бейджа).
_CARD_STATUSES: dict[str, tuple[str, str]] = {
    'running': (_ROW_RUNNING, 'chat.activity.card_status.running'),
    'waiting': (_ROW_WAIT, 'chat.activity.card_status.waiting'),
    'complete': (_ROW_OK, 'chat.activity.card_status.complete'),
    'error': (_ROW_ERROR, 'chat.activity.card_status.error'),
    'cancelled': (_ROW_CANCELLED, 'chat.activity.card_status.cancelled'),
}

#: Итог `delegation.result` → статус карточки (пустой результат — не сбой).
_CARD_FINAL_STATUSES: dict[str, str] = {
    _ROW_OK: 'complete',
    _ROW_EMPTY: 'complete',
    _ROW_ERROR: 'error',
    _ROW_CANCELLED: 'cancelled',
    _ROW_UNKNOWN: 'error',
}

#: Предел накопленного текста карточки: state-переменная уходит в браузер
#: целиком на каждой дельте, поэтому держим хвост, а не всю историю.
_MAX_CARD_TEXT = 4000


def _t(key: str, locale: str, **values: object) -> str:
    """Подпись каталога с подстановкой плейсхолдеров для серверного текста."""
    return resolve(key, locale, **values)


def _catalog_status(raw: object) -> str:
    """Вернуть статус из `RunStatus` либо пустую строку для неизвестного значения."""
    try:
        return RunStatus(str(raw)).value
    except ValueError:
        return ''


def _card_fields(*, is_subagent: bool, subagent: str, locale: str) -> dict[str, str]:
    """Поля карточки в строке действия; у обычного инструмента они пустые."""
    if not is_subagent:
        return {
            'is_subagent': '0',
            'subagent': '',
            'card_status': '',
            'card_status_label': '',
            'content': '',
            'reasoning': '',
            'reasoning_collapsed': '0',
        }
    return {
        'is_subagent': '1',
        'subagent': subagent[:64],
        'card_status': 'running',
        'card_status_label': _t(_CARD_STATUSES['running'][1], locale),
        'content': '',
        'reasoning': '',
        'reasoning_collapsed': '1',
    }


@dataclass(slots=True)
class ChatView:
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
        timeline: Плоская лента сообщений и групп шагов в порядке чтения.
        locale: Язык интерфейса аккаунта для серверных текстов проекции.
    """

    messages: list[dict[str, str]] = field(default_factory=list)
    approvals: list[dict[str, str]] = field(default_factory=list)
    todos: list[dict[str, str]] = field(default_factory=list)
    status: str = 'idle'
    notice: str = ''
    notice_kind: str = 'info'
    cursor: int = -1
    run_id: str = ''
    assistant_index: int = -1
    locale: str = DEFAULT_LOCALE
    activity: list[dict[str, str]] = field(default_factory=list)
    activity_summary: str = ''
    activity_summary_short: str = ''
    activity_severity: str = 'idle'
    activity_announce: str = ''
    activity_hidden_count: int = 0
    answer_caveat: str = ''
    _activity_rows: list[dict[str, str]] = field(default_factory=list, repr=False, compare=False)
    _activity_calls: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)

    @property
    def has_activity(self) -> bool:
        """Вернуть `True`, если есть что показывать в блоке действий."""
        return bool(self.activity_rows_shown)

    @property
    def activity_rows_shown(self) -> list[dict[str, str]]:
        """Строки, которые сейчас видит пользователь."""
        return self.activity

    @property
    def timeline(self) -> list[dict[str, str]]:
        """Плоская лента разговора: сообщения и группа шагов в порядке чтения.

        Шаги запуска стоят перед ответом того же запуска: читатель видит, что
        агент проверял, до вывода. Пока ответа нет, группа замыкает ленту, а не
        висит отдельной панелью. Группа одна, потому что `start_turn` закрывает
        прошлый запуск; шаги прошлых ходов в ленту не возвращаются.
        """
        steps = self._steps_item()
        steps_run_id = steps['run_id'] if steps is not None else ''
        items: list[dict[str, str]] = []
        placed = False
        for index, message in enumerate(self.messages):
            if steps is not None and not placed and _anchors_answer(message, steps_run_id):
                items.append(steps)
                placed = True
            items.append(_message_item(index, message, streaming=self._streams(message)))
        if steps is not None and not placed:
            items.append(steps)
        return items

    def _streams(self, message: Mapping[str, str]) -> bool:
        """Дописывается ли сейчас именно это сообщение.

        Признак живёт на конкретном пузыре, а не на всём экране: сглаживать
        хвост можно только там, куда приходят дельты. Завершённая история
        после reload, share-срез и прошлые ходы остаются без признака; ответ
        возобновлённого запуска его сохраняет, потому что снова получает
        дельты.
        """
        return (
            message.get('role') == 'assistant'
            and bool(self.run_id)
            and message.get('run_id') == self.run_id
            and not self.is_stopped
        )

    def _steps_item(self) -> dict[str, str] | None:
        """Группа шагов текущего запуска или `None`, если действий не было."""
        if not self.activity:
            return None
        return {
            'kind': _TIMELINE_STEPS,
            'run_id': self._steps_run_id(),
            'summary': self.activity_summary,
            'summary_short': self.activity_summary_short,
            'severity': self.activity_severity,
        }

    def _steps_run_id(self) -> str:
        """Запуск, которому принадлежат строки действий.

        Строка помнит свой запуск: после отмены `run_id` проекта обнуляется, а
        группа обязана остаться при своём ответе, а не уехать под него.
        """
        for row in self._activity_rows:
            run_id = row.get('run_id', '')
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
        _log.warning(
            'проекция: неизвестный статус запуска',
            extra={'run_id': self.run_id, 'raw_status': raw_status[:64]},
        )

    def start_turn(self, prompt: str, *, run_id: str) -> None:
        """Начать новый пользовательский ход (историю сообщений не стираем)."""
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
            _log.debug('проекция: событие уже применено', extra={'seq': seq, 'cursor': self.cursor})
            return
        if self.cursor >= 0 and seq != self.cursor + 1:
            # Дельты расходуют `seq`, но удаляются при терминале, поэтому
            # журнал завершённого запуска идёт с пропусками. Это контракт, а не
            # ошибка: WARNING срабатывал бы на каждом стриминговом запуске.
            _log.debug(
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
        elif kind is EventKind.MESSAGE_FINAL:
            self._final(cast('MessageFinalPayload', payload))
        elif kind is EventKind.TODOS_UPDATED:
            self._set_todos(cast('TodosUpdatedPayload', payload))
        elif kind is EventKind.APPROVAL_REQUESTED:
            self._add_approvals(cast('ApprovalRequestedPayload', payload), proposals or {})
            self._activity_wait()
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
            _log.debug(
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

    def _final(self, payload: MessageFinalPayload) -> None:
        """Заменить текст ответа финальным."""
        self._set_text(str(payload.get('text') or ''))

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
        self.messages[self._assistant_slot()]['text'] += delta

    def _set_text(self, text: str) -> None:
        """Заменить текст сообщения ассистента (финал может быть короче черновика)."""
        if not text:
            return
        self.messages[self._assistant_slot()]['text'] = text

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
                _log.warning(
                    'проекция: карточка HITL не загружена',
                    extra={'proposal_id': key, 'run_id': self.run_id},
                )
                self.notice = _t('chat.notice.approval_failed', self.locale)
                self.notice_kind = 'error'
                continue
            self.approvals.append(dict(card))
            known.add(key)

    def _terminal(self, payload: RunTerminalPayload) -> None:
        """Зафиксировать терминальный статус, финальный текст и сообщение."""
        # Отсутствующий статус — не успех: контракт нарушен, честнее показать сбой.
        raw_status = payload.get('status')
        status = _catalog_status(raw_status) if raw_status else ''
        if status:
            self.status = status
        else:
            if raw_status:
                self._warn_unknown_status(str(raw_status))
            else:
                _log.warning('проекция: run.terminal без статуса', extra={'run_id': self.run_id})
            self.status = RunStatus.FAILED.value
        text, kind = _terminal_notice(self.status, payload, self.locale)
        if not text and self.status == RunStatus.AWAITING_DECISION.value:
            text, kind = _waiting_notice(_approval_scope(self.approvals), self.locale), 'info'
        if text:
            self.notice = text
            self.notice_kind = kind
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

    def _reset_activity(self) -> None:
        """Очистить след прошлого запуска."""
        self.activity = []
        self._activity_rows = []
        self._activity_calls = {}
        self.activity_summary = ''
        self.activity_summary_short = ''
        self.activity_severity = 'idle'
        self.activity_announce = ''
        self.activity_hidden_count = 0
        self.answer_caveat = ''

    def _tool_start(self, payload: ToolStartPayload) -> None:
        """Добавить строку действия обычного инструмента."""
        self._activity_start(
            call_id=str(payload.get('call_id') or ''),
            tool=str(payload.get('tool') or ''),
            subagent='',
            attempt=int(payload.get('attempt') or 1),
            affects=str(payload.get('affects') or ''),
            server_label=str(payload.get('server_label') or ''),
            scope=str(payload.get('scope') or 'root'),
            delegation=False,
        )

    def _delegation_start(self, payload: DelegationStartPayload) -> None:
        """Добавить карточку субагента по `delegation.start`."""
        self._activity_start(
            call_id=str(payload.get('call_id') or ''),
            tool=_DELEGATION_TOOL,
            subagent=str(payload.get('subagent') or ''),
            attempt=1,
            affects='',
            server_label='',
            scope='delegation',
            delegation=True,
        )

    def _activity_start(
        self,
        *,
        call_id: str,
        tool: str,
        subagent: str,
        attempt: int,
        affects: str,
        server_label: str,
        scope: str,
        delegation: bool,
    ) -> None:
        """Создать или обновить строку действия по уже разобранным полям."""
        if not call_id or not tool:
            return
        changes = self._activity_calls.get(call_id)
        row: dict[str, str] | None
        if changes is None:
            changes = {
                'tool': tool,
                'attempt': attempt,
                'affects': affects,
                'server_label': server_label,
                'started': monotonic(),
            }
            self._activity_calls[call_id] = changes
            row = {
                'row_id': call_id,
                'run_id': self.run_id,
                **_card_fields(is_subagent=delegation, subagent=subagent, locale=self.locale),
                'label': _action_label(tool, 'running', self.locale, changes['server_label']),
                'status': _ROW_RUNNING,
                'status_label': _t(_ROW_STATUS_KEYS[_ROW_RUNNING], self.locale),
                'detail': '',
                'duration': '',
                'duration_ms': '0',
                'attempts': str(attempt),
                'attempts_label': _attempts_label(attempt, self.locale),
                'scope': scope,
                'is_problem': '0',
                'affects': changes['affects'],
                'args_preview': '',
                'result_preview': '',
                'args_truncated': '0',
                'result_truncated': '0',
            }
            self._activity_rows.append(row)
        else:
            changes['attempt'] = attempt
            row = self._row(call_id)
            if row is not None:
                row['attempts'] = str(attempt)
                row['attempts_label'] = _attempts_label(attempt, self.locale)
                if delegation and subagent and not row.get('subagent'):
                    row['subagent'] = subagent[:64]
        self.activity_announce = (
            _t('chat.activity.announce.started', self.locale, label=_announce_text(row['label']))
            if row is not None
            else ''
        )
        self._refresh_activity()

    def _tool_finish(self, payload: ToolResultPayload) -> None:
        """Закрыть строку действия по `tool.result`/`tool.error`."""
        self._activity_finish(
            call_id=str(payload.get('call_id') or ''),
            tool=str(payload.get('tool') or ''),
            subagent='',
            attempt=int(payload.get('attempt') or 1),
            affects=str(payload.get('affects') or ''),
            scope=str(payload.get('scope') or 'root'),
            outcome=str(payload.get('outcome') or 'ok'),
            error_code=str(payload.get('error_code') or ''),
            duration_ms=int(payload.get('duration_ms') or 0),
            delegation=False,
        )

    def _delegation_finish(self, payload: DelegationResultPayload) -> None:
        """Закрыть карточку субагента по `delegation.result`."""
        self._activity_finish(
            call_id=str(payload.get('call_id') or ''),
            tool=_DELEGATION_TOOL,
            subagent=str(payload.get('subagent') or ''),
            attempt=1,
            affects='',
            scope=str(payload.get('scope') or 'root'),
            outcome=str(payload.get('outcome') or 'ok'),
            error_code=str(payload.get('error_code') or ''),
            duration_ms=int(payload.get('duration_ms') or 0),
            delegation=True,
        )

    def _activity_finish(  # noqa: PLR0913 - поля строки передаются явно, без повторного разбора payload
        self,
        *,
        call_id: str,
        tool: str,
        subagent: str,
        attempt: int,
        affects: str,
        scope: str,
        outcome: str,
        error_code: str,
        duration_ms: int,
        delegation: bool,
    ) -> None:
        """Обновить строку действия по уже разобранным полям завершения."""
        if not call_id:
            return
        changes = self._activity_calls.get(call_id, {})
        tool = str(changes.get('tool') or tool)
        server_label = str(changes.get('server_label') or '')
        affects = affects or str(changes.get('affects') or '')
        started = changes.get('started')
        if started is not None and not duration_ms:
            duration_ms = int((monotonic() - float(started)) * 1000)

        row = self._row(call_id)
        if row is None:
            row = {
                'row_id': call_id,
                'run_id': self.run_id,
                **_card_fields(is_subagent=delegation, subagent=subagent, locale=self.locale),
                'label': _action_label(tool, 'running', self.locale, server_label),
                'status': _ROW_RUNNING,
                'status_label': _t(_ROW_STATUS_KEYS[_ROW_RUNNING], self.locale),
                'detail': '',
                'duration': '',
                'duration_ms': '0',
                'attempts': str(attempt),
                'attempts_label': _attempts_label(attempt, self.locale),
                'scope': scope,
                'is_problem': '0',
                'affects': affects,
                'args_preview': '',
                'result_preview': '',
                'args_truncated': '0',
                'result_truncated': '0',
            }
            self._activity_rows.append(row)

        status = _outcome_row_status(outcome)
        attempt = attempt or int(row['attempts'])
        row.update(
            {
                'label': _action_label(tool, 'done' if status == _ROW_OK else 'failed', self.locale, server_label),
                'status': status,
                'status_label': _t(_ROW_STATUS_KEYS[status], self.locale),
                'detail': _outcome_detail(outcome, error_code, self.locale),
                'duration': _format_duration(duration_ms, self.locale),
                'duration_ms': str(max(0, duration_ms)),
                'attempts': str(attempt),
                'attempts_label': _attempts_label(attempt, self.locale),
                'is_problem': '0' if status in {_ROW_OK, _ROW_EMPTY} else '1',
                'affects': affects,
            }
        )
        if delegation:
            card_status = _CARD_FINAL_STATUSES.get(status, 'error')
            row['card_status'] = card_status
            row['card_status_label'] = _t(_CARD_STATUSES[card_status][1], self.locale)
            # Завершённая проверка сворачивает потоковый текст: он уже не меняется.
            row['reasoning_collapsed'] = '1'
            if not row.get('subagent'):
                row['subagent'] = subagent[:64]
        if status == _ROW_ERROR:
            self.activity_announce = _t(
                'chat.activity.announce.failed',
                self.locale,
                detail=row['detail'] or _t('chat.activity.detail.failed', self.locale),
            )
        elif status == _ROW_EMPTY:
            self.activity_announce = _t('chat.activity.announce.empty', self.locale)
        self._refresh_activity()

    def _activity_detail(self, payload: ToolDetailPayload) -> None:
        """Прикрепить маскированные превью к строке действия."""
        call_id = str(payload.get('call_id') or '')
        row = self._row(call_id)
        if row is None:
            return
        row.update(
            {
                'args_preview': str(payload.get('args_preview') or ''),
                'result_preview': str(payload.get('result_preview') or ''),
                'args_truncated': '1' if payload.get('args_truncated') else '0',
                'result_truncated': '1' if payload.get('result_truncated') else '0',
            }
        )
        self._refresh_activity()

    def _delegation_row(
        self,
        payload: DelegationDeltaPayload | DelegationReasoningPayload | DelegationStatusPayload,
    ) -> dict[str, str] | None:
        """Найти или создать строку карточки субагента по `call_id`.

        `delegation.delta`/`delegation.status` могут прийти раньше
        `delegation.start` (например, журнал читается с середины запуска),
        поэтому карточка создаётся по первому событию: терять поток из-за
        порядка доставки нельзя.
        """
        call_id = str(payload.get('call_id') or '')
        if not call_id:
            return None
        row = self._row(call_id)
        if row is not None:
            if row.get('is_subagent') != '1':
                _log.warning(
                    'проекция: событие субагента пришло на строку инструмента',
                    extra={'call_id': call_id, 'run_id': self.run_id},
                )
                return None
            return row
        self._activity_calls.setdefault(
            call_id,
            {
                'tool': _DELEGATION_TOOL,
                'attempt': 1,
                'affects': '',
                'server_label': '',
                'started': monotonic(),
            },
        )
        row = {
            'row_id': call_id,
            'run_id': self.run_id,
            **_card_fields(is_subagent=True, subagent=str(payload.get('subagent') or ''), locale=self.locale),
            'label': _action_label(_DELEGATION_TOOL, 'running', self.locale),
            'status': _ROW_RUNNING,
            'status_label': _t(_ROW_STATUS_KEYS[_ROW_RUNNING], self.locale),
            'detail': '',
            'duration': '',
            'duration_ms': '0',
            'attempts': '1',
            'attempts_label': _attempts_label(1, self.locale),
            'scope': 'delegation',
            'is_problem': '0',
            'affects': '',
        }
        self._activity_rows.append(row)
        return row

    def _delegation_append(
        self,
        payload: DelegationDeltaPayload | DelegationReasoningPayload,
        *,
        field: str,
    ) -> None:
        """Дописать фрагмент потока субагента в свою секцию карточки.

        Args:
            payload: Payload `delegation.delta` или `delegation.reasoning`.
            field: `content` для видимого ответа, `reasoning` для thinking:
                смешивать их нельзя, у секций разное место в раскрытии.
        """
        text = str(payload.get('text') or '')
        if not text:
            return
        row = self._delegation_row(payload)
        if row is None:
            return
        row[field] = (row.get(field, '') + text)[-_MAX_CARD_TEXT:]
        self._refresh_activity()

    def _delegation_status(self, payload: DelegationStatusPayload) -> None:
        """Обновить статус карточки; неизвестный статус считается сбоем."""
        status = str(payload.get('status') or '')
        if status not in _CARD_STATUSES:
            status = 'error'
        row = self._delegation_row(payload)
        if row is None:
            return
        row_status, card_label_key = _CARD_STATUSES[status]
        row['card_status'] = status
        row['card_status_label'] = _t(card_label_key, self.locale)
        row['status'] = row_status
        row['status_label'] = _t(_ROW_STATUS_KEYS[row_status], self.locale)
        if status in {'complete', 'error', 'cancelled'}:
            row['reasoning_collapsed'] = '1'
            row['is_problem'] = '0' if status == 'complete' else '1'
            row['label'] = _action_label(_DELEGATION_TOOL, 'done' if status == 'complete' else 'failed', self.locale)
        if not row.get('subagent'):
            row['subagent'] = str(payload.get('subagent') or '')[:64]
        self._refresh_activity()

    def _activity_wait(self) -> None:
        """Показать паузу на подтверждение в сводке."""
        self.activity_announce = _t('chat.activity.announce.wait', self.locale)
        self._refresh_activity(waiting=True)

    def _activity_settle(self) -> None:
        """Закрыть незавершённые строки по терминальному статусу запуска."""
        status = self.status
        if status == RunStatus.CANCELLED.value:
            row_status = _ROW_CANCELLED
        elif status in {RunStatus.FAILED.value, RunStatus.DEGRADED.value}:
            row_status = _ROW_ERROR if status == RunStatus.FAILED.value else _ROW_UNKNOWN
        elif status == RunStatus.INTERRUPTED.value:
            row_status = _ROW_UNKNOWN
        else:
            row_status = ''
        if row_status:
            for row in self._activity_rows:
                if row['status'] not in {_ROW_RUNNING, _ROW_WAIT}:
                    continue
                row['status'] = row_status
                row['status_label'] = _t(_ROW_STATUS_KEYS[row_status], self.locale)
                row['is_problem'] = '1'
                row['detail'] = row['detail'] or _settle_detail(row_status, self.locale)
                if row.get('is_subagent') == '1':
                    card_status = _CARD_FINAL_STATUSES.get(row_status, 'error')
                    row['card_status'] = card_status
                    row['card_status_label'] = _t(_CARD_STATUSES[card_status][1], self.locale)
                    row['reasoning_collapsed'] = '1'
        self._refresh_activity()

    def _row(self, call_id: str) -> dict[str, str] | None:
        """Найти строку по идентификатору вызова."""
        for row in self._activity_rows:
            if row['row_id'] == call_id:
                return row
        return None

    def _refresh_activity(self, *, waiting: bool = False) -> None:
        """Пересчитать видимые строки, сводку и оговорку к ответу."""
        self.activity = _visible_rows(self._activity_rows)
        self.activity_hidden_count = max(0, len(self._activity_rows) - len(self.activity))
        summary, short, severity = _activity_summary(
            self._activity_rows,
            status=self.status,
            waiting=waiting or self.status == RunStatus.AWAITING_DECISION.value,
            has_tool=_approval_scope(self.approvals),
            locale=self.locale,
        )
        self.activity_summary = summary
        self.activity_summary_short = short
        self.activity_severity = severity
        self.answer_caveat = _answer_caveat(self._activity_rows)


def _anchors_answer(message: Mapping[str, str], run_id: str) -> bool:
    """Вернуть `True`, если сообщение — ответ того же запуска, что и шаги."""
    return bool(run_id) and message.get('role') == 'assistant' and message.get('run_id') == run_id


def _message_item(index: int, message: Mapping[str, str], *, streaming: bool = False) -> dict[str, str]:
    """Элемент ленты для сообщения: поля пузыря переносятся без потерь.

    `streaming` — признак текущего потока: `'1'` только у ответа, который ещё
    дописывается. Компонент переводит его в `data-streaming` пузыря.
    """
    return {
        'kind': _TIMELINE_MESSAGE,
        'index': str(index),
        'run_id': str(message.get('run_id') or ''),
        'role': str(message.get('role') or ''),
        'text': str(message.get('text') or ''),
        'caveat': str(message.get('caveat') or ''),
        'rating': str(message.get('rating') or '0'),
        'streaming': '1' if streaming else '',
    }


_ROW_STATUS_KEYS: dict[str, str] = {
    _ROW_RUNNING: 'chat.activity.row_status.running',
    _ROW_OK: 'chat.activity.row_status.ok',
    _ROW_EMPTY: 'chat.activity.row_status.empty',
    _ROW_ERROR: 'chat.activity.row_status.error',
    _ROW_CANCELLED: 'chat.activity.row_status.cancelled',
    _ROW_UNKNOWN: 'chat.activity.row_status.unknown',
    _ROW_WAIT: 'chat.activity.row_status.wait',
}


def _action_label(tool: str, stage: str, locale: str, server_label: str = '') -> str:
    """Подпись действия: субагент, MCP-инструмент или обычный инструмент."""
    if tool == _DELEGATION_TOOL:
        return _t(f'{_DELEGATION_KEY_PREFIX}.{stage}', locale)
    return _tool_phrase(tool, stage, locale, server_label)


def _tool_phrase(tool: str, stage: str, locale: str, server_label: str = '') -> str:
    """Подпись инструмента без имени API.

    Args:
        tool: Имя инструмента.
        stage: `running`, `done` или `failed`.
        locale: Язык интерфейса аккаунта.
        server_label: Санитизированное имя MCP-сервера.

    Returns:
        Готовая строка для интерфейса.
    """
    if tool.startswith('mcp__'):
        label = server_label or _t(f'{_MCP_KEY_PREFIX}.external', locale)
        return _t(f'{_MCP_KEY_PREFIX}.{stage}', locale, label=label)
    prefix = _TOOL_KEY_PREFIX.get(tool, _GENERIC_KEY_PREFIX)
    return _t(f'{prefix}.{stage}', locale)


def _attempt_count(row: Mapping[str, str]) -> int:
    """Номер последней попытки строки: `1` — повтора не было.

    Значение приходит из payload как строка и может отсутствовать у `wait`-строк,
    поэтому парсинг терпимый: сломанное число считается первой попыткой.
    """
    try:
        return max(1, int(row.get('attempts') or 1))
    except (TypeError, ValueError):
        return 1


def _attempts_label(attempt: int, locale: str) -> str:
    """Подпись повтора: `· 2 попытки` / `· 2 attempts`."""
    return f'· {plural(attempt, "chat.activity.attempts", locale)}'


def _outcome_row_status(outcome: str) -> str:
    """Перевести итог вызова в статус строки."""
    if outcome == 'ok':
        return _ROW_OK
    if outcome == 'empty':
        return _ROW_EMPTY
    if outcome == 'cancelled':
        return _ROW_CANCELLED
    if outcome == 'error':
        return _ROW_ERROR
    return _ROW_UNKNOWN


def _outcome_detail(outcome: str, error_code: str, locale: str = DEFAULT_LOCALE) -> str:
    """Короткая причина для строки действия."""
    if outcome == 'empty':
        return _t('chat.activity.detail.empty', locale)
    if outcome == 'unknown':
        return _t('chat.activity.detail.unknown', locale)
    if outcome != 'error':
        return ''
    return _t(_ERROR_KEYS.get(error_code, _ERROR_DEFAULT_KEY), locale)


def _settle_detail(row_status: str, locale: str = DEFAULT_LOCALE) -> str:
    """Причина незавершённой строки после остановки запуска."""
    if row_status == _ROW_CANCELLED:
        return _t('chat.activity.settle.cancelled', locale)
    if row_status == _ROW_UNKNOWN:
        return _t('chat.activity.settle.unknown', locale)
    return _t('chat.activity.settle.incomplete', locale)


def _format_duration(ms: int, locale: str = DEFAULT_LOCALE) -> str:
    """Длительность в секундах по локали; очень быстрые вызовы не скрываются."""
    if ms < _FAST_MS:
        return _t('chat.activity.duration_fast', locale)
    if ms < _TEN_SECONDS_MS:
        value = f'{ms / 1000:.1f}'.replace('.', ',') if locale != 'en' else f'{ms / 1000:.1f}'
        return _t('chat.activity.duration', locale, value=value)
    return _t('chat.activity.duration', locale, value=str(round(ms / 1000)))


def _announce_text(label: str) -> str:
    """Убрать многоточие из подписи для скринридера."""
    return label.rstrip('…').strip()


def _visible_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """Выбрать до лимита строк: сначала проблемы и ожидание, затем последние."""
    if len(rows) <= _ACTIVITY_LIMIT:
        return [dict(row) for row in rows]
    indexed = list(enumerate(rows))
    priority = [item for item in indexed if item[1]['is_problem'] == '1' or item[1]['status'] == _ROW_WAIT]
    # Свежие проблемы важнее старых: при потоке сбоев нужен последний.
    chosen = {index for index, _ in priority[-_ACTIVITY_LIMIT:]}
    for index, _ in reversed(indexed):
        if len(chosen) >= _ACTIVITY_LIMIT:
            break
        chosen.add(index)
    return [dict(rows[index]) for index in sorted(chosen)]


def _approval_scope(approvals: list[dict[str, str]]) -> bool:
    """Есть ли среди ожидающих карточек внешние действия.

    Внешним действием считаются вызов MCP-инструмента и обращение в
    поддержку: оба вида подтверждаются как разрешение side effect.
    """
    return any(item.get('kind') in {'mcp_tool', 'support_issue'} for item in approvals)


def _waiting_notice(has_tool: bool, locale: str = DEFAULT_LOCALE) -> str:
    """Текст паузы: пользователь должен понимать, что именно подтверждает."""
    if has_tool:
        return _t('chat.waiting.notice.tool', locale)
    return _t('chat.status_awaiting_decision', locale)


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


def _terminal_notice(
    status: str,
    payload: RunTerminalPayload,
    locale: str = DEFAULT_LOCALE,
) -> tuple[str, str]:
    """Собрать сообщение терминального исхода из объявленных полей payload."""
    error = payload.get('error')
    if isinstance(error, Mapping) and error.get('message'):
        return str(error['message']), 'error'
    if status == RunStatus.DEGRADED.value:
        reason = str(payload.get('degraded_reason') or '')
        text = _t(_DEGRADED_REASON_KEYS.get(reason, _DEGRADED_DEFAULT_KEY), locale)
        return _t('chat.notice.degraded', locale, reason=text), 'info'
    if status == RunStatus.CANCELLED.value:
        return _t('chat.notice.cancelled', locale), 'info'
    return '', 'info'


def _waiting_summary(has_tool: bool, locale: str = DEFAULT_LOCALE) -> tuple[str, str]:
    """Короткая и полная сводка блока действий на паузе."""
    if has_tool:
        return _t('chat.waiting.summary.tool', locale), _t('chat.waiting.summary.tool_short', locale)
    return _t('chat.activity.row_status.wait', locale), _t('chat.status_awaiting_decision', locale)


def _activity_summary(  # noqa: C901, PLR0911 - линейный разбор статусов запуска
    rows: list[dict[str, str]],
    *,
    status: str,
    waiting: bool,
    has_tool: bool = False,
    locale: str = DEFAULT_LOCALE,
) -> tuple[str, str, str]:
    """Собрать сводку, короткую сводку и тональность блока действий."""
    if waiting:
        summary, short = _waiting_summary(has_tool, locale)
        return summary, short, 'wait'
    if status == RunStatus.CANCELLED.value:
        cancelled = sum(1 for row in rows if row['status'] == _ROW_CANCELLED)
        tail = f' · {_t("chat.activity.cancelled_tail", locale, count=cancelled)}' if cancelled else ''
        return (
            f'{_t("chat.activity.cancelled", locale)}{tail}',
            _t('chat.activity.cancelled_short', locale),
            'unknown',
        )
    if status == RunStatus.INTERRUPTED.value:
        return (
            _t('chat.activity.interrupted', locale),
            _t('chat.activity.interrupted_short', locale),
            'unknown',
        )
    if status == RunStatus.FAILED.value:
        return _t('chat.activity.failed', locale), _t('chat.activity.failed_short', locale), 'error'
    if status == RunStatus.DEGRADED.value:
        return _t('chat.activity.degraded', locale), _t('chat.activity.degraded_short', locale), 'warn'
    if not rows:
        return '', '', 'idle'

    active = [row for row in rows if row['status'] == _ROW_RUNNING]
    if active:
        if len(active) > 1:
            return (
                plural(len(active), 'chat.activity.active_many', locale),
                plural(len(active), 'chat.activity.active_many_short', locale),
                'running',
            )
        last = active[-1]['label']
        total = _total_duration(rows, locale)
        suffix = f' · {total}' if total else ''
        return f'{last}{suffix}', _announce_text(last), 'running'

    failed = [row for row in rows if row['status'] == _ROW_ERROR]
    total = _total_duration(rows, locale)
    if failed:
        reason = failed[-1]['detail'] or _t('chat.activity.detail.failed', locale)
        return (
            _t('chat.activity.failed_action', locale, reason=reason),
            _t('chat.activity.failed_action_short', locale, reason=reason),
            'error',
        )
    if any(row['status'] == _ROW_UNKNOWN for row in rows):
        return (
            _t('chat.activity.unknown', locale),
            _t('chat.activity.unknown_short', locale),
            'error',
        )
    done = sum(1 for row in rows if row['status'] in {_ROW_OK, _ROW_EMPTY})
    if done:
        # «Повтор» — это лишняя попытка сверх первой: строка с двумя попытками
        # даёт один повтор, а не два. Ноль повторов не показывается вовсе.
        retried = sum(max(0, _attempt_count(row) - 1) for row in rows)
        suffix = f' · {plural(retried, "chat.activity.retry_suffix", locale)}' if retried else ''
        summary = plural(done, 'chat.activity.done_many', locale)
        short = plural(done, 'chat.activity.done_many_short', locale)
        if total:
            summary = f'{summary} · {total}'
            short = f'{short} · {total}'
        return (f'{summary}{suffix}', f'{short}{suffix}', 'ok')
    return (
        _t('chat.activity.processing', locale),
        _t('chat.activity.processing_short', locale),
        'running',
    )


def _total_duration(rows: list[dict[str, str]], locale: str = DEFAULT_LOCALE) -> str:
    """Суммарная длительность завершённых строк (в миллисекундах, а не по тексту)."""
    total = 0
    for row in rows:
        try:
            total += max(0, int(row.get('duration_ms') or 0))
        except (TypeError, ValueError):
            continue
    return _format_duration(total, locale) if total else ''


def _answer_caveat(rows: list[dict[str, str]]) -> str:
    """Сформулировать оговорку к ответу по незавершённым проверкам."""
    return _caveat_text(
        [(row['status'] if row['status'] in {_ROW_ERROR, _ROW_UNKNOWN} else '', row.get('affects', '')) for row in rows]
    )


def run_activity_view(events: Iterable[Any], *, locale: str = DEFAULT_LOCALE) -> list[dict[str, str]]:
    """Собрать строки действий по журналу запуска.

    Журнал хранит только безопасные payload, поэтому лента в «Истории»
    строится по тем же правилам, что и live-блок в чате.
    """
    view = ChatView(locale=locale)
    for record in events:
        kind = getattr(record, 'kind', None)
        if kind not in {
            EventKind.TOOL_START,
            EventKind.TOOL_RESULT,
            EventKind.TOOL_ERROR,
            EventKind.TOOL_DETAIL,
        }:
            continue
        view.apply(seq=int(getattr(record, 'seq', 0)), kind=kind, payload=dict(record.payload))
    return view.activity
