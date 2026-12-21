"""Офлайн-проверка синтаксиса SQL через `sqlglot` (`scripts/db/sql_syntax.py`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.db import sql_syntax


def test_validate_sql_text_reports_parse_error_with_source() -> None:
    """Битая DDL-конструкция валит проверку и называет файл-источник."""
    with pytest.raises(ValueError, match=r'broken\.sql:'):
        sql_syntax.validate_sql_text('CREATE TABLE app.x (id INTEGER;', source='broken.sql')


def test_normalize_for_parser_handles_comment_on_constraint_multiline() -> None:
    """Валидный PostgreSQL `COMMENT ON CONSTRAINT` с переносом строки не ложная ошибка."""
    text = "COMMENT ON CONSTRAINT c ON app.t IS\n    'semantic, episodic';\n"
    normalized = sql_syntax.normalize_for_parser(text)

    assert 'COMMENT ON TABLE app.t IS' in normalized
    assert 'CONSTRAINT c' not in normalized
    sql_syntax.validate_sql_text(normalized, source='constraint.sql')


def test_all_managed_sql_files_parse() -> None:
    """Весь управляемый `db/` проходит офлайн-парсер PostgreSQL."""
    paths = sql_syntax.managed_sql_files()

    assert paths
    assert sql_syntax.validate_paths(paths) == len(paths)


def test_cli_returns_failure_for_syntax_error(tmp_path: Path) -> None:
    """CLI возвращает 1 и не выдаёт битый файл за проверенный."""
    broken = tmp_path / 'broken.sql'
    broken.write_text('SELECT FROM;', encoding='utf-8')

    assert sql_syntax.main([str(broken)]) == 1


def test_db_manager_verify_calls_offline_syntax_parser() -> None:
    """`verify-sql` запускает парсер до вывода `[OK]`, а не только проверяет раскладку."""
    content = Path('scripts/db/db_manager.sh').read_text(encoding='utf-8')

    assert 'run_repo_python scripts/db/sql_syntax.py' in content
    assert 'SQL syntax check failed' in content
