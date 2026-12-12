"""Integration: guard checkpoint срабатывает на реальном PostgreSQL saver.

Проверяет wiring `_GuardedAsyncPostgresSaver`, а не только чистую функцию:
NUL в primitive string channel должен дать `CheckpointStateError` до записи
в JSONB `langgraph.checkpoints`.
"""

from __future__ import annotations

from typing import Any

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from src.agent_core.persistence import (
    CheckpointStateError,
    PersistenceBackend,
    PersistenceConfig,
    init_persistence_with_fallback,
)


def test_guarded_saver_rejects_nul_on_real_postgres(test_dsn: str, selector_run: Any) -> None:
    """Реальный saver обёрнут guard и не пропускает NUL в JSONB."""

    async def _scenario() -> str:
        handle = await init_persistence_with_fallback(config=PersistenceConfig.load(dsn=test_dsn))
        try:
            assert handle.backend is PersistenceBackend.POSTGRES
            assert type(handle.checkpointer).__name__ == '_GuardedAsyncPostgresSaver'
            checkpoint = empty_checkpoint()
            checkpoint['channel_values'] = {'jump_to': 'a\x00b'}
            checkpoint['channel_versions'] = {'jump_to': '1'}
            config = {'configurable': {'thread_id': 'it-checkpoint-guard-nul', 'checkpoint_ns': ''}}
            await handle.checkpointer.aput(
                config,
                checkpoint,
                {'source': 'input', 'step': 0},
                {'jump_to': '1'},
            )
            return 'no-error'
        finally:
            await handle.aclose()

    with pytest.raises(CheckpointStateError, match='jump_to'):
        selector_run(_scenario())
