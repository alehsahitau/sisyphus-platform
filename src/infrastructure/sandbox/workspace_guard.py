"""Guard записи в workspace родительского разговора при эксклюзивной задаче.

Пока активная фоновая задача с `workspace_access='exclusive'` пишет в общий
workspace, файловые изменения родителя возвращают `workspace_busy`, а чтение
разрешено с пометкой о возможных изменениях. Порт синхронный: файловые
backend-операции deepagents имеют sync/async варианты, а состояние активного
писателя читается из обоих без await. Composition root передаёт общий экземпляр
или адаптер поверх хранилища задач; in-memory реализация обслуживает тесты и
один процесс worker-а.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Generator

__all__ = [
    'READ_CHANGING_CAVEAT',
    'WORKSPACE_BUSY_CODE',
    'WORKSPACE_BUSY_ERROR',
    'WORKSPACE_BUSY_USER_MESSAGE',
    'InMemoryWorkspaceWriteGuard',
    'PinnedWorkspaceWriteGuard',
    'WorkspaceWriteGuardPort',
    'bind_workspace_write_guard',
    'current_workspace_write_guard',
]

WORKSPACE_BUSY_CODE = 'workspace_busy'
WORKSPACE_BUSY_USER_MESSAGE = 'В разговоре уже работает эксклюзивный воркер. Дождитесь его завершения.'
WORKSPACE_BUSY_ERROR = 'Error: workspace_busy: в разговоре работает эксклюзивный воркер; запись временно недоступна.'
READ_CHANGING_CAVEAT = (
    '[workspace_busy: файлы могут меняться, пока эксклюзивный воркер выполняет задачу; '
    'прочитанное — снимок на момент чтения]'
)


@runtime_checkable
class WorkspaceWriteGuardPort(Protocol):
    """Узкий порт координации эксклюзивного писателя родительского разговора."""

    def active_exclusive_writer(self, parent_conversation_id: str) -> str | None:
        """Вернуть task_id активного эксклюзивного писателя либо `None`."""
        ...

    def try_acquire_exclusive(self, parent_conversation_id: str, task_id: str) -> bool:
        """Занять эксклюзивную запись; `False` — уже занята другой задачей."""
        ...

    def release_exclusive(self, parent_conversation_id: str, task_id: str) -> None:
        """Освободить запись, только если её держит эта задача."""
        ...


class InMemoryWorkspaceWriteGuard:
    """Процесс-локальный guard эксклюзивного писателя по parent_conversation_id."""

    def __init__(self) -> None:
        """Создать пустой реестр активных писателей."""
        self._lock = Lock()
        self._writers: dict[str, str] = {}

    def active_exclusive_writer(self, parent_conversation_id: str) -> str | None:
        """Вернуть task_id активного эксклюзивного писателя разговора."""
        key = str(parent_conversation_id or '').strip()
        if not key:
            return None
        with self._lock:
            return self._writers.get(key)

    def try_acquire_exclusive(self, parent_conversation_id: str, task_id: str) -> bool:
        """Захватить запись разговора; повтор того же task_id идемпотентен."""
        key = str(parent_conversation_id or '').strip()
        task = str(task_id or '').strip()
        if not key or not task:
            return False
        with self._lock:
            holder = self._writers.get(key)
            if holder is None or holder == task:
                self._writers[key] = task
                return True
            return False

    def release_exclusive(self, parent_conversation_id: str, task_id: str) -> None:
        """Снять запись только её владельцем; чужой task_id не освобождает."""
        key = str(parent_conversation_id or '').strip()
        task = str(task_id or '').strip()
        if not key or not task:
            return
        with self._lock:
            if self._writers.get(key) == task:
                del self._writers[key]


class PinnedWorkspaceWriteGuard:
    """Guard, дополняющий базовый известным писателем из хранилища задач.

    Нужен родительскому запуску, который стартовал, когда эксклюзивная задача
    уже активна в durable-хранилище: снапшот запрещает запись с первого шага,
    а базовый guard продолжает ловить изменения в пределах процесса.
    """

    def __init__(
        self,
        base: WorkspaceWriteGuardPort,
        *,
        parent_conversation_id: str,
        writer_task_id: str,
    ) -> None:
        """Закрепить известного писателя поверх базового guard-а."""
        self._base = base
        self._parent_conversation_id = parent_conversation_id.strip()
        self._writer_task_id = writer_task_id.strip()

    def active_exclusive_writer(self, parent_conversation_id: str) -> str | None:
        """Вернуть закреплённого писателя для своего разговора, иначе базового."""
        key = str(parent_conversation_id or '').strip()
        if key and key == self._parent_conversation_id and self._writer_task_id:
            return self._writer_task_id
        return self._base.active_exclusive_writer(key)

    def try_acquire_exclusive(self, parent_conversation_id: str, task_id: str) -> bool:
        """Делегировать захват базовому guard без подмены владельца."""
        return self._base.try_acquire_exclusive(parent_conversation_id, task_id)

    def release_exclusive(self, parent_conversation_id: str, task_id: str) -> None:
        """Делегировать освобождение базовому guard."""
        self._base.release_exclusive(parent_conversation_id, task_id)


_CURRENT_GUARD: ContextVar[WorkspaceWriteGuardPort | None] = ContextVar(
    'sisyphus_workspace_write_guard',
    default=None,
)


@contextmanager
def bind_workspace_write_guard(guard: WorkspaceWriteGuardPort | None) -> Generator[None]:
    """Привязать guard на время исполнения, восстанавливая previous-value."""
    previous = _CURRENT_GUARD.get()
    _CURRENT_GUARD.set(guard)
    try:
        yield
    finally:
        _CURRENT_GUARD.set(previous)


def current_workspace_write_guard() -> WorkspaceWriteGuardPort | None:
    """Вернуть guard текущего запуска либо `None` вне исполнения."""
    return _CURRENT_GUARD.get()
