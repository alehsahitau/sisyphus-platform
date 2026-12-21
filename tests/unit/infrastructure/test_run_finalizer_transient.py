"""Транзиентная недоступность БД в финализаторе становится типизированной ошибкой."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg import OperationalError

from src.application.errors import RunFinalizeUnavailableError
from src.application.events import EventFactory, EventKind, RunStatus
from src.application.runs.dto import RunEventRecord
from src.infrastructure.persistence.runs.run_store_postgres import PostgresRunFinalizer


class _UnavailablePool:
    """Пул, который не может выдать соединение."""

    def connection(self) -> Any:
        """Имитировать недоступный PostgreSQL."""
        raise OperationalError('database unavailable')


async def test_finalize_translates_operational_error_to_typed_unavailable() -> None:
    """Worker может отличить сбой БД от дефекта финала и повторить попытку."""
    factory = EventFactory(run_id='run-1', conversation_id='conv-1')
    event = RunEventRecord.from_envelope(factory.emit(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}))
    finalizer = PostgresRunFinalizer(pool=_UnavailablePool())  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    with pytest.raises(RunFinalizeUnavailableError) as exc_info:
        await finalizer.finalize(
            run_id='run-1',
            worker_id='worker-1',
            status=RunStatus.COMPLETED,
            event=event,
            now=datetime.now(tz=UTC),
            attempt=1,
        )

    assert exc_info.value.code == 'run_finalize_unavailable'
