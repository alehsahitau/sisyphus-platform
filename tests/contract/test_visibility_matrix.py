"""Контракт матрицы видимости разговоров, запусков и служебных сообщений.

Тест требует явного решения для каждого runtime-SQL, где используются
`conversation_kind` или `execution_class`, и фиксирует единый источник
констант в `application.conversations.visibility`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from src.application.conversations.visibility import (
    BACKGROUND_EXECUTION_CLASSES,
    CONVERSATION_KIND_CHAT,
    CONVERSATION_KIND_RESEARCH,
    CONVERSATION_KIND_SUBAGENT,
    HIDDEN_CONVERSATION_KINDS,
    SEARCH_CONVERSATION_KINDS,
    SYSTEM_ORIGIN_EXECUTION_CLASSES,
    SYSTEM_ORIGIN_METADATA_KEY,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
    conversation_kind_for,
)
from src.infrastructure.persistence.runs.run_repository_queue import _LIST_CLAIMABLE_SQL
from src.infrastructure.persistence.sql_visibility import (
    CURATION_EXCLUDED_EXECUTION_CLASSES_SQL,
    SEARCH_CONVERSATION_KINDS_SQL,
    SYSTEM_ORIGIN_EXECUTION_CLASSES_SQL,
    TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL,
    USER_RUN_LIST_EXCLUDED_CLASSES_SQL,
    VISIBLE_MESSAGE_PREDICATE_M,
    sql_string_literals,
    visible_message_predicate,
)

_PERSISTENCE_ROOT = Path('src/infrastructure/persistence')
_COLUMNS = ('execution_class', 'conversation_kind')

#: Явное решение по каждому файлу runtime-SQL с колонками видимости.
_VISIBILITY_SQL_DECISIONS: dict[str, str] = {
    'src/infrastructure/persistence/conversations/conversation_read_model_postgres.py': (
        'user reads/list only chat; search whitelist chat/research; system-origin input hidden'
    ),
    'src/infrastructure/persistence/conversations/history_store_postgres.py': (
        'user reads/get/delete only chat; message reads hide system-origin input'
    ),
    'src/infrastructure/persistence/memory_workspace/curation_postgres.py': (
        'curators exclude research/speculative_fork/subagent; followup input hidden, answer visible'
    ),
    'src/infrastructure/persistence/skill_curator/postgres.py': (
        'curators exclude research/speculative_fork/subagent; followup input hidden, answer visible'
    ),
    'src/infrastructure/persistence/runs/run_repository_read.py': (
        'user run list excludes research/speculative_fork/subagent/subagent_followup'
    ),
    'src/infrastructure/persistence/runs/run_repository_accept.py': (
        'write path stores execution_class; not a visibility filter'
    ),
    'src/infrastructure/persistence/triggers/trigger_repository_postgres.py': (
        'event triggers exclude scheduled/speculative_fork/subagent/subagent_followup'
    ),
    'src/infrastructure/persistence/subagent_tasks/read.py': (
        'cleanup when parent conversation is absent/deleted or hidden task conversation is absent/deleted/not subagent; '
        'not a user read'
    ),
    'src/infrastructure/persistence/runs/run_repository_queue.py': (
        'claim priority and quota: HITL/aged/interactive ordering and global background cap; '
        'does not hide classes from the worker'
    ),
}


def _docstring_ids(tree: ast.AST) -> set[int]:
    """Идентификаторы узлов-докстрингов, чтобы не считать их SQL."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def _sql_strings_with_visibility_columns(path: Path) -> list[str]:
    """Собрать строковые константы файла, похожие на SQL и содержащие колонки видимости."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    docstrings = _docstring_ids(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or id(node) in docstrings:
            continue
        if not any(column in node.value for column in _COLUMNS):
            continue
        if not re.search(r'\b(SELECT|INSERT|UPDATE|DELETE|WHERE|AND|OR|SET|CHECK)\b', node.value):
            continue
        found.append(' '.join(node.value.split()))
    return found


def _all_visibility_sql_files() -> dict[str, list[str]]:
    return {
        path.as_posix(): strings
        for path in sorted(_PERSISTENCE_ROOT.rglob('*.py'))
        if (strings := _sql_strings_with_visibility_columns(path))
    }


def test_constants_are_single_source_and_match_schema_values() -> None:
    """Значения констант совпадают с контрактом этапа 1b."""
    assert sorted(HIDDEN_CONVERSATION_KINDS) == ['research', 'subagent']
    assert sorted(BACKGROUND_EXECUTION_CLASSES) == ['subagent']
    assert sorted(SYSTEM_ORIGIN_EXECUTION_CLASSES) == ['subagent_followup']
    assert SYSTEM_ORIGIN_METADATA_KEY == 'origin'
    assert sorted(SEARCH_CONVERSATION_KINDS) == ['chat', 'research']
    assert 'subagent' not in SEARCH_CONVERSATION_KINDS
    assert conversation_kind_for('subagent') == CONVERSATION_KIND_SUBAGENT
    assert conversation_kind_for('research') == CONVERSATION_KIND_RESEARCH
    assert conversation_kind_for(SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP) == CONVERSATION_KIND_CHAT


def test_sql_literals_are_derived_from_visibility_constants() -> None:
    """SQL-фрагменты не дублируют списки видов и классов вручную."""
    assert SEARCH_CONVERSATION_KINDS_SQL == "'chat', 'research'"
    assert SYSTEM_ORIGIN_EXECUTION_CLASSES_SQL == "'subagent_followup'"
    assert CURATION_EXCLUDED_EXECUTION_CLASSES_SQL == "'research', 'speculative_fork', 'subagent'"
    assert USER_RUN_LIST_EXCLUDED_CLASSES_SQL == ("'research', 'speculative_fork', 'subagent', 'subagent_followup'")
    assert TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL == (
        "'scheduled', 'speculative_fork', 'subagent', 'subagent_followup'"
    )
    assert sql_string_literals({'b', 'a'}) == "'a', 'b'"
    predicate = visible_message_predicate('m')
    assert predicate == VISIBLE_MESSAGE_PREDICATE_M
    assert "m.role = 'user'" in VISIBLE_MESSAGE_PREDICATE_M
    assert "COALESCE(m.metadata->>'origin', '')" in VISIBLE_MESSAGE_PREDICATE_M
    assert "IN ('subagent_followup')" in VISIBLE_MESSAGE_PREDICATE_M


def test_every_runtime_sql_with_visibility_columns_has_explicit_decision() -> None:
    """Новый SQL с conversation_kind/execution_class требует решения в реестре."""
    found = _all_visibility_sql_files()

    assert set(found) == set(_VISIBILITY_SQL_DECISIONS)
    for path, decision in _VISIBILITY_SQL_DECISIONS.items():
        assert decision
        assert found[path]


def test_user_reads_and_search_keep_chat_only_and_search_whitelist() -> None:
    """Пользовательские чтения chat-only, поиск — белый список chat/research."""
    read_model = (_PERSISTENCE_ROOT / 'conversations' / 'conversation_read_model_postgres.py').read_text(
        encoding='utf-8'
    )
    history = (_PERSISTENCE_ROOT / 'conversations' / 'history_store_postgres.py').read_text(encoding='utf-8')

    assert "conversation_kind = 'chat'" in read_model
    assert "conversation_kind = 'chat'" in history
    assert 'conversation_kind IN ({SEARCH_CONVERSATION_KINDS_SQL})' in read_model
    assert "'subagent'" not in SEARCH_CONVERSATION_KINDS_SQL
    assert "'research'" in SEARCH_CONVERSATION_KINDS_SQL
    assert 'visible_message_predicate(' in read_model
    assert 'visible_message_predicate(' in history
    assert "conversation_kind <> 'chat'" in (_PERSISTENCE_ROOT / 'memory_workspace' / 'curation_postgres.py').read_text(
        encoding='utf-8'
    )


def test_curators_and_triggers_exclude_background_and_system_runs_by_constant() -> None:
    """Кураторы и триггеры используют выведенные константы классов."""
    curation = (_PERSISTENCE_ROOT / 'memory_workspace' / 'curation_postgres.py').read_text(encoding='utf-8')
    skill_curator = (_PERSISTENCE_ROOT / 'skill_curator' / 'postgres.py').read_text(encoding='utf-8')
    triggers = (_PERSISTENCE_ROOT / 'triggers' / 'trigger_repository_postgres.py').read_text(encoding='utf-8')
    run_read = (_PERSISTENCE_ROOT / 'runs' / 'run_repository_read.py').read_text(encoding='utf-8')

    assert 'CURATION_EXCLUDED_EXECUTION_CLASSES_SQL' in curation
    assert 'CURATION_EXCLUDED_EXECUTION_CLASSES_SQL' in skill_curator
    assert 'TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL' in triggers
    assert 'USER_RUN_LIST_EXCLUDED_CLASSES_SQL' in run_read
    assert 'subagent_followup' not in CURATION_EXCLUDED_EXECUTION_CLASSES_SQL
    assert "'subagent'" in CURATION_EXCLUDED_EXECUTION_CLASSES_SQL
    assert "'subagent'" in TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL
    assert "'subagent_followup'" in TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL
    assert "'subagent'" in USER_RUN_LIST_EXCLUDED_CLASSES_SQL
    assert "'subagent_followup'" in USER_RUN_LIST_EXCLUDED_CLASSES_SQL
    assert 'VISIBLE_MESSAGE_PREDICATE_M' in curation
    assert 'VISIBLE_MESSAGE_PREDICATE_M' in skill_curator


def test_queue_and_reconcile_keep_worker_visible_all_classes() -> None:
    """Очередь использует execution_class только для приоритета/квот, не для скрытия."""
    queue = (_PERSISTENCE_ROOT / 'runs' / 'run_repository_queue.py').read_text(encoding='utf-8')
    reconcile = (_PERSISTENCE_ROOT / 'runs' / 'run_repository_reconcile.py').read_text(encoding='utf-8')

    assert 'conversation_kind' not in _LIST_CLAIMABLE_SQL
    assert 'execution_class' in _LIST_CLAIMABLE_SQL
    # Приоритет и фоновая квота не превращают классы в visibility-фильтр.
    assert 'execution_class NOT IN' not in queue
    assert 'execution_class NOT IN' not in reconcile
    assert _sql_strings_with_visibility_columns(_PERSISTENCE_ROOT / 'runs' / 'run_repository_reconcile.py') == []


def test_migrations_and_retention_decisions_are_recorded() -> None:
    """Исторический индекс 320 и retention не переписываются этапом 1b."""
    curation_index = Path('db/migrations/320_memory_curator/010_memory_curator.sql').read_text(encoding='utf-8')
    retention = Path('db/maintenance/010_retention.sql').read_text(encoding='utf-8')

    assert 'runs_curation_window_idx' in curation_index
    assert "execution_class <> 'research'" in curation_index
    assert 'EXPLAIN' not in curation_index
    assert "AND c.conversation_kind = 'chat'" in retention
