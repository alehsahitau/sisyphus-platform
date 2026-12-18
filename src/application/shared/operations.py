"""Идемпотентное выполнение write-операций через журнал.

Протокол:
    1. вычислить стабильный `operation_id` и хэш канонического payload;
    2. `begin` в журнале: если операция уже `committed` — вернуть сохранённый результат,
       **не выполняя** side effect повторно;
    3. `pending`/`unknown` → не повторять слепо (`operation_in_progress` / `unknown_outcome`);
    4. выполнить действие; успех → `commit`, ошибка → `fail` (исключение пробрасывается).

Повторный вызов с тем же operation_id не выполняет side effect дважды;
исход unknown_outcome не повторяется вслепую.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final
from uuid import uuid4

from src.application.errors import ApplicationError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from contextlib import AbstractAsyncContextManager

    from src.application.approvals.ports import WriteOperationJournalPort

_log = logging.getLogger(__name__)

#: Код ошибки, когда операция уже выполняется (конкурентный вызов).
BUSY_CODE: Final[str] = 'operation_in_progress'
#: Код ошибки, когда исход операции неизвестен (side effect мог произойти).
UNKNOWN_CODE: Final[str] = 'unknown_outcome'


def canonical_payload(payload: Mapping[str, Any]) -> str:
    """Сериализовать payload детерминированно (порядок ключей не влияет на хэш)."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def payload_hash(payload: Mapping[str, Any]) -> str:
    """SHA-256 канонического payload."""
    return hashlib.sha256(canonical_payload(payload).encode('utf-8')).hexdigest()


def operation_error(code: str, message: str, *, retryable: bool) -> dict[str, Any]:
    """Собрать envelope ошибки операции (совместим с ACI-контрактом инструментов)."""
    return {
        'status': 'error',
        'data': None,
        'error_code': code,
        'retryable': retryable,
        'message': message,
        'provenance': {},
        'artifact_ref': None,
    }


class WriteOperationRunner:
    """Идемпотентный исполнитель write-операций поверх журнала."""

    def __init__(
        self,
        *,
        journal: WriteOperationJournalPort,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать runner.

        Args:
            journal: Порт журнала операций.
            clock: Источник времени (тесты подменяют).
            id_factory: Генератор `operation_id` по умолчанию.
        """
        self._journal = journal
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)

    async def run(  # noqa: PLR0911, PLR0913 - линейный протокол с двумя режимами фиксации
        self,
        *,
        run_id: str,
        tool_name: str,
        payload: Mapping[str, Any],
        action: Callable[[], Awaitable[dict[str, Any]]],
        operation_id: str | None = None,
        allow_retry_pending: bool = False,
        allow_retry_failed: bool = True,
        action_transaction: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        capture_action_error: bool = False,
    ) -> dict[str, Any]:
        """Выполнить действие ровно один раз (по committed-записи журнала).

        Args:
            run_id: Запуск, в рамках которого выполняется операция.
            tool_name: Имя write-инструмента.
            payload: Канонический payload (без PII, только параметры операции).
            action: Корутина, выполняющая side effect и возвращающая envelope.
            operation_id: Явный ключ (например, `proposal:<id>`); иначе вычисляется.
            allow_retry_pending: Разрешать повтор, если операция осталась `pending`
                (процесс упал между началом и фиксацией). По умолчанию — нет: исход неизвестен.
            allow_retry_failed: Разрешать повтор после явно зафиксированного `failed`.
            action_transaction: Вложенная транзакция/сейвпоинт вокруг `action`.
                Нужна, когда журнал и `action` делят внешнюю транзакцию: откат
                сейвпоинта убирает мутацию, а `fail` остаётся в журнале.
            capture_action_error: Вернуть envelope ошибки вместо проброса исключения
                действия. Тогда вызывающий сам решает, коммитить ли `failed`
                в общей транзакции; ошибки `begin`/`commit` по-прежнему пробрасываются.

        Returns:
            Envelope результата (сохранённый либо свежий).

        Побочные эффекты: пишет журнал (`begin`/`commit`/`fail`) и вызывает
        `action` только при отсутствии committed-результата или разрешённом
        повторе.

        Raises:
            ApplicationError: Ошибка `action` при `capture_action_error=False`
                либо ошибка порта журнала.
            Exception: Любая ошибка `action` при `capture_action_error=False`
                после фиксации `failed` в журнале.
        """
        now = self._clock()
        digest = payload_hash(payload)
        key = operation_id or f'{run_id}:{tool_name}:{digest[:32]}'
        record, created = await self._journal.begin(
            operation_id=key,
            run_id=run_id,
            tool_name=tool_name,
            payload_hash=digest,
            request=dict(payload),
            now=now,
        )

        if not created and record.status.value == 'committed':
            _log.info('write-операция уже выполнена, возвращён сохранённый результат', extra={'operation_id': key})
            return dict(
                record.result or operation_error('no_result', 'Результат операции недоступен.', retryable=False)
            )
        if not created and record.status.value == 'unknown':
            # Исход неизвестен: side effect мог выполниться. Молча вернуть
            # клиентскую ошибку нельзя — нужен след для сверки.
            _log.error(
                'write-операция не применена: исход неизвестен',
                extra={
                    'run_id': run_id,
                    'operation_id': key,
                    'tool_name': tool_name,
                    'error_type': UNKNOWN_CODE,
                },
            )
            return operation_error(
                UNKNOWN_CODE, 'Исход операции неизвестен: требуется reconciliation.', retryable=False
            )
        if not created and record.status.value == 'pending' and not allow_retry_pending:
            # Либо конкурентный вызов, либо падение после начала: слепо не повторяем.
            _log.warning(
                'write-операция не запущена повторно: операция в процессе',
                extra={
                    'run_id': run_id,
                    'operation_id': key,
                    'tool_name': tool_name,
                    'error_type': BUSY_CODE,
                },
            )
            return operation_error(BUSY_CODE, 'Операция уже выполняется или её исход неизвестен.', retryable=True)
        if not created and record.status.value == 'failed' and not allow_retry_failed:
            return operation_error(record.error_code or 'failed', 'Операция завершилась ошибкой.', retryable=False)

        try:
            if action_transaction is None:
                result = await action()
            else:
                async with action_transaction():
                    result = await action()
        except ApplicationError as exc:
            await self._journal.fail(
                operation_id=key,
                error_code=exc.code,
                error_message=exc.message,
                now=self._clock(),
            )
            if capture_action_error:
                return operation_error(exc.code, exc.message, retryable=False)
            raise
        except Exception as exc:
            await self._journal.fail(
                operation_id=key,
                error_code='internal',
                error_message=type(exc).__name__,
                now=self._clock(),
            )
            if capture_action_error:
                return operation_error('internal', 'Операция не выполнена.', retryable=False)
            raise

        await self._journal.commit(operation_id=key, result=result, now=self._clock())
        return result


__all__ = [
    'BUSY_CODE',
    'UNKNOWN_CODE',
    'WriteOperationRunner',
    'canonical_payload',
    'operation_error',
    'payload_hash',
]
