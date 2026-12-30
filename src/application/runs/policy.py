"""Политика run-core: статусы, сообщения и форма терминального payload."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from src.application.events import RunStatus

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = [
    'ACCOUNT_DELETED_MESSAGE',
    'ACTIVE_RUN_STATUSES',
    'BUSY_CONVERSATION_MESSAGE',
    'CANCELLED_MESSAGE',
    'CHECKPOINT_RESUME_LIMIT',
    'CHECKPOINT_RESUME_MARKER',
    'CLAIM_INTERACTIVE_CLASSES',
    'DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC',
    'FINALIZE_RETRY_INITIAL_SEC',
    'FINALIZE_RETRY_MAX_SEC',
    'FINALIZE_RETRY_WINDOW_SEC',
    'INTERNAL_ERROR_MESSAGE',
    'MEMORY_WORKER_LOCK_KEY',
    'REQUIRED_CREDENTIALS_LIMIT',
    'REQUIRED_CREDENTIALS_MAX_CHARS',
    'STALE_INPUT_AFTER',
    'STALE_INPUT_MINUTES',
    'WORKER_LOCK_KEY',
    'normalize_required_credentials',
    'terminal_payload',
]

#: Ключ session advisory lock run-worker'а в пространстве `maintenance`
#: (11–14 заняты retention-функциями); единственный источник для worker'а и readiness UI.
WORKER_LOCK_KEY: tuple[int, int] = (72401, 21)

#: Отдельный ключ куратора памяти: memory-worker не делит lock с run-worker.
MEMORY_WORKER_LOCK_KEY: tuple[int, int] = (72401, 22)

#: Статусы, занимающие разговор (один активный run на conversation).
ACTIVE_RUN_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.ACCEPTED, RunStatus.RUNNING, RunStatus.AWAITING_DECISION}
)

#: Текст отказа при втором активном запуске в разговоре.
BUSY_CONVERSATION_MESSAGE = 'В разговоре уже есть активный запуск. Дождитесь его завершения или отмените.'

#: Текст отмены, используемый worker'ом и lifecycle-сценарием.
CANCELLED_MESSAGE = 'Запуск отменён пользователем.'

#: Текст терминального статуса, когда аккаунт удалён в процессе исполнения.
ACCOUNT_DELETED_MESSAGE = 'Запуск остановлен: аккаунт удалён.'

#: Безопасное сообщение для непредвиденного сбоя исполнения запуска.
INTERNAL_ERROR_MESSAGE = 'Не удалось выполнить запрос. Попробуйте ещё раз.'

#: Окно, после которого `accepted` без входа считается залипшим.
STALE_INPUT_MINUTES = 5
STALE_INPUT_AFTER = timedelta(minutes=STALE_INPUT_MINUTES)

#: Сколько checkpoint-resume попыток разрешено на один сегмент: `resume_count`
#: независим от `attempt` и сбрасывается HITL-решением.
CHECKPOINT_RESUME_LIMIT = 1

#: Маркер в `resume_payload`: запуск продолжается из checkpoint, а не HITL-решением.
CHECKPOINT_RESUME_MARKER = 'checkpoint_resume'

#: Классы запусков, которые в claim-очереди идут сразу после HITL-resume.
CLAIM_INTERACTIVE_CLASSES: tuple[str, ...] = ('interactive', 'subagent_followup')

#: Порог aging фоновой задачи в claim-очереди, секунды.
DEFAULT_BACKGROUND_AGE_BOOST_AFTER_SEC = 120.0

#: Окно удержания уже полученного финала при недоступной БД.
#: Меньше стандартного lease (30 с), чтобы не финализировать чужую попытку.
FINALIZE_RETRY_WINDOW_SEC = 10.0
FINALIZE_RETRY_INITIAL_SEC = 0.2
FINALIZE_RETRY_MAX_SEC = 2.0

#: Пределы метаданных запуска: имена ключей видит клиент, поэтому список
#: ограничен и не может раздуть запись из-за повторяющихся серверов.
REQUIRED_CREDENTIALS_LIMIT = 32
REQUIRED_CREDENTIALS_MAX_CHARS = 120

#: Границы управляющих символов: всё ниже пробела или DEL непечатаемо и не
#: должно попадать в метаданные, которые клиент выводит в терминал.
_CONTROL_CHAR_LIMIT = 31
_DELETE_CHAR = 127


def normalize_required_credentials(names: Iterable[str]) -> tuple[str, ...]:
    """Привести имена требуемых ключей к устойчивому хранимому виду.

    Имена возвращаются клиенту и попадают в терминал, поэтому управляющие
    символы, пустые и слишком длинные значения отбрасываются. Дубликаты
    схлопываются с сохранением первого появления: повтор одного сервера не
    должен раздувать метаданные запуска.
    """
    result: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = str(raw).strip()
        if not name or len(name) > REQUIRED_CREDENTIALS_MAX_CHARS:
            continue
        if any(ord(char) <= _CONTROL_CHAR_LIMIT or ord(char) == _DELETE_CHAR for char in name):
            continue
        if name in seen:
            continue
        seen.add(name)
        result.append(name)
        if len(result) >= REQUIRED_CREDENTIALS_LIMIT:
            break
    return tuple(result)


def terminal_payload(
    status: RunStatus,
    code: str | None = None,
    message: str | None = None,
    *,
    details: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Собрать payload `run.terminal` с типизированной ошибкой."""
    payload: dict[str, Any] = {'status': status.value}
    if code is not None:
        error: dict[str, Any] = {'code': code, 'message': message or ''}
        if details:
            error['details'] = dict(details)
        payload['error'] = error
    if extra:
        payload.update(extra)
    return payload
