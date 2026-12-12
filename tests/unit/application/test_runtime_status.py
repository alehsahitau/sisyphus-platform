"""Снимок рантайма для UI: значения читаются на каждый вызов."""

from __future__ import annotations

from src.application.shared.runtime_status import GetRuntimeStatusQuery
from src.infrastructure.agent_runtime import RuntimeStatusAdapter


def _adapter(
    persistence: list[str],
    flags: tuple[bool, bool, bool],
    reason: str | None = None,
) -> RuntimeStatusAdapter:
    """Собрать адаптер с изменяемым источником бэкенда."""
    return RuntimeStatusAdapter(
        execution_mode=lambda: 'worker',
        persistence_backend=lambda: persistence[0],
        storage_backend=lambda: 'postgres',
        proposals_backend=lambda: 'postgres',
        memory_flags=lambda: flags,
        mcp_enabled=lambda: True,
        fallback_reason=lambda: reason,
    )


async def test_runtime_status_reads_backend_on_each_call() -> None:
    """После позднего связывания UI видит новый бэкенд, а не снимок сборки."""
    persistence = ['in_memory']
    query = GetRuntimeStatusQuery(status=_adapter(persistence, (True, False, True)))

    first = await query.execute()
    persistence[0] = 'postgres'
    second = await query.execute()

    assert first.persistence_backend == 'in_memory'
    assert second.persistence_backend == 'postgres'


async def test_runtime_status_exposes_memory_and_mcp_flags() -> None:
    """Флаги памяти и MCP приходят снимком, без чтения политик из UI."""
    query = GetRuntimeStatusQuery(status=_adapter(['postgres'], (True, False, True)))

    status = await query.execute()

    assert status.execution_mode == 'worker'
    assert status.storage_backend == 'postgres'
    assert status.proposals_backend == 'postgres'
    assert status.memory_read_enabled is True
    assert status.memory_write_enabled is False
    assert status.memory_procedural_enabled is True
    assert status.mcp_enabled is True


def test_runtime_status_fallback_reason_defaults_to_none() -> None:
    """Без источника деградации снимок не выдумывает причину."""
    status = RuntimeStatusAdapter(
        execution_mode=lambda: 'worker',
        persistence_backend=lambda: 'postgres',
        storage_backend=lambda: 'postgres',
        proposals_backend=lambda: 'postgres',
        memory_flags=lambda: (True, True, True),
        mcp_enabled=lambda: True,
    ).status()

    assert status.fallback_reason is None


def test_runtime_status_exposes_fallback_reason() -> None:
    """Причина деградации доходит до UI отдельным полем снимка."""
    status = _adapter(['in_memory'], (True, True, True), reason='mode_inprocess').status()

    assert status.fallback_reason == 'mode_inprocess'
