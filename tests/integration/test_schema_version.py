"""Версия схемы на живом PostgreSQL: ledger совпадает с файлами сборки.

Contract-тест проверяет раскладку файлов, а здесь — тот же путь, которым
пользуется `/readyz`: `PersistenceHandle.schema_version_status()` читает
`app.schema_migrations`, нормализует путь и сравнивает с последним файлом
`db/migrations`. Тест требует БД, мигрированную до текущего HEAD (db-gate).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import SecretStr

from src.agent_core.persistence import (
    PersistenceBackend,
    PersistenceConfig,
    PersistenceHandle,
    create_postgres_persistence,
)
from src.infrastructure.config import Environment

if TYPE_CHECKING:
    from collections.abc import Callable


def test_applied_schema_head_matches_build(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Ledger доходит до последней миграции и не содержит префикса `db/migrations/`."""
    config = PersistenceConfig(
        dsn=SecretStr(test_dsn),
        app_env=Environment.TEST,
        auto_setup=False,
        allow_in_memory_fallback=False,
    )

    async def _check() -> Any:
        async with create_postgres_persistence(config, run_setup=False) as runtime:
            handle = PersistenceHandle(
                backend=PersistenceBackend.POSTGRES,
                checkpointer=runtime.checkpointer,
                store=runtime.store,
                postgres_runtime=runtime,
            )
            return await handle.schema_version_status()

    status = selector_run(_check())

    assert status.error is None, status.error
    assert status.applied is not None, 'ledger пуст: сначала выполните release БД'
    assert not status.applied.startswith('db/migrations/'), 'путь ledger не нормализован'
    assert status.matches, f'схема БД отстала от сборки: expected={status.expected}, applied={status.applied}'
