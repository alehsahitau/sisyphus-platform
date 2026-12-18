"""Проверка inventory SQL-файлов без зависимости от POSIX `sh`.

Раскладка `db/` семантическая: `bootstrap/` создаёт базовые схемы,
`migrations/<домен>/<порядок>_*.sql` применяются по числовым префиксам,
`maintenance/` содержит retention и pg_cron. `db_manager.sh` больше не хранит
ручной список файлов, поэтому тест проверяет саму раскладку.
"""

from __future__ import annotations

import re
from pathlib import Path

_SCRIPT = Path('scripts/db/db_manager.sh')
_DB = Path('db')
_MANAGED_PATTERNS = (
    'bootstrap/*.sql',
    'migrations/[0-9][0-9][0-9]_*/*.sql',
    'maintenance/*.sql',
)
_PREFIX = re.compile(r'^(\d{3})_')


def _matches_managed_layout(relative: str) -> bool:
    return (
        re.fullmatch(r'bootstrap/[^/]+\.sql', relative) is not None
        or re.fullmatch(r'migrations/\d{3}_[^/]+/\d{3}_[^/]+\.sql', relative) is not None
        or re.fullmatch(r'maintenance/[^/]+\.sql', relative) is not None
    )


def test_db_manager_exposes_expected_commands() -> None:
    """Скрипт поддерживает полный цикл и не хранит ручной список файлов."""
    content = _SCRIPT.read_text(encoding='utf-8')
    for cmd in ('setup', 'init', 'migrate', 'cron', 'cleanup', 'status', 'verify-sql'):
        assert f'{cmd})' in content
    assert 'MIGRATION_GLOB' in content
    assert 'db/migrations/add_' not in content


def test_db_manager_cleanup_covers_all_retention_functions() -> None:
    """Ручной cleanup повторяет полный набор retention-функций, а не подмножество."""
    content = _SCRIPT.read_text(encoding='utf-8')

    for function in (
        'purge_soft_deleted_conversations',
        'purge_expired_password_reset_tokens',
        'purge_expired_notifications',
        'purge_revoked_api_tokens',
        'purge_run_messages',
    ):
        assert function in content, f'{function} не вызывается из db-cleanup'
    # Интервал checkpoint задаёт pg_cron; ручной прогон повторяет 6 месяцев,
    # а не удаляет данные раньше расписания.
    assert "purge_old_checkpoints(INTERVAL '6 months'" in content


def test_pg_cron_unschedules_every_registered_job() -> None:
    """Повторный release не плодит дубли: каждое имя есть и в unschedule, и в schedule."""
    retention = (_DB / 'maintenance' / '010_retention.sql').read_text(encoding='utf-8')
    job = 'purge-soft-deleted-conversations-7d'
    unschedule_block, _, schedule_block = retention.partition('PERFORM cron.schedule(')

    assert job in unschedule_block, 'job не снимается перед повторной регистрацией'
    assert job in schedule_block


def test_backup_and_restore_write_private_files() -> None:
    """Дампы и восстановленные файлы не читаются чужими: umask 077."""
    for name in ('db_backup.sh', 'db_restore.sh'):
        content = (Path('scripts') / 'db' / name).read_text(encoding='utf-8')
        assert re.search(r'^umask 077$', content, re.MULTILINE), f'{name}: нет umask 077'


def test_db_manager_lists_sql_files_without_word_splitting() -> None:
    """Обход SQL-файлов безопасен к пробелам: find + `IFS= read -r`, без `$pattern`."""
    content = _SCRIPT.read_text(encoding='utf-8')

    assert 'list_sql_files()' in content
    assert 'while IFS= read -r f; do' in content
    assert 'for f in $pattern' not in content


def test_db_manager_tracks_applied_migrations() -> None:
    """Bootstrap и миграции пропускаются по checksum; maintenance применяется повторно."""
    content = _SCRIPT.read_text(encoding='utf-8')

    assert 'app.schema_migrations' in content
    assert 'file_checksum' in content
    assert 'Применённая миграция изменена' in content
    assert 'verify_ledger_files' in content
    assert 'last_migration_path' in content
    assert 'Миграция вставлена перед уже применённой' in content
    assert 'apply_glob "$INIT_GLOB" yes' in content
    assert 'apply_glob "$MIGRATION_GLOB" yes' in content
    assert 'apply_glob "$CRON_GLOB" no' in content


def test_every_sql_file_is_in_managed_layout() -> None:
    """Каждый SQL-файл `db/` попадает ровно в один управляемый шаблон."""
    actual = {path.relative_to(_DB).as_posix() for path in _DB.rglob('*.sql')}
    matched: set[str] = set()
    for pattern in _MANAGED_PATTERNS:
        matched.update(path.relative_to(_DB).as_posix() for path in _DB.glob(pattern))
    assert actual == matched, (
        f'SQL inventory расходится: only-files={sorted(actual - matched)}, only-pattern={sorted(matched - actual)}'
    )
    assert all(_matches_managed_layout(item) for item in actual)


def test_sql_files_are_not_empty() -> None:
    """Пустой файл не должен молча пропускаться при `db-setup`."""
    empty = [path for path in _DB.rglob('*.sql') if path.stat().st_size == 0]
    assert not empty, f'пустые SQL-файлы: {empty}'


def test_migration_order_is_numeric_and_unique() -> None:
    """Порядок применения задают числовые префиксы, а не порядок в списке."""
    domains = sorted(path for path in (_DB / 'migrations').iterdir() if path.is_dir())
    assert domains, 'нет каталогов миграций'
    domain_prefixes = [_PREFIX.match(path.name) for path in domains]
    assert all(match is not None for match in domain_prefixes)
    numbers = [int(match.group(1)) for match in domain_prefixes if match is not None]
    assert numbers == sorted(numbers), 'каталоги миграций должны быть отсортированы по префиксу'
    assert len(set(numbers)) == len(numbers), 'префиксы каталогов миграций должны быть уникальны'
    for domain in domains:
        files = sorted(domain.glob('*.sql'))
        assert files, f'пустой домен миграций: {domain}'
        prefixes = [_PREFIX.match(path.name) for path in files]
        assert all(match is not None for match in prefixes)
        file_numbers = [int(match.group(1)) for match in prefixes if match is not None]
        assert len(set(file_numbers)) == len(file_numbers), f'дубли префиксов в {domain}'


def test_dollar_quoting_is_balanced() -> None:
    """Незакрытый `$$` ломает применение файла: ловим офлайн, до живой БД."""
    broken = [path for path in _DB.rglob('*.sql') if path.read_text(encoding='utf-8').count('$$') % 2]
    assert not broken, f'незакрытый dollar-quoting: {broken}'


def test_function_files_declare_search_path() -> None:
    """Функции фиксируют `search_path`, иначе поведение зависит от роли подключения."""
    without = [
        path
        for path in _DB.rglob('*.sql')
        if 'CREATE OR REPLACE FUNCTION' in path.read_text(encoding='utf-8')
        and 'SET search_path' not in path.read_text(encoding='utf-8')
    ]
    assert not without, f'функции без SET search_path: {without}'
