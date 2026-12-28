"""Чтение снимков входа запуска worker'ом: непрозрачные ссылки секретов."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.runs.coordinator import RunCoordinator
    from src.application.runs.dto import RunRecord
    from src.application.secrets.dto import RunSecretRef

__all__ = ['load_run_secret_refs']

_log = logging.getLogger(__name__)


async def load_run_secret_refs(runs: RunCoordinator, record: RunRecord) -> tuple[RunSecretRef, ...]:
    """Прочитать непрозрачные ссылки Secret Vault запуска без значений.

    Сбой чтения не блокирует запуск: worker продолжит без ссылок и зафиксирует
    причину предупреждением без значений и владельца.
    """
    try:
        return await runs.secret_refs_for(record.run_id)
    except Exception as exc:  # noqa: BLE001 - сбой чтения ссылок не должен блокировать запуск
        _log.warning(
            'не удалось прочитать ссылки секретов запуска',
            extra={'run_id': record.run_id, 'error_type': type(exc).__name__},
        )
        return ()
