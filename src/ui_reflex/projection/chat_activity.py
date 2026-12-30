"""Activity-mixin редуктора чата: строки шагов, субагенты, сводки и объявления.

Методы работают с полями `ChatView` и не импортируют UI-фреймворк; вынесены
из `chat`, чтобы редуктор событий и трекинг действий делили файл меньше 1000 строк.
"""

from __future__ import annotations

from time import monotonic
from typing import TYPE_CHECKING, Any

from src.application.events import RunStatus
from src.ui_reflex.projection.activity_preview import build_activity_preview, empty_preview, first_line
from src.ui_reflex.projection.chat_common import (
    _CARD_FINAL_STATUSES,
    _CARD_STATUSES,
    _DELEGATION_TOOL,
    _KNOWN_AFFECTS,
    _ROW_CANCELLED,
    _ROW_EMPTY,
    _ROW_ERROR,
    _ROW_OK,
    _ROW_RUNNING,
    _ROW_UNKNOWN,
    _ROW_WAIT,
    MAX_CARD_TEXT,
    _card_fields,
    _t,
)
from src.ui_reflex.projection.chat_format import (
    _ROW_STATUS_KEYS,
    _action_kind,
    _action_label,
    _activity_summary,
    _announce_text,
    _answer_caveat,
    _approval_scope,
    _attempts_label,
    _outcome_detail,
    _outcome_row_status,
    _settle_detail,
    _status_stage,
    _visible_rows,
    format_duration,
    subagent_kind,
)

_SOURCE_PREVIEW_KINDS: frozenset[str] = frozenset({'memory', 'document', 'page'})
_SOURCE_NAMED_TOOLS: frozenset[str] = frozenset(
    {
        'search_memory',
        'search_public_web',
        'read_document',
        'fetch_public_document',
    }
)


#: Инструменты записи с побочным эффектом: неизвестный исход требует проверки,
#: а не общей фразы «результат неизвестен».
_SIDE_EFFECT_WRITE_TOOLS: frozenset[str] = frozenset({'propose_support_issue', 'propose_memory_note'})


def _outcome_from_status(status: str) -> str:
    """Итог вызова по статусу строки для повторного расчёта превью."""
    if status == _ROW_OK:
        return 'ok'
    if status == _ROW_EMPTY:
        return 'empty'
    if status == _ROW_ERROR:
        return 'error'
    if status == _ROW_CANCELLED:
        return 'cancelled'
    if status == _ROW_UNKNOWN:
        return 'unknown'
    return ''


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
    from src.ui_reflex.projection.chat_common import ReducerLogger


class _ChatActivityMixin:
    """Трекинг шагов, карточек субагентов и сводки блока действий."""

    if TYPE_CHECKING:
        activity: list[dict[str, Any]]
        activity_summary: str
        activity_summary_short: str
        activity_severity: str
        activity_announce: str
        activity_hidden_count: int
        answer_caveat: str
        approvals: list[dict[str, str]]
        locale: str
        logger: ReducerLogger
        run_id: str
        status: str
        _activity_rows: list[dict[str, Any]]
        _activity_calls: dict[str, dict[str, Any]]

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

    def _row_template(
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
    ) -> dict[str, Any]:
        """Новая строка действия с полным набором полей превью и раскрытия."""
        row: dict[str, Any] = {
            'row_id': call_id,
            'run_id': self.run_id,
            **_card_fields(is_subagent=delegation, subagent=subagent, locale=self.locale),
            'tool': tool,
            'kind': _action_kind(tool),
            'label': '',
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
            'server_label': server_label,
            'args_preview': '',
            'result_preview': '',
            'args_truncated': '0',
            'result_truncated': '0',
            'preview_format': 'text',
            **empty_preview(),
            'has_details': '0',
            'show_affects': '0',
            'subagent_kind': '',
        }
        self._apply_derived(row)
        return row

    def _apply_derived(self, row: dict[str, Any], *, outcome: str = '') -> None:
        """Пересчитать подпись, превью и признаки раскрытия по текущей строке."""
        tool = str(row.get('tool') or '')
        status = str(row.get('status') or _ROW_RUNNING)
        server_label = str(row.get('server_label') or '')
        if row.get('is_subagent') == '1' or tool == _DELEGATION_TOOL:
            subagent = str(row.get('subagent') or '')
            row['subagent_kind'] = subagent_kind(subagent)
            row['show_affects'] = '0'
            row['label'] = _action_label(
                _DELEGATION_TOOL,
                _status_stage(status),
                self.locale,
                server_label,
                subagent=subagent,
            )
            content = str(row.get('content') or '')
            reasoning = str(row.get('reasoning') or '')
            row['preview_line'] = first_line(content)
            row['has_details'] = '1' if (content.strip() or reasoning.strip()) else '0'
            return
        effective_outcome = outcome or _outcome_from_status(status)
        row['subagent_kind'] = ''
        row['label'] = _action_label(
            tool,
            _status_stage(status),
            self.locale,
            server_label,
            outcome=effective_outcome,
        )
        preview = build_activity_preview(
            tool=tool,
            outcome=effective_outcome,
            args_preview=str(row.get('args_preview') or ''),
            result_preview=str(row.get('result_preview') or ''),
            result_truncated=row.get('result_truncated') == '1',
            locale=self.locale,
        )
        row.update(preview)
        affects = str(row.get('affects') or '')
        source_named = preview.get('preview_kind') in _SOURCE_PREVIEW_KINDS or tool in _SOURCE_NAMED_TOOLS
        show_affects = '1' if affects in _KNOWN_AFFECTS and not source_named else '0'
        row['show_affects'] = show_affects
        has_preview = preview.get('preview_kind') != 'none' or bool(
            preview.get('preview_title') or preview.get('preview_quote') or preview.get('preview_items')
        )
        row['has_details'] = '1' if has_preview or show_affects == '1' else '0'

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
        row: dict[str, Any] | None
        if changes is None:
            changes = {
                'tool': tool,
                'attempt': attempt,
                'affects': affects,
                'server_label': server_label,
                'started': monotonic(),
            }
            self._activity_calls[call_id] = changes
            row = self._row_template(
                call_id=call_id,
                tool=tool,
                subagent=subagent,
                attempt=attempt,
                affects=affects,
                server_label=server_label,
                scope=scope,
                delegation=delegation,
            )
            self._activity_rows.append(row)
        else:
            changes['attempt'] = attempt
            row = self._row(call_id)
            if row is not None:
                row['attempts'] = str(attempt)
                row['attempts_label'] = _attempts_label(attempt, self.locale)
                if delegation and subagent and not row.get('subagent'):
                    row['subagent'] = subagent[:64]
                self._apply_derived(row)
        self.activity_announce = (
            _t('chat.activity.announce.started', self.locale, label=_announce_text(str(row['label'])))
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
            row = self._row_template(
                call_id=call_id,
                tool=tool,
                subagent=subagent,
                attempt=attempt,
                affects=affects,
                server_label=server_label,
                scope=scope,
                delegation=delegation,
            )
            self._activity_rows.append(row)

        status = _outcome_row_status(outcome)
        attempt = attempt or int(str(row.get('attempts') or 1))
        detail = _outcome_detail(outcome, error_code, self.locale)
        if outcome == 'unknown' and tool in _SIDE_EFFECT_WRITE_TOOLS:
            detail = _t('chat.activity.preview.unknown_change', self.locale)
        row.update(
            {
                'status': status,
                'status_label': _t(_ROW_STATUS_KEYS[status], self.locale),
                'detail': detail,
                'duration': format_duration(duration_ms, self.locale),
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
        self._apply_derived(row, outcome=outcome)
        if status == _ROW_ERROR:
            self.activity_announce = _t(
                'chat.activity.announce.failed',
                self.locale,
                detail=str(row.get('detail') or '') or _t('chat.activity.detail.failed', self.locale),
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
                'preview_format': str(payload.get('preview_format') or 'text'),
            }
        )
        self._apply_derived(row)
        self._refresh_activity()

    def _delegation_row(
        self,
        payload: DelegationDeltaPayload | DelegationReasoningPayload | DelegationStatusPayload,
    ) -> dict[str, Any] | None:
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
                self.logger.warning(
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
        row = self._row_template(
            call_id=call_id,
            tool=_DELEGATION_TOOL,
            subagent=str(payload.get('subagent') or ''),
            attempt=1,
            affects='',
            server_label='',
            scope='delegation',
            delegation=True,
        )
        self._activity_rows.append(row)
        return row

    def _delegation_append(
        self,
        payload: DelegationDeltaPayload | DelegationReasoningPayload,
        *,
        field: str,
    ) -> None:
        """Дописать фрагмент потока субагента в свою секцию карточки.

        Голова сохраняется: заголовок и главный вердикт идут первыми, а
        продолжение сверх `MAX_CARD_TEXT` заменяется маркером усечения.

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
        existing = row.get(field, '')
        if len(existing) > MAX_CARD_TEXT:
            # Голова уже заполнена: дальнейшие дельты её не меняют.
            return
        combined = existing + text
        if len(combined) <= MAX_CARD_TEXT:
            row[field] = combined
        else:
            marker = _t('chat.tool.delegation.truncated', self.locale, limit=MAX_CARD_TEXT)
            row[field] = combined[:MAX_CARD_TEXT] + marker
        self._apply_derived(row)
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
        if not row.get('subagent'):
            row['subagent'] = str(payload.get('subagent') or '')[:64]
        self._apply_derived(row)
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
                self._apply_derived(row)
        self._refresh_activity()

    def _row(self, call_id: str) -> dict[str, Any] | None:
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
            scope=_approval_scope(self.approvals),
            locale=self.locale,
        )
        self.activity_summary = summary
        self.activity_summary_short = short
        self.activity_severity = severity
        self.answer_caveat = _answer_caveat(self._activity_rows, self.locale)
