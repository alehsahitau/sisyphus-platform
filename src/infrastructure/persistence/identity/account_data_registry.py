"""Реестр путей удаления таблиц `app.*` при удалении аккаунта.

Один факт — в одном месте: и SQL-набор `delete_user_data`, и contract-тест
покрытия берут таблицы отсюда. Новая таблица с данными пользователя не может
попасть в схему без объявленного пути удаления.

Пути:
    * `DELETE` — строка удаляется явным `DELETE ... WHERE user_id = ...`;
    * `CASCADE` — строка удаляется FK-каскадом от родителя, у которого путь
      уже объявлен; `parent` — таблица-родитель, `column` — колонка ребёнка;
    * `RETAINED` — таблица намеренно переживает удаление (durable tombstone).

`CASCADE` не выполняется отдельным statement: каскад делает PostgreSQL.
Порядок `DELETE`-записей совпадает с порядком выполнения и важен: дочерние
таблицы без FK (`proposals`, `run_events`) исчезают вместе с `app.runs`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    'DELETION_PATHS',
    'RETAINED_TABLES',
    'DeletionPath',
    'TableDeletion',
    'delete_tables',
    'retained_tables',
]


class DeletionPath(StrEnum):
    """Как исчезает строка пользователя при удалении аккаунта."""

    DELETE = 'delete'
    CASCADE = 'cascade'
    RETAINED = 'retained'


@dataclass(frozen=True, slots=True)
class TableDeletion:
    """Объявленный путь удаления одной таблицы.

    Attributes:
        table: Имя таблицы в схеме `app`.
        path: Способ удаления строк пользователя.
        column: Для `DELETE` — user-колонка; для `CASCADE` — колонка ребёнка,
            по которой происходит соединение с родителем.
        parent: Таблица-родитель для `CASCADE`.
        parent_key: Колонка родителя, на которую ссылается `column` в `CASCADE`.
    """

    table: str
    path: DeletionPath
    column: str = 'user_id'
    parent: str | None = None
    parent_key: str | None = None


#: Полный реестр таблиц схемы `app`. Порядок `DELETE`-записей — порядок удаления.
DELETION_PATHS: tuple[TableDeletion, ...] = (
    TableDeletion('memory_curation_jobs', DeletionPath.DELETE),
    TableDeletion('memory_inbox', DeletionPath.DELETE),
    TableDeletion('memory_workspace_events', DeletionPath.DELETE),
    TableDeletion('memory_workspace_revisions', DeletionPath.DELETE),
    TableDeletion('memory_workspace_state', DeletionPath.DELETE),
    TableDeletion('skill_proposals', DeletionPath.DELETE),
    TableDeletion('skill_curation_jobs', DeletionPath.DELETE),
    TableDeletion('skill_curator_state', DeletionPath.DELETE),
    TableDeletion('mcp_call_events', DeletionPath.DELETE),
    TableDeletion('mcp_servers', DeletionPath.DELETE),
    TableDeletion('user_llm_providers', DeletionPath.DELETE),
    TableDeletion('user_secrets', DeletionPath.DELETE),
    TableDeletion('web_search_usage', DeletionPath.DELETE),
    TableDeletion('deleted_conversations', DeletionPath.DELETE),
    TableDeletion('notifications', DeletionPath.DELETE),
    TableDeletion('trigger_runs', DeletionPath.DELETE),
    TableDeletion('user_triggers', DeletionPath.DELETE),
    TableDeletion('goals', DeletionPath.DELETE),
    TableDeletion('research_tasks', DeletionPath.DELETE),
    TableDeletion('subagent_tasks', DeletionPath.DELETE),
    TableDeletion('conversations', DeletionPath.DELETE),
    TableDeletion('run_messages', DeletionPath.DELETE),
    TableDeletion('runs', DeletionPath.DELETE),
    TableDeletion('password_reset_tokens', DeletionPath.DELETE),
    TableDeletion('sessions', DeletionPath.DELETE),
    # CLI-токены удаляются перед `users`: строка адресуется владельцем, а её
    # копия после удаления аккаунта не нужна ни для чего.
    TableDeletion('api_tokens', DeletionPath.DELETE),
    TableDeletion('users', DeletionPath.DELETE),
    TableDeletion(
        'messages',
        DeletionPath.CASCADE,
        column='conversation_id',
        parent='conversations',
        parent_key='conversation_id',
    ),
    TableDeletion(
        'conversation_shares',
        DeletionPath.CASCADE,
        column='conversation_id',
        parent='conversations',
        parent_key='conversation_id',
    ),
    TableDeletion(
        'message_feedback',
        DeletionPath.CASCADE,
        column='conversation_id',
        parent='conversations',
        parent_key='conversation_id',
    ),
    TableDeletion(
        'conversation_forks',
        DeletionPath.CASCADE,
        column='conversation_id',
        parent='conversations',
        parent_key='conversation_id',
    ),
    TableDeletion('fork_groups', DeletionPath.CASCADE, column='user_id', parent='users', parent_key='user_id'),
    TableDeletion(
        'fork_group_branches',
        DeletionPath.CASCADE,
        column='group_id',
        parent='fork_groups',
        parent_key='group_id',
    ),
    TableDeletion(
        'subagent_task_inputs',
        DeletionPath.CASCADE,
        column='task_id',
        parent='subagent_tasks',
        parent_key='task_id',
    ),
    TableDeletion('run_events', DeletionPath.CASCADE, column='run_id', parent='runs', parent_key='run_id'),
    TableDeletion('run_inputs', DeletionPath.CASCADE, column='run_id', parent='runs', parent_key='run_id'),
    TableDeletion('run_metrics', DeletionPath.CASCADE, column='run_id', parent='runs', parent_key='run_id'),
    TableDeletion(
        'steer_branch_proposals',
        DeletionPath.CASCADE,
        column='run_id',
        parent='runs',
        parent_key='run_id',
    ),
    TableDeletion('proposals', DeletionPath.CASCADE, column='run_id', parent='runs', parent_key='run_id'),
    TableDeletion(
        'decisions',
        DeletionPath.CASCADE,
        column='proposal_id',
        parent='proposals',
        parent_key='proposal_id',
    ),
    TableDeletion('operations', DeletionPath.CASCADE, column='run_id', parent='runs', parent_key='run_id'),
    TableDeletion(
        'mcp_server_tools',
        DeletionPath.CASCADE,
        column='server_id',
        parent='mcp_servers',
        parent_key='server_id',
    ),
    TableDeletion(
        'user_autonomy_settings',
        DeletionPath.CASCADE,
        column='user_id',
        parent='users',
        parent_key='user_id',
    ),
    TableDeletion(
        'goal_runs',
        DeletionPath.CASCADE,
        column='goal_id',
        parent='goals',
        parent_key='goal_id',
    ),
    TableDeletion('deleted_users', DeletionPath.RETAINED),
    TableDeletion('deleted_user_threads', DeletionPath.RETAINED),
)

#: Таблицы, которые обязаны пережить удаление: durable tombstone и карта тредов.
RETAINED_TABLES: frozenset[str] = frozenset(
    entry.table for entry in DELETION_PATHS if entry.path is DeletionPath.RETAINED
)


def delete_tables() -> tuple[str, ...]:
    """Вернуть таблицы, которые удаляются явным `DELETE` (в порядке выполнения)."""
    return tuple(entry.table for entry in DELETION_PATHS if entry.path is DeletionPath.DELETE)


def retained_tables() -> tuple[str, ...]:
    """Вернуть таблицы tombstone, сохраняемые после удаления аккаунта."""
    return tuple(entry.table for entry in DELETION_PATHS if entry.path is DeletionPath.RETAINED)
