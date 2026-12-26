"""PostgreSQL-хранилище запусков (`app.runs`): фасад над разрезами репозитория.

Создание и приём (`run_repository_accept`), чтение (`run_repository_read`),
очередь/lease (`run_repository_queue`) и reconcile (`run_repository_reconcile`)
живут отдельными mixin-модулями; класс и публичный импорт через
`run_store_postgres` сохранены.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.infrastructure.persistence.runs.run_repository_accept import _RunAcceptMixin
from src.infrastructure.persistence.runs.run_repository_queue import _LIST_CLAIMABLE_SQL, _RunQueueMixin
from src.infrastructure.persistence.runs.run_repository_read import _RunReadMixin
from src.infrastructure.persistence.runs.run_repository_reconcile import _RunReconcileMixin

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

    from src.infrastructure.persistence.pg_notify import PgNotifyPublisher

__all__ = ['_LIST_CLAIMABLE_SQL', 'PostgresRunRepository']


class PostgresRunRepository(
    _RunAcceptMixin,
    _RunReadMixin,
    _RunQueueMixin,
    _RunReconcileMixin,
):
    """Хранилище запусков в `app.runs`."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[Any],
        notify: PgNotifyPublisher | None = None,
    ) -> None:
        """Собрать репозиторий поверх готового пула."""
        self._pool = pool
        self._notify = notify
