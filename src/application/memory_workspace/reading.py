"""Gated-чтение активной файловой памяти для backend, промпта и инструментов.

`MemoryWorkspaceService.get_snapshot` не проверяет мастер-флаг и паузу чтения,
поэтому доступ к содержимому идёт только через `get_active_reading` и повторную
проверку `read_paused` после чтения. Ошибки S3/PostgreSQL не выходят наружу:
вызывающий получает статус `unavailable`, логируется только тип ошибки без
текста файлов.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.memory_workspace.dto import ActiveMemoryReading, CoreMemory, CoreMemoryStatus, MemorySnapshot

if TYPE_CHECKING:
    from src.application.memory_workspace.service import MemoryWorkspaceService

__all__ = [
    'ActiveMemory',
    'MemorySearchHit',
    'load_active_memory',
    'search_snapshot',
    'snippet',
]

_log = logging.getLogger(__name__)

#: Максимум символов фрагмента в одном результате поиска/evidence.
_SNIPPET_CHARS = 500


@dataclass(frozen=True, slots=True)
class ActiveMemory:
    """Активная ревизия после проверки доступа и честный статус чтения."""

    status: CoreMemoryStatus
    snapshot: MemorySnapshot | None = None
    core: CoreMemory | None = None

    @property
    def active_revision(self) -> int | None:
        """Ревизия ядра либо прочитанного снимка."""
        if self.core is not None:
            return self.core.active_revision
        if self.snapshot is not None:
            return self.snapshot.revision
        return None


@dataclass(frozen=True, slots=True)
class MemorySearchHit:
    """Совпадение в активной ревизии файловой памяти с виртуальным путём."""

    path: str
    revision: int | None
    excerpt: str
    locator: str


def snippet(text: str, needle: str) -> str:
    """Вернуть фрагмент вокруг первого совпадения без учёта регистра."""
    folded = text.casefold()
    index = folded.find(needle.casefold()) if needle else -1
    if index < 0:
        return text[:_SNIPPET_CHARS]
    start = max(0, index - _SNIPPET_CHARS // 2)
    end = min(len(text), index + len(needle) + _SNIPPET_CHARS // 2)
    return text[start:end]


async def _safe_core(service: MemoryWorkspaceService, user_id: str) -> CoreMemory:
    """Прочитать ядро, превратив неожиданный сбой в честный `unavailable`."""
    try:
        return await service.get_core(user_id)
    except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
        _log.error(
            'ядро файловой памяти недоступно',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        return CoreMemory(
            user_id=user_id,
            active_revision=None,
            text='',
            degradation_status=CoreMemoryStatus.UNAVAILABLE,
        )


async def _load_active_memory_fallback(service: MemoryWorkspaceService, user_id: str) -> ActiveMemory:
    """Совместимый путь для минимальных реализаций без `get_active_reading`."""
    core = await _safe_core(service, user_id)
    if core.degradation_status is not CoreMemoryStatus.OK:
        return ActiveMemory(status=core.degradation_status, core=core)
    try:
        snapshot = await service.get_snapshot(user_id)
        state = await service.get_state(user_id)
    except Exception as exc:  # noqa: BLE001 - сбой БД/S3 не выходит наружу
        _log.error(
            'активная ревизия файловой памяти недоступна',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        return ActiveMemory(status=CoreMemoryStatus.UNAVAILABLE, core=core)
    if state.read_paused:
        return ActiveMemory(
            status=CoreMemoryStatus.READ_PAUSED,
            core=CoreMemory(
                user_id=user_id,
                active_revision=core.active_revision,
                text='',
                degradation_status=CoreMemoryStatus.READ_PAUSED,
            ),
        )
    return ActiveMemory(status=CoreMemoryStatus.OK, snapshot=snapshot, core=core)


async def load_active_memory(service: MemoryWorkspaceService, user_id: str) -> ActiveMemory:
    """Вернуть активный снимок только при разрешённом чтении.

    Мастер-флаг, `read_paused`, отсутствие ядра и ошибки S3/БД возвращают
    статус без содержимого. Состояние и ревизия читаются один проход;
    `read_paused` после чтения снимка перепроверяется внутри
    `get_active_reading`, чтобы не отдать содержимое, прочитанное до паузы.
    """
    reader = getattr(service, 'get_active_reading', None)
    if reader is None:
        return await _load_active_memory_fallback(service, user_id)
    try:
        reading: ActiveMemoryReading = await reader(user_id)
    except Exception as exc:  # noqa: BLE001 - runtime-чтение деградирует, а не роняет ход
        _log.error(
            'ядро файловой памяти недоступно',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        return ActiveMemory(
            status=CoreMemoryStatus.UNAVAILABLE,
            core=CoreMemory(
                user_id=user_id,
                active_revision=None,
                text='',
                degradation_status=CoreMemoryStatus.UNAVAILABLE,
            ),
        )
    return ActiveMemory(status=reading.status, snapshot=reading.snapshot, core=reading.core)


def search_snapshot(
    snapshot: MemorySnapshot,
    query: str,
    limit: int = 10,
) -> list[MemorySearchHit]:
    """Найти подстроку в активных файлах памяти; пустой запрос перечисляет файлы."""
    needle = query.strip().casefold()
    revision = snapshot.revision
    hits: list[MemorySearchHit] = []
    cap = max(1, limit)
    for path in sorted(snapshot.files):
        text = snapshot.files[path]
        found_text = needle in text.casefold()
        found_path = bool(needle) and needle in path.casefold()
        if needle and not (found_text or found_path):
            continue
        excerpt = snippet(text, needle) if found_text else text[:_SNIPPET_CHARS]
        locator = f'memory:{path}@rev{revision}' if revision is not None else f'memory:{path}'
        hits.append(MemorySearchHit(path=path, revision=revision, excerpt=excerpt, locator=locator))
        if len(hits) >= cap:
            break
    return hits
