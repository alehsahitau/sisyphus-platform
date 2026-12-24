"""Форматирование строк ленты, сводок и терминальных сообщений проекции чата.

Чистые функции без состояния и Reflex: `chat` применяет события, а этот модуль
превращает строки действий, сводки и payload в подписи и тональности.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from src.application.events import RunStatus, RunTerminalPayload
from src.application.i18n import DEFAULT_LOCALE, LOCALES
from src.application.tool_events import (
    answer_caveat as _caveat_text,
    normalize_error_code as _normalize_error_code,
)
from src.ui_reflex.i18n.errors import error_hint, translate_error
from src.ui_reflex.i18n.plural import plural
from src.ui_reflex.projection.chat_common import (
    _DEGRADED_DEFAULT_KEY,
    _DEGRADED_REASON_KEYS,
    _DELEGATION_KEY_PREFIX,
    _DELEGATION_TOOL,
    _ERROR_DEFAULT_KEY,
    _ERROR_KEYS,
    _FAST_MS,
    _GENERIC_KEY_PREFIX,
    _MCP_KEY_PREFIX,
    _OUTCOME_LABEL_KEYS,
    _OUTCOME_STATUSES,
    _ROW_CANCELLED,
    _ROW_EMPTY,
    _ROW_ERROR,
    _ROW_OK,
    _ROW_RUNNING,
    _ROW_UNKNOWN,
    _ROW_WAIT,
    _TEN_SECONDS_MS,
    _TIMELINE_MESSAGE,
    _TIMELINE_RECEIPT,
    _TIMELINE_STATUS,
    _TOOL_KEY_PREFIX,
    ACTIVITY_LIMIT,
    _t,
)

#: Английская локаль — вторая в реестре; только она пишет дробь точкой.
_EN_LOCALE = LOCALES[1]


def _receipt_tone(approved: int, rejected: int) -> str:
    """Тон строки-квитанции: подтверждение, отказ или смешанный batch."""
    if rejected and not approved:
        return 'rejected'
    if approved and not rejected:
        return 'approved'
    return 'mixed'


def _receipt_item(receipt: Mapping[str, str], locale: str) -> dict[str, str]:
    """Реактивный элемент ленты для журнальной квитанции решения HITL."""
    approved = _safe_int(receipt.get('approved'))
    rejected = _safe_int(receipt.get('rejected'))
    if approved and rejected:
        label = _t('chat.approval.journal_receipt_mixed', locale, approved=approved, rejected=rejected)
    elif approved == 1:
        label = _t('chat.approval.journal_receipt_approved_one', locale)
    elif rejected == 1:
        label = _t('chat.approval.journal_receipt_rejected_one', locale)
    elif approved:
        label = _t('chat.approval.journal_receipt_approved', locale, count=approved)
    else:
        label = _t('chat.approval.journal_receipt_rejected', locale, count=rejected)
    return {
        'kind': _TIMELINE_RECEIPT,
        'receipt_id': str(receipt.get('receipt_id') or ''),
        'run_id': str(receipt.get('run_id') or ''),
        'index': '',
        'label': label,
        'tone': _receipt_tone(approved, rejected),
    }


def _safe_int(raw: object) -> int:
    """Неотрицательное целое из строки счётчика (битое значение — ноль)."""
    try:
        return max(0, int(str(raw)))
    except TypeError, ValueError:
        return 0


def _terminal_status_item(
    index: int,
    message: Mapping[str, str],
    locale: str,
    *,
    has_answer: bool = False,
) -> dict[str, str] | None:
    """Компактная строка исхода: после реплики пользователя или после ответа."""
    status = str(message.get('terminal_status') or '')
    if message.get('role') != 'user' or status not in _OUTCOME_STATUSES or has_answer:
        return None
    label_key = _OUTCOME_LABEL_KEYS[status]
    return {
        'kind': _TIMELINE_STATUS,
        'status': status,
        'label': _t(label_key, locale),
        'detail': str(message.get('terminal_detail') or ''),
        'run_id': str(message.get('run_id') or ''),
        'index': str(index),
        'receipt_id': '',
    }


def _assistant_anchors(messages: Iterable[Mapping[str, str]]) -> dict[str, int]:
    """Индекс первого сообщения ассистента по `run_id` для якорей групп шагов."""
    anchors: dict[str, int] = {}
    for index, message in enumerate(messages):
        if message.get('role') != 'assistant':
            continue
        anchors.setdefault(str(message.get('run_id') or ''), index)
    return anchors


def _last_answer_indexes(messages: Iterable[Mapping[str, str]]) -> dict[str, int]:
    """Индекс последнего непустого ответа ассистента по `run_id`."""
    indexes: dict[str, int] = {}
    for index, message in enumerate(messages):
        if message.get('role') != 'assistant':
            continue
        run_id = str(message.get('run_id') or '')
        if run_id and str(message.get('text') or '').strip():
            indexes[run_id] = index
    return indexes


def _outcome_layout(
    messages: Iterable[Mapping[str, str]],
    answer_indexes: Mapping[str, int],
    locale: str,
) -> tuple[dict[str, str], dict[int, dict[str, str]]]:
    """Исходы по `run_id` и единственная строка статуса на нужной позиции ленты.

    Статус без ответа стоит после реплики пользователя; если ответ ассистента
    уже есть — после последнего непустого ответа этого запуска.
    """
    outcomes: dict[str, str] = {}
    statuses: dict[int, dict[str, str]] = {}
    for index, message in enumerate(messages):
        if message.get('role') != 'user':
            continue
        run_id = str(message.get('run_id') or '')
        status = str(message.get('terminal_status') or '')
        if not run_id or status not in _OUTCOME_STATUSES:
            continue
        outcomes[run_id] = status
        answer_index = answer_indexes.get(run_id)
        status_index = index if answer_index is None else answer_index
        item = _terminal_status_item(status_index, message, locale)
        if item is not None:
            statuses[status_index] = item
    return outcomes, statuses


def _message_item(
    index: int,
    message: Mapping[str, str],
    *,
    streaming: bool = False,
    reasoning: str = '',
    reasoning_collapsed: bool = True,
    outcome: str = '',
) -> dict[str, str]:
    """Элемент ленты для сообщения: поля пузыря переносятся без потерь.

    `streaming` — признак текущего потока: `'1'` только у ответа, который ещё
    дописывается. Компонент переводит его в `data-streaming` пузыря.
    `reasoning` — рассуждения хода, `reasoning_collapsed` — раскрыт ли блок.
    `outcome` — терминальный исход запуска из реплики пользователя того же
    `run_id`: несостоявшийся ответ не показывает оценки и повтор.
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
        'reasoning': reasoning,
        'reasoning_collapsed': '1' if reasoning_collapsed else '0',
        'outcome': outcome,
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
    except TypeError, ValueError:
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
    return _t(_ERROR_KEYS.get(_normalize_error_code(error_code), _ERROR_DEFAULT_KEY), locale)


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
        value = f'{ms / 1000:.1f}'.replace('.', ',') if locale != _EN_LOCALE else f'{ms / 1000:.1f}'
        return _t('chat.activity.duration', locale, value=value)
    return _t('chat.activity.duration', locale, value=str(round(ms / 1000)))


def _announce_text(label: str) -> str:
    """Убрать многоточие из подписи для скринридера."""
    return label.rstrip('…').strip()


def _visible_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    """Выбрать до лимита строк: сначала проблемы и ожидание, затем последние."""
    if len(rows) <= ACTIVITY_LIMIT:
        return [dict(row) for row in rows]
    indexed = list(enumerate(rows))
    priority = [item for item in indexed if item[1]['is_problem'] == '1' or item[1]['status'] == _ROW_WAIT]
    # Свежие проблемы важнее старых: при потоке сбоев нужен последний.
    chosen = {index for index, _ in priority[-ACTIVITY_LIMIT:]}
    for index, _ in reversed(indexed):
        if len(chosen) >= ACTIVITY_LIMIT:
            break
        chosen.add(index)
    return [dict(rows[index]) for index in sorted(chosen)]


#: Категории ожидания: вид карточки не смешивается с другим видом решения.
_APPROVAL_TOOL = 'tool'
_APPROVAL_SUPPORT = 'support'


def _approval_category(kind: str) -> str:
    """Категория вида proposal по подтверждаемому действию."""
    if kind == 'support_issue':
        return _APPROVAL_SUPPORT
    if kind == 'mcp_tool':
        return _APPROVAL_TOOL
    return ''


def _approval_scope(approvals: list[dict[str, str]]) -> frozenset[str]:
    """Разделить ожидающие карточки по категориям подтверждения."""
    return frozenset(category for item in approvals if (category := _approval_category(str(item.get('kind') or ''))))


_WAITING_SCOPE_KEYS: dict[frozenset[str], str] = {
    frozenset({_APPROVAL_TOOL}): 'tool',
    frozenset({_APPROVAL_SUPPORT}): 'support',
}


def _waiting_scope_key(scope: frozenset[str]) -> str:
    """Ключ паузы: одиночные виды названы явно, смешанный набор — обобщённо."""
    if not scope:
        return ''
    return _WAITING_SCOPE_KEYS.get(scope, 'multiple')


def _waiting_notice(scope: frozenset[str], locale: str = DEFAULT_LOCALE) -> str:
    """Текст паузы: пользователь должен понимать, что именно подтверждает."""
    key = _waiting_scope_key(scope)
    if not key:
        return _t('chat.status_awaiting_decision', locale)
    return _t(f'chat.waiting.notice.{key}', locale)


def _terminal_notice(
    status: str,
    payload: RunTerminalPayload,
    locale: str = DEFAULT_LOCALE,
) -> tuple[str, str]:
    """Собрать сообщение терминального исхода из объявленных полей payload."""
    error = payload.get('error')
    if error:
        if not isinstance(error, Mapping):
            return translate_error('', locale), 'error'
        code = str(error.get('code') or '')
        details = error.get('details')
        reason = str(details.get('reason') or '') if isinstance(details, Mapping) else ''
        text = translate_error(code, locale)
        hint = error_hint(code, locale, reason=reason) if code else ''
        return f'{text} {hint}'.strip(), 'error'
    if status == RunStatus.DEGRADED.value:
        reason = str(payload.get('degraded_reason') or '')
        text = _t(_DEGRADED_REASON_KEYS.get(reason, _DEGRADED_DEFAULT_KEY), locale)
        return _t('chat.notice.degraded', locale, reason=text), 'info'
    if status == RunStatus.CANCELLED.value:
        return _t('chat.notice.cancelled', locale), 'info'
    return '', 'info'


def _waiting_summary(scope: frozenset[str], locale: str = DEFAULT_LOCALE) -> tuple[str, str]:
    """Короткая и полная сводка блока действий на паузе."""
    key = _waiting_scope_key(scope)
    if not key:
        return _t('chat.activity.row_status.wait', locale), _t('chat.status_awaiting_decision', locale)
    return _t(f'chat.waiting.summary.{key}', locale), _t(f'chat.waiting.summary.{key}_short', locale)


def _activity_summary(  # noqa: C901, PLR0911, PLR0912 - линейный разбор статусов запуска
    rows: list[dict[str, str]],
    *,
    status: str,
    waiting: bool,
    scope: frozenset[str] = frozenset(),
    locale: str = DEFAULT_LOCALE,
) -> tuple[str, str, str]:
    """Собрать сводку, короткую сводку и тональность блока действий."""
    if waiting:
        summary, short = _waiting_summary(scope, locale)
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
        if status == RunStatus.RUNNING.value:
            return (
                _t('chat.activity.processing', locale),
                _t('chat.activity.processing_short', locale),
                'running',
            )
        if status == RunStatus.ACCEPTED.value:
            return (
                _t('chat.activity.accepted', locale),
                _t('chat.activity.accepted_short', locale),
                'running',
            )
        return '', '', 'idle'

    active_indices = [index for index, row in enumerate(rows) if row['status'] == _ROW_RUNNING]
    if active_indices:
        step_label = _t('chat.activity.step', locale, number=active_indices[-1] + 1)
        if len(active_indices) > 1:
            summary = plural(len(active_indices), 'chat.activity.active_many', locale)
            short = plural(len(active_indices), 'chat.activity.active_many_short', locale)
            return f'{summary} · {step_label}', f'{short} · {step_label}', 'running'
        last = rows[active_indices[-1]]['label']
        total = _total_duration(rows, locale)
        suffix = f' · {total}' if total else ''
        return f'{last}{suffix} · {step_label}', f'{_announce_text(last)} · {step_label}', 'running'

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
        except TypeError, ValueError:
            continue
    return _format_duration(total, locale) if total else ''


def _answer_caveat(rows: list[dict[str, str]], locale: str = DEFAULT_LOCALE) -> str:
    """Сформулировать оговорку к ответу по незавершённым проверкам."""
    return _caveat_text(
        [
            (row['status'] if row['status'] in {_ROW_ERROR, _ROW_UNKNOWN} else '', row.get('affects', ''))
            for row in rows
        ],
        locale=locale,
    )
