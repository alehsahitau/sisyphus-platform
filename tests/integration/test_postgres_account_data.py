"""Интеграционный тест удаления аккаунта: inventory `app.*` и данных LangGraph.

Проверяется вся формулировка «не остаётся ни прикладных, ни графовых данных»:
после удаления A каждый пользовательский store пуст, а sentinel-данные B
сохраняются без изменений. Сценарий работает только с явной тестовой БД и
удаляет объекты namespace текущего прогона.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from src.infrastructure.persistence import PostgresAccountData
from src.infrastructure.persistence.identity.account_data_registry import DELETION_PATHS, DeletionPath

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence


def _user_inventory() -> tuple[tuple[str, str], ...]:
    """Построить inventory из реестра путей удаления (единый источник истины).

    `DELETE`-строки проверяются по user-колонке, каскадные — соединением с
    объявленным родителем. Ручной список таблиц больше не дублируется.
    """
    rows: list[tuple[str, str]] = []
    for entry in DELETION_PATHS:
        if entry.path is DeletionPath.RETAINED:
            continue
        if entry.path is DeletionPath.DELETE:
            statement = f'SELECT count(*) AS n FROM app.{entry.table} WHERE {entry.column} = %s'  # noqa: S608 - имена из статического реестра
        else:
            statement = (
                f'SELECT count(*) AS n FROM app.{entry.table} t '  # noqa: S608 - имена из статического реестра
                f'JOIN app.{entry.parent} p ON p.{entry.parent_key} = t.{entry.column} '
                'WHERE p.user_id = %s'
            )
        rows.append((entry.table, statement))
    return tuple(rows)


#: Таблицы с данными пользователя — из реестра, а не отдельного списка теста.
_USER_INVENTORY: tuple[tuple[str, str], ...] = _user_inventory()

#: Графовые таблицы не связаны FK с `app.*`: ищем по thread_id прогона.
_GRAPH_INVENTORY: tuple[tuple[str, str], ...] = (
    ('checkpoints', 'SELECT count(*) AS n FROM langgraph.checkpoints WHERE thread_id = ANY(%s)'),
    ('checkpoint_blobs', 'SELECT count(*) AS n FROM langgraph.checkpoint_blobs WHERE thread_id = ANY(%s)'),
    ('checkpoint_writes', 'SELECT count(*) AS n FROM langgraph.checkpoint_writes WHERE thread_id = ANY(%s)'),
    ('store', 'SELECT count(*) AS n FROM langgraph.store WHERE prefix = ANY(%s)'),
)


def _ids(ns: Any, tag: str) -> dict[str, str]:
    """Собрать идентификаторы данных пользователя внутри namespace прогона."""
    return {
        'tag': tag,
        'user': ns.user(tag),
        'username': ns.name(f'username-{tag}'),
        'session': ns.name(f'session-{tag}'),
        'conversation': ns.conversation(tag),
        'thread': ns.conversation(tag),
        'run': ns.run(tag),
        'share': ns.name(f'share-{tag}'),
        'proposal': ns.name(f'proposal-{tag}'),
        'decision': ns.name(f'decision-{tag}'),
        'operation': ns.name(f'operation-{tag}'),
        'server': ns.name(f'server-{tag}'),
        'provider': ns.name(f'provider-{tag}'),
        'reset': ns.name(f'reset-{tag}'),
        'token': ns.name(f'token-{tag}'),
        'goal': ns.name(f'goal-{tag}'),
        'notification': ns.name(f'notification-{tag}'),
        'research_task': ns.name(f'research-{tag}'),
    }


async def _table_exists(cur: Any, qualified: str) -> bool:
    """Проверить существование таблицы (public-копия LangGraph опциональна)."""
    await cur.execute('SELECT to_regclass(%s) IS NOT NULL AS present', (qualified,))
    row = await cur.fetchone()
    if row is None:
        return False
    # Пул может отдавать dict и tuple: не привязываемся к row_factory cleanup-пула.
    return bool(row['present'] if isinstance(row, dict) else row[0])


async def _seed_user(cur: Any, ids: dict[str, str]) -> None:
    """Создать по одной строке во всех пользовательских хранилищах."""
    await cur.execute(
        'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
        "VALUES (%s, %s, 'user', 'registered', 'x')",
        (ids['user'], ids['username']),
    )
    await cur.execute(
        "INSERT INTO app.sessions (session_id, user_id, expires_at) VALUES (%s, %s, NOW() + INTERVAL '1 day')",
        (ids['session'], ids['user']),
    )
    await cur.execute(
        'INSERT INTO app.password_reset_tokens (token_hash, user_id, expires_at) '
        "VALUES (%s, %s, NOW() + INTERVAL '15 minutes')",
        (f'hash-{ids["reset"]}', ids['user']),
    )
    # CLI-токен: в строке только SHA-256 предъявляемого значения и его префикс.
    await cur.execute(
        'INSERT INTO app.api_tokens (token_id, user_id, name, token_hash, token_prefix) VALUES (%s, %s, %s, %s, %s)',
        (
            ids['token'],
            ids['user'],
            'seed',
            hashlib.sha256(ids['token'].encode('utf-8')).hexdigest(),
            'seedprfx',
        ),
    )
    await cur.execute(
        'INSERT INTO app.user_autonomy_settings (user_id, mode) VALUES (%s, %s)',
        (ids['user'], 'high'),
    )
    await _seed_vault_and_skills(cur, ids)
    await cur.execute(
        'INSERT INTO app.conversations (conversation_id, user_id, thread_id, title) VALUES (%s, %s, %s, %s)',
        (ids['conversation'], ids['user'], ids['thread'], 'seed'),
    )
    # Tombstone удалённого разговора: переживает родителя, поэтому его нужно
    # засеять отдельно — иначе инвентаризация удаления не увидит таблицу.
    await cur.execute(
        'INSERT INTO app.deleted_conversations (conversation_id, user_id) VALUES (%s, %s)',
        (f'{ids["conversation"]}-deleted', ids['user']),
    )
    await cur.execute(
        'INSERT INTO app.messages (conversation_id, message_id, run_id, role, content) '
        "VALUES (%s, %s, %s, 'user', 'seed')",
        (ids['conversation'], f'{ids["conversation"]}-m0', ids['run']),
    )
    await cur.execute(
        'INSERT INTO app.conversation_shares '
        '(share_id, conversation_id, owner_user_id, token_hash, snapshot_seq) '
        'VALUES (%s, %s, %s, %s, 0)',
        (ids['share'], ids['conversation'], ids['user'], f'hash-{ids["share"]}'),
    )
    await cur.execute(
        'INSERT INTO app.conversation_forks '
        '(conversation_id, source_conversation_id, source_run_id, idempotency_key) '
        'VALUES (%s, %s, %s, %s)',
        (ids['conversation'], f'{ids["conversation"]}-source', ids['run'], f'fork-{ids["tag"]}'),
    )
    await cur.execute(
        'INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status, last_seq) '
        "VALUES (%s, %s, %s, %s, 'agent', 'completed', 0)",
        (ids['run'], ids['conversation'], ids['thread'], ids['user']),
    )
    await cur.execute(
        "INSERT INTO app.run_inputs (run_id, prompt) VALUES (%s, 'seed')",
        (ids['run'],),
    )
    await cur.execute(
        "INSERT INTO app.run_events (run_id, seq, event_id, kind) VALUES (%s, 0, %s, 'run.terminal')",
        (ids['run'], f'{ids["run"]}-e0'),
    )
    await cur.execute(
        'INSERT INTO app.run_metrics (run_id, agent_id, status) VALUES (%s, %s, %s)',
        (ids['run'], 'agent', 'completed'),
    )
    await _seed_routing_and_triggers(cur, ids)
    await cur.execute(
        'INSERT INTO app.proposals '
        '(proposal_id, run_id, conversation_id, user_id, profile_id, section, before_text, after_text, '
        'base_version, proposal_hash, status) '
        "VALUES (%s, %s, %s, %s, %s, 'summary', 'a', 'b', 1, %s, 'pending')",
        (
            ids['proposal'],
            ids['run'],
            ids['conversation'],
            ids['user'],
            ids['user'],
            f'hash-{ids["proposal"]}',
        ),
    )
    await cur.execute(
        "INSERT INTO app.decisions (decision_id, proposal_id, actor_id, decision) VALUES (%s, %s, %s, 'approve')",
        (ids['decision'], ids['proposal'], ids['user']),
    )
    await cur.execute(
        'INSERT INTO app.operations (operation_id, run_id, tool_name, payload_hash, status) '
        "VALUES (%s, %s, 'tool', 'hash', 'committed')",
        (ids['operation'], ids['run']),
    )
    await _seed_memory_workspace(cur, ids)
    await cur.execute(
        'INSERT INTO app.mcp_servers (server_id, user_id, name, url) VALUES (%s, %s, %s, %s)',
        (ids['server'], ids['user'], f'seed-{ids["tag"]}', 'https://mcp.example.com/mcp'),
    )
    await cur.execute(
        'INSERT INTO app.mcp_server_tools (server_id, name, schema_hash, risk, enabled) '
        "VALUES (%s, 'list_jobs', 'schema-hash', 'read', TRUE)",
        (ids['server'],),
    )
    await cur.execute(
        'INSERT INTO app.mcp_call_events (user_id, server_id, tool_name, status, reason_code, args_digest) '
        "VALUES (%s, %s, 'list_jobs', 'ok', 'ok', 'digest')",
        (ids['user'], ids['server']),
    )
    await cur.execute(
        'INSERT INTO app.message_feedback (conversation_id, run_id, user_id, rating) VALUES (%s, %s, %s, 1)',
        (ids['conversation'], ids['run'], ids['user']),
    )
    await cur.execute(
        'INSERT INTO app.user_llm_providers (provider_id, user_id, label, base_url, compatibility) '
        "VALUES (%s, %s, 'seed', 'https://api.example.com/v1', 'openai_chat')",
        (ids['provider'], ids['user']),
    )
    await cur.execute(
        'INSERT INTO app.web_search_usage (conversation_id, user_id, search_calls) VALUES (%s, %s, 0)',
        (ids['conversation'], ids['user']),
    )
    # Очередь сообщений активного запуска тоже пользовательские данные.
    await cur.execute(
        'INSERT INTO app.run_messages (message_id, run_id, conversation_id, user_id, content) '
        'VALUES (%s, %s, %s, %s, %s)',
        (f'{ids["run"]}-queued', ids['run'], ids['conversation'], ids['user'], 'seed'),
    )
    # Цель и уведомление — пользовательские данные: без строк в них инвентаризация
    # удаления видит таблицы, которые тест не засеял.
    await cur.execute(
        'INSERT INTO app.goals (goal_id, user_id, conversation_id, agent_id, title, status) '
        "VALUES (%s, %s, %s, 'agent', 'seed', 'running')",
        (ids['goal'], ids['user'], ids['conversation']),
    )
    await cur.execute(
        'INSERT INTO app.notifications (notification_id, user_id, kind, artifact_type, artifact_id) '
        "VALUES (%s, %s, 'goal.ready', 'goal', %s)",
        (ids['notification'], ids['user'], ids['goal']),
    )
    await cur.execute(
        'INSERT INTO app.goal_runs (goal_id, run_id) VALUES (%s, %s)',
        (ids['goal'], ids['run']),
    )
    await cur.execute(
        'INSERT INTO app.research_tasks '
        '(research_task_id, user_id, title, question, agent_id, status, run_id, conversation_id) '
        "VALUES (%s, %s, 'seed research', 'seed question', 'research_assistant', 'completed', %s, %s)",
        (ids['research_task'], ids['user'], ids['run'], ids['conversation']),
    )
    subagent_task_id = str(uuid4())
    await cur.execute(
        'INSERT INTO app.conversations '
        '(conversation_id, user_id, thread_id, title, conversation_kind) '
        "VALUES (%s, %s, %s, 'subagent seed', 'subagent')",
        (f'{ids["conversation"]}-subagent', ids['user'], f'{ids["thread"]}-subagent'),
    )
    await cur.execute(
        'INSERT INTO app.subagent_tasks '
        '(task_id, user_id, parent_conversation_id, parent_run_id, root_run_id, '
        'task_conversation_id, agent_name, title, workspace_access, status, deadline_at) '
        "VALUES (%s, %s, %s, %s, %s, %s, 'code_worker', 'seed', 'none', 'active', "
        "NOW() + INTERVAL '15 minutes')",
        (
            subagent_task_id,
            ids['user'],
            ids['conversation'],
            ids['run'],
            ids['run'],
            f'{ids["conversation"]}-subagent',
        ),
    )
    await cur.execute(
        'INSERT INTO app.subagent_task_inputs '
        '(task_id, generation, instruction, source_run_id, source_tool_call_id) '
        "VALUES (%s, 1, 'seed instruction', %s, %s)",
        (subagent_task_id, ids['run'], f'tool-{ids["tag"]}'),
    )


async def _seed_vault_and_skills(cur: Any, ids: dict[str, str]) -> None:
    """Засеять Secret Vault и control plane куратора скиллов."""
    await cur.execute(
        'INSERT INTO app.user_secrets '
        '(secret_id, user_id, scope, binding_key, display_hint, ciphertext, nonce, wrapped_dek, kek_version) '
        "VALUES (%s, %s, 'llm_provider', %s, 'seed', %s, %s, %s, 1)",
        (
            f'{ids["user"]}-secret',
            ids['user'],
            f'llm.{ids["tag"]}',
            b'ciphertext',
            b'0' * 12,
            b'wrapped',
        ),
    )
    await cur.execute(
        'INSERT INTO app.skill_curator_state (user_id) VALUES (%s)',
        (ids['user'],),
    )
    await cur.execute(
        'INSERT INTO app.skill_curation_jobs (job_id, user_id, "trigger", status, finished_at) '
        "VALUES (%s, %s, 'manual', 'completed', NOW())",
        (str(uuid4()), ids['user']),
    )
    await cur.execute(
        'INSERT INTO app.skill_proposals '
        '(proposal_id, user_id, kind, status, proposed_fingerprint, dedupe_key, object_key) '
        "VALUES (%s, %s, 'create', 'pending', %s, %s, %s)",
        (
            str(uuid4()),
            ids['user'],
            f'fp-{ids["tag"]}',
            f'dedupe-{ids["tag"]}',
            f'users/{ids["user"]}/skill_proposals/{ids["tag"]}.json',
        ),
    )


async def _seed_routing_and_triggers(cur: Any, ids: dict[str, str]) -> None:
    """Засеять triage-предложения, fork-группы и пользовательские триггеры."""
    await cur.execute(
        'INSERT INTO app.steer_branch_proposals '
        '(proposal_id, user_id, conversation_id, run_id, content, idempotency_key, content_fingerprint, status) '
        "VALUES (%s, %s, %s, %s, 'seed', %s, 'fingerprint', 'pending')",
        (
            str(uuid4()),
            ids['user'],
            ids['conversation'],
            ids['run'],
            f'steer-{ids["tag"]}',
        ),
    )
    fork_group_id = str(uuid4())
    await cur.execute(
        'INSERT INTO app.fork_groups '
        '(group_id, user_id, source_conversation_id, source_run_id, kind, status, suggestion) '
        "VALUES (%s, %s, %s, %s, 'speculative', 'running', 'speculative_auto_fork')",
        (fork_group_id, ids['user'], ids['conversation'], f'{ids["run"]}-fork'),
    )
    await cur.execute(
        'INSERT INTO app.fork_group_branches '
        '(branch_id, group_id, branch_index, conversation_id, run_id, strategy) '
        "VALUES (%s, %s, 0, %s, %s, 'direct')",
        (str(uuid4()), fork_group_id, ids['conversation'], f'{ids["run"]}-branch'),
    )
    await cur.execute(
        'INSERT INTO app.user_triggers '
        '(trigger_id, user_id, name, kind, schedule_type, cron_expr, timezone, payload_json) '
        "VALUES (%s, %s, %s, 'memory_curation', 'cron', '0 3 * * 1', 'UTC', '{}'::jsonb)",
        (f'{ids["run"]}-trigger', ids['user'], f'seed-trigger-{ids["tag"]}'),
    )
    await cur.execute(
        'INSERT INTO app.trigger_runs '
        '(trigger_run_id, trigger_id, user_id, scheduled_for, status) '
        "VALUES (%s, %s, %s, NOW(), 'completed')",
        (f'{ids["run"]}-trigger-run', f'{ids["run"]}-trigger', ids['user']),
    )


async def _seed_memory_workspace(cur: Any, ids: dict[str, str]) -> None:
    """Засеять control plane файловой памяти одной строкой на таблицу."""
    await cur.execute(
        'INSERT INTO app.memory_workspace_revisions (user_id, author, manifest) '
        "VALUES (%s, 'user', '{}'::jsonb) RETURNING revision_id",
        (ids['user'],),
    )
    revision_row = await cur.fetchone()
    revision_id = revision_row['revision_id'] if isinstance(revision_row, dict) else revision_row[0]
    await cur.execute(
        'INSERT INTO app.memory_workspace_state (user_id, active_revision, memory_epoch) VALUES (%s, %s, 0)',
        (ids['user'], revision_id),
    )
    await cur.execute(
        'INSERT INTO app.memory_inbox (inbox_id, user_id, object_key, source_run_id, status) '
        "VALUES (%s, %s, %s, %s, 'pending')",
        (str(uuid4()), ids['user'], f'users/{ids["user"]}/inbox/{uuid4()}.md', ids['run']),
    )
    await cur.execute(
        'INSERT INTO app.memory_workspace_events '
        '(event_id, user_id, revision_id, event_type, actor, metadata) '
        "VALUES (%s, %s, %s, 'revision.created', 'user', '{}'::jsonb)",
        (str(uuid4()), ids['user'], revision_id),
    )
    await cur.execute(
        'INSERT INTO app.memory_curation_jobs '
        '(job_id, user_id, "trigger", status, expected_epoch, base_revision, created_at, updated_at, finished_at) '
        "VALUES (%s, %s, 'schedule', 'completed', 0, %s, NOW(), NOW(), NOW())",
        (str(uuid4()), ids['user'], revision_id),
    )


async def _seed_graph(cur: Any, ids: dict[str, str], *, schema: str) -> None:
    """Создать checkpoints/blobs/writes и Store-профиль в указанной схеме."""
    qualified = {'schema': sql.Identifier(schema)}
    await cur.execute(
        sql.SQL(
            'INSERT INTO {schema}.checkpoints (thread_id, checkpoint_ns, checkpoint_id, type, checkpoint) '
            "VALUES (%s, '', 'cp-1', 'json', %s::jsonb)"
        ).format(**qualified),
        (ids['thread'], '{}'),
    )
    await cur.execute(
        sql.SQL(
            'INSERT INTO {schema}.checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) '
            "VALUES (%s, '', 'channel', '1', 'json', NULL)"
        ).format(**qualified),
        (ids['thread'],),
    )
    await cur.execute(
        sql.SQL(
            'INSERT INTO {schema}.checkpoint_writes '
            '(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob) '
            "VALUES (%s, '', 'cp-1', 'task-1', 0, 'channel', 'json', %s)"
        ).format(**qualified),
        (ids['thread'], b'seed'),
    )
    await cur.execute(
        sql.SQL("INSERT INTO {schema}.store (prefix, key, value) VALUES (%s, 'AGENTS.md', %s::jsonb)").format(
            **qualified
        ),
        (f'{ids["user"]}.profile', '{}'),
    )


async def _counts(cur: Any, inventory: Sequence[tuple[str, str]], param: Any) -> dict[str, int]:
    """Снять счётчики по фиксированному inventory."""
    result: dict[str, int] = {}
    for label, statement in inventory:
        await cur.execute(statement, (param,))
        row = await cur.fetchone()
        result[label] = int(row['n']) if row is not None else -1
    return result


def _graph_inventory(*, public_copy: bool) -> tuple[tuple[str, str], ...]:
    """Дополнить графовый inventory public-копией, если она существует."""
    if not public_copy:
        return _GRAPH_INVENTORY
    public_rows = tuple((f'public.{label}', sql.replace('langgraph.', 'public.')) for label, sql in _GRAPH_INVENTORY)
    return _GRAPH_INVENTORY + public_rows


def _register_cleanup(registry: Any, ns: Any) -> None:
    """Удалять только объекты текущего namespace; вызывать после создания user A."""

    async def _cleanup() -> None:
        pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
            conninfo=registry.dsn,
            min_size=1,
            max_size=1,
            open=False,
            kwargs={'autocommit': True, 'row_factory': dict_row},
        )
        await pool.open(wait=True)
        try:
            account = PostgresAccountData(pool=pool)
            for tag in ('a', 'b'):
                await account.delete_user_data(user_id=ns.user(tag))
            async with pool.connection() as conn, conn.cursor() as cur:
                for schema in ('langgraph', 'public'):
                    if not await _table_exists(cur, f'{schema}.checkpoints'):
                        continue
                    for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
                        await cur.execute(
                            sql.SQL('DELETE FROM {}.{} WHERE thread_id LIKE %s').format(
                                sql.Identifier(schema), sql.Identifier(table)
                            ),
                            (ns.like,),
                        )
                    await cur.execute(
                        sql.SQL('DELETE FROM {}.store WHERE prefix LIKE %s').format(sql.Identifier(schema)),
                        (ns.like,),
                    )
                await cur.execute('DELETE FROM app.users WHERE user_id = ANY(%s)', ([ns.user('a'), ns.user('b')],))
                # Tombstone переживает удаление по контракту; тестовый namespace
                # обязан убрать и свои отметки, иначе следующая БД-приёмка увидит
                # удалённых пользователей прошлого прогона.
                await cur.execute(
                    'DELETE FROM app.deleted_user_threads WHERE user_id = ANY(%s)',
                    ([ns.user('a'), ns.user('b')],),
                )
                await cur.execute(
                    'DELETE FROM app.deleted_users WHERE user_id = ANY(%s)',
                    ([ns.user('a'), ns.user('b')],),
                )
        finally:
            await pool.close()

    registry.register(_cleanup)


def test_account_deletion_removes_full_inventory_and_keeps_user_b(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Удаление A опустошает каждый пользовательский store; sentinel-данные B целы."""
    ns = run_namespace
    a = _ids(ns, 'a')
    b = _ids(ns, 'b')
    threads = {
        'a': [a['thread'], f'{a["user"]}.profile'],
        'b': [b['thread'], f'{b["user"]}.profile'],
    }

    async def _scenario() -> tuple[
        dict[str, int], dict[str, int], dict[str, int], dict[str, int], dict[str, int], dict[str, int]
    ]:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await _seed_user(cur, a)
                _register_cleanup(cleanup_registry, ns)
                await _seed_user(cur, b)
                public_copy = await _table_exists(cur, 'public.checkpoints')
                await _seed_graph(cur, a, schema='langgraph')
                await _seed_graph(cur, b, schema='langgraph')
                if public_copy:
                    await _seed_graph(cur, a, schema='public')
                    await _seed_graph(cur, b, schema='public')
                graph_inventory = _graph_inventory(public_copy=public_copy)
                a_before = await _counts(cur, _USER_INVENTORY, a['user'])
                b_before = await _counts(cur, _USER_INVENTORY, b['user'])
                graph_a_before = await _counts(cur, graph_inventory, threads['a'])
                graph_b_before = await _counts(cur, graph_inventory, threads['b'])
                assert all(value > 0 for value in a_before.values()), a_before
                assert all(value > 0 for value in b_before.values()), b_before
                assert all(value > 0 for value in graph_a_before.values()), graph_a_before
                assert all(value > 0 for value in graph_b_before.values()), graph_b_before

            await PostgresAccountData(pool=pool).delete_user_data(user_id=a['user'])

            async with pool.connection() as conn, conn.cursor() as cur:
                a_after = await _counts(cur, _USER_INVENTORY, a['user'])
                b_after = await _counts(cur, _USER_INVENTORY, b['user'])
                graph_a_after = await _counts(cur, graph_inventory, threads['a'])
                graph_b_after = await _counts(cur, graph_inventory, threads['b'])
            return a_after, b_after, b_before, graph_a_after, graph_b_after, graph_b_before
        finally:
            await pool.close()

    a_after, b_after, b_before, graph_a_after, graph_b_after, graph_b_before = selector_run(_scenario())

    assert all(value == 0 for value in a_after.values()), a_after
    assert all(value == 0 for value in graph_a_after.values()), graph_a_after
    assert b_after == b_before, (b_before, b_after)
    assert graph_b_after == graph_b_before, (graph_b_before, graph_b_after)


def test_account_deletion_is_idempotent(
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Повторное удаление не падает на отсутствующих данных."""
    ids = _ids(run_namespace, 'a')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=1)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await _seed_user(cur, ids)
                _register_cleanup(cleanup_registry, run_namespace)
            account = PostgresAccountData(pool=pool)
            await account.delete_user_data(user_id=ids['user'])
            await account.delete_user_data(user_id=ids['user'])
            async with pool.connection() as conn, conn.cursor() as cur:
                left = await _counts(cur, _USER_INVENTORY, ids['user'])
                assert all(value == 0 for value in left.values()), left
                await cur.execute(
                    'SELECT count(*) AS n FROM app.deleted_users WHERE user_id = %s',
                    (ids['user'],),
                )
                tombstone = await cur.fetchone()
                await cur.execute(
                    'SELECT count(*) AS n FROM app.deleted_user_threads WHERE user_id = %s',
                    (ids['user'],),
                )
                threads = await cur.fetchone()
            assert int(tombstone['n']) == 1
            assert int(threads['n']) > 0
        finally:
            await pool.close()

    selector_run(_scenario())
