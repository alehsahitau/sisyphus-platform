"""Изоляция путей sandbox для фоновых задач саб-агентов.

Аналитики (`workspace_access='artifacts'`) читают workspace родительского
разговора, но пишут только в `/workspace/tasks/{task_id}/`; `exclusive` пишет
во весь workspace, `none` только читает. Scope живёт в `ContextVar`, поэтому
один скомпилированный граф и общий набор инструментов применяют ограничение
к каждому вызову активного воркера без пересборки. Вне scope проверка путей
сохраняет прежнее поведение инструментов и backend-а.
"""

from __future__ import annotations

import posixpath
import re
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import unquote

from src.domain.subagent_task import SubagentWorkspaceAccess

if TYPE_CHECKING:
    from collections.abc import Generator

    from src.domain.subagent_task import SubagentTask

__all__ = [
    'TaskScope',
    'TaskScopeError',
    'bind_task_scope',
    'current_task_scope',
    'normalize_sandbox_root',
    'normalize_task_id',
    'task_scope',
]

_TASK_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_TASKS_DIR = 'tasks'
_CONTROL_CHAR_LIMIT = 0x20
_DELETE_CHAR = 0x7F


class TaskScopeError(ValueError):
    """Нарушение области задачи: невалидный идентификатор или путь вне корня."""


def normalize_sandbox_root(raw: str) -> str:
    """Нормализовать абсолютный корень sandbox без `..` и завершающего `/`."""
    text = str(raw or '').strip() or '/workspace'
    if _has_unsafe_path(text):
        raise TaskScopeError('некорректный корень workspace')
    normalized = posixpath.normpath(text)
    if normalized.startswith('//'):
        normalized = '/' + normalized.lstrip('/')
    if not normalized.startswith('/') or normalized == '/' or '..' in normalized.split('/'):
        raise TaskScopeError('корень workspace должен быть абсолютным путём внутри песочницы')
    return normalized


def normalize_task_id(raw: str) -> str:
    """Проверить `task_id` как один безопасный сегмент пути; пустой — ошибка."""
    text = str(raw or '').strip()
    if not text or '..' in text or not _TASK_ID_PATTERN.fullmatch(text):
        raise TaskScopeError('некорректный идентификатор фоновой задачи')
    return text


def _has_parent_reference(text: str) -> bool:
    return '..' in text.replace('\\', '/').split('/')


def _has_unsafe_path(text: str) -> bool:
    """Отклонить управляющие символы, обратный слэш, `..` и кодированные обходы.

    Sandbox-путь — сырая POSIX-строка без URL-декодирования: `%2e%2e` сам по
    себе не является сегментом `..`, но кодированные разделители и dot-сегменты
    (включая двойное кодирование) отклоняются fail-closed, чтобы ниже по контуру
    повторное декодирование не превратило имя файла в выход за корень.
    """
    if any(ord(char) < _CONTROL_CHAR_LIMIT or ord(char) == _DELETE_CHAR for char in text):
        return True
    if '\x00' in text or '\\' in text or _has_parent_reference(text):
        return True
    decoded = text
    for _ in range(4):
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
        if '\x00' in decoded or '\\' in decoded or _has_parent_reference(decoded):
            return True
        if decoded.startswith('/') and not text.startswith('/'):
            return True
        if decoded.count('/') > text.count('/'):
            return True
    return False


@dataclass(frozen=True, slots=True)
class TaskScope:
    """Правила доступа фоновой задачи к workspace родительского разговора.

    Attributes:
        task_id: Непустой идентификатор задачи, один сегмент пути.
        workspace_access: `none` — только чтение, `artifacts` — запись только
            в `tasks/{task_id}/`, `exclusive` — запись во весь workspace.
        workspace_dir: Корень workspace родительского разговора в песочнице.
        conversation_id: Родительский разговор, чей workspace используется;
            при несовпадении с активным workspace backend отказывает.
        allow_vfs_fallback: Разрешён ли откат на VFS при недоступности
            sandbox; для фоновых задач по умолчанию запрещён.
    """

    task_id: str
    workspace_access: SubagentWorkspaceAccess | str = SubagentWorkspaceAccess.NONE
    workspace_dir: str = '/workspace'
    conversation_id: str = ''
    allow_vfs_fallback: bool = False

    def __post_init__(self) -> None:
        """Проверить идентификатор, корень и правило доступа до привязки scope."""
        object.__setattr__(self, 'task_id', normalize_task_id(self.task_id))
        object.__setattr__(self, 'workspace_dir', normalize_sandbox_root(self.workspace_dir))
        object.__setattr__(self, 'conversation_id', str(self.conversation_id or '').strip())
        access = self.workspace_access
        if not isinstance(access, SubagentWorkspaceAccess):
            try:
                access = SubagentWorkspaceAccess(str(access))
            except ValueError as exc:
                raise TaskScopeError('неизвестное правило доступа к workspace') from exc
            object.__setattr__(self, 'workspace_access', access)

    @property
    def access(self) -> SubagentWorkspaceAccess:
        """Правило доступа как доменное перечисление."""
        value = self.workspace_access
        return value if isinstance(value, SubagentWorkspaceAccess) else SubagentWorkspaceAccess(str(value))

    @property
    def tasks_root(self) -> str:
        """Каталог всех фоновых задач внутри workspace."""
        return f'{self.workspace_dir}/{_TASKS_DIR}'

    @property
    def task_root(self) -> str:
        """Каталог записи конкретной фоновой задачи."""
        return f'{self.tasks_root}/{self.task_id}'

    @property
    def working_dir(self) -> str:
        """Рабочий каталог typed-инструментов и sandbox-команд задачи."""
        return self.task_root if self.access is SubagentWorkspaceAccess.ARTIFACTS else self.workspace_dir

    @property
    def read_roots(self) -> tuple[str, ...]:
        """Корни, доступные задаче на чтение."""
        return (self.workspace_dir,)

    @property
    def write_roots(self) -> tuple[str, ...]:
        """Корни, доступные задаче на запись; пустой кортеж — только чтение."""
        if self.access is SubagentWorkspaceAccess.NONE:
            return ()
        if self.access is SubagentWorkspaceAccess.ARTIFACTS:
            return (self.task_root,)
        return (self.workspace_dir,)

    @classmethod
    def from_task(
        cls,
        task: SubagentTask,
        *,
        workspace_dir: str = '/workspace',
        allow_vfs_fallback: bool = False,
    ) -> TaskScope:
        """Собрать scope дочернего запуска из строки задачи и workspace родителя."""
        return cls(
            task_id=task.task_id,
            workspace_access=task.workspace_access,
            workspace_dir=workspace_dir,
            conversation_id=task.parent_conversation_id,
            allow_vfs_fallback=allow_vfs_fallback,
        )

    def resolve(
        self,
        raw: str,
        *,
        for_write: bool = False,
        base_dir: str | None = None,
        allow_empty: bool = False,
    ) -> str:
        """Нормализовать путь и проверить его в разрешённом корне задачи.

        Отклоняет управляющие символы, NUL, обратный слэш, любой сегмент `..`
        и кодированные обходы (включая двойное кодирование); абсолютный путь
        сверяется с корнем, относительный — с `base_dir` или рабочим каталогом
        задачи. Проверка лексическая: симлинки раскрываются и проверяются
        раннерами/бэкендом после `Path.resolve`. Текст ошибки не содержит
        исходный путь.
        """
        text = str(raw or '').strip()
        if not text:
            if allow_empty:
                return ''
            raise TaskScopeError('путь не задан')
        if _has_unsafe_path(text) or text.startswith('//'):
            raise TaskScopeError('путь содержит недопустимый элемент')
        roots = self.write_roots if for_write else self.read_roots
        if not roots:
            raise TaskScopeError('запись в workspace запрещена')
        base = normalize_sandbox_root(base_dir) if base_dir is not None else self.working_dir
        if not self._within_any(base, self.read_roots):
            raise TaskScopeError('рабочий каталог вне области задачи')
        candidate = posixpath.normpath(text) if text.startswith('/') else posixpath.normpath(posixpath.join(base, text))
        if not candidate.startswith('/') or not self._within_any(candidate, roots):
            raise TaskScopeError('путь вне разрешённой области задачи')
        return candidate

    @staticmethod
    def _within_any(path: str, roots: tuple[str, ...]) -> bool:
        return any(path == root or path.startswith(f'{root}/') for root in roots)


_CURRENT_TASK_SCOPE: ContextVar[TaskScope | None] = ContextVar('sisyphus_sandbox_task_scope', default=None)


@contextmanager
def bind_task_scope(scope: TaskScope) -> Generator[TaskScope]:
    """Привязать готовый scope на время исполнения.

    Восстанавливается previous-value, а не `Token`: async-генератор исполнителя
    может продвигаться из разных задач, и `reset(token)` тогда падает.
    """
    previous = _CURRENT_TASK_SCOPE.get()
    _CURRENT_TASK_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _CURRENT_TASK_SCOPE.set(previous)


def task_scope(
    task_id: str | TaskScope,
    *,
    workspace_access: SubagentWorkspaceAccess | str = SubagentWorkspaceAccess.NONE,
    workspace_dir: str = '/workspace',
    conversation_id: str = '',
    allow_vfs_fallback: bool = False,
) -> AbstractContextManager[TaskScope]:
    """Создать и привязать scope фоновой задачи; пустой `task_id` — ошибка."""
    scope = (
        task_id
        if isinstance(task_id, TaskScope)
        else TaskScope(
            task_id=task_id,
            workspace_access=workspace_access,
            workspace_dir=workspace_dir,
            conversation_id=conversation_id,
            allow_vfs_fallback=allow_vfs_fallback,
        )
    )
    return bind_task_scope(scope)


def current_task_scope() -> TaskScope | None:
    """Вернуть активный scope фоновой задачи либо `None` вне задачи."""
    return _CURRENT_TASK_SCOPE.get()
