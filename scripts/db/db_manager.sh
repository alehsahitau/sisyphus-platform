#!/usr/bin/env sh
# usage: sh scripts/db/db_manager.sh setup|init|migrate|cron|cleanup|retention-lag|status|verify-sql
# setup — init + migrate + cron + status; init/migrate берут только новые файлы, cron применяет maintenance по checksum (repeatable); retention-lag — read-only backlog.
# DB_MODE=direct — psql по DATABASE_URL вместо docker compose (release вызывает под advisory lock).

set -eu

# Корень проверяется по маркеру файла: неверная глубина `..` иначе даёт работу
# в пустом каталоге вместо репозитория.
REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
if [ ! -f "$REPO_ROOT/pyproject.toml" ]; then
    echo "[ERROR] не найден корень репозитория от $0: $REPO_ROOT" >&2
    exit 1
fi
cd "$REPO_ROOT" || exit 1

COMPOSE="${COMPOSE:-docker compose}"
DB_SERVICE="${DB_SERVICE:-db}"
DB_MODE="${DB_MODE:-compose}"
PGUSER="${PGUSER:-sisyphus_user}"
PGDATABASE="${PGDATABASE:-sisyphus_dev}"

INIT_GLOB="db/bootstrap/*.sql"
MIGRATION_GLOB="db/migrations/*/*.sql"
CRON_GLOB="db/maintenance/*.sql"

if [ "$DB_MODE" = "direct" ] && [ -z "${DATABASE_URL:-}" ]; then
    echo "[ERROR] DB_MODE=direct требует DATABASE_URL" >&2
    exit 1
fi

psql_run() {
    if [ "$DB_MODE" = "direct" ]; then
        psql "$DATABASE_URL" "$@"
    else
        $COMPOSE exec -T "$DB_SERVICE" psql -U "$PGUSER" -d "$PGDATABASE" "$@"
    fi
}

run_psql_file() {
    sql_file="$1"
    if [ ! -s "$sql_file" ]; then
        echo "[ERROR] SQL file is missing or empty: $sql_file" >&2
        exit 1
    fi
    echo "  -> applying $sql_file"
    psql_run -v ON_ERROR_STOP=1 --single-transaction < "$sql_file"
}

run_psql_cmd() {
    sql_query="$1"
    psql_run -v ON_ERROR_STOP=1 -c "$sql_query"
}

run_cleanup_call() {
    # NULL означает занятый advisory-lock, 0 — «чистить нечего»: оператор должен различать эти исходы.
    retention_function="$1"
    sql_expression="$2"
    printf '  -> %s: ' "$retention_function"
    psql_run -v ON_ERROR_STOP=1 -tA -F ' ' -c "
        WITH started AS MATERIALIZED (SELECT clock_timestamp() AS ts)
        SELECT
            'result=' || COALESCE(($sql_expression)::text, 'lock_busy'),
            'duration_ms=' || (ROUND(EXTRACT(EPOCH FROM (clock_timestamp() - started.ts)) * 1000)::BIGINT)::TEXT
        FROM started;
    "
}

run_repo_python() {
    if [ -n "${VIRTUAL_ENV:-}" ]; then
        venv="$VIRTUAL_ENV"
        if command -v wslpath >/dev/null 2>&1; then
            case "$venv" in
                [A-Za-z]:*) venv="$(wslpath -u "$venv" 2>/dev/null || printf '%s' "$venv")" ;;
            esac
        fi
        if [ -x "$venv/Scripts/python.exe" ]; then
            "$venv/Scripts/python.exe" "$@"
            return
        fi
        if [ -x "$venv/bin/python" ]; then
            "$venv/bin/python" "$@"
            return
        fi
    fi
    if command -v uv >/dev/null 2>&1; then
        uv run python "$@"
    elif command -v uv.exe >/dev/null 2>&1; then
        uv.exe run python "$@"
    elif command -v python3 >/dev/null 2>&1; then
        python3 "$@"
    else
        echo "[ERROR] Для проверки SQL-синтаксиса нужен uv или python3" >&2
        exit 1
    fi
}

ensure_migration_ledger() {
    run_psql_cmd "
        CREATE SCHEMA IF NOT EXISTS app;
        CREATE TABLE IF NOT EXISTS app.schema_migrations (
            path TEXT PRIMARY KEY,
            checksum TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    "
}

ensure_maintenance_ledger() {
    run_psql_cmd "
        CREATE SCHEMA IF NOT EXISTS app;
        CREATE TABLE IF NOT EXISTS app.maintenance_migrations (
            path TEXT PRIMARY KEY,
            checksum TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            applied_count INTEGER NOT NULL DEFAULT 1 CHECK (applied_count > 0)
        );
    "
}

file_checksum() {
    # CRLF и LF считаются одной версией: иначе NTFS-дерево и CI дают разные хэши.
    if command -v sha256sum >/dev/null 2>&1; then
        tr -d '\r' < "$1" | sha256sum | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        tr -d '\r' < "$1" | shasum -a 256 | awk '{print $1}'
    else
        echo "[ERROR] Не найден sha256sum или shasum для checksum миграций" >&2
        exit 1
    fi
}

migration_ledger_snapshot() {
    psql_run -tA -F '|' -c "SELECT path, checksum FROM app.schema_migrations"
}

maintenance_ledger_snapshot() {
    psql_run -tA -F '|' -c "SELECT path, checksum FROM app.maintenance_migrations"
}

recorded_checksum() {
    printf '%s\n' "$1" | awk -F'|' -v path="$2" '$1 == path {print $2; exit}'
}

verify_ledger_files() {
    missing="$(printf '%s\n' "$1" | awk -F'|' 'NF >= 2 {print $1}' | while IFS= read -r path; do
        [ -e "$path" ] || echo "$path"
    done || true)"
    if [ -n "$missing" ]; then
        echo "[ERROR] В ledger есть применённые файлы, которых нет на диске:" >&2
        printf '%s\n' "$missing" >&2
        exit 1
    fi
}

last_migration_path() {
    printf '%s\n' "$1" | awk -F'|' '$1 ~ /^db\/migrations\// {print $1}' | LC_ALL=C sort | tail -n 1
}

apply_tracked_sql_file() {
    sql_file="$1"
    checksum="$2"
    echo "  -> applying $sql_file"
    {
        cat "$sql_file"
        printf "\nINSERT INTO app.schema_migrations (path, checksum) VALUES (:'migration_path', :'migration_checksum');\n"
    } | psql_run -v ON_ERROR_STOP=1 --single-transaction \
        -v migration_path="$sql_file" -v migration_checksum="$checksum"
}

apply_repeatable_sql_file() {
    sql_file="$1"
    checksum="$2"
    echo "  -> applying $sql_file"
    {
        cat "$sql_file"
        printf "\nINSERT INTO app.maintenance_migrations (path, checksum, applied_at, applied_count)
VALUES (:'maintenance_path', :'maintenance_checksum', NOW(), 1)
ON CONFLICT (path) DO UPDATE
SET checksum = EXCLUDED.checksum,
    applied_at = NOW(),
    applied_count = app.maintenance_migrations.applied_count + 1;\n"
    } | psql_run -v ON_ERROR_STOP=1 --single-transaction \
        -v maintenance_path="$sql_file" -v maintenance_checksum="$checksum"
}

list_sql_files() {
    case "$1" in
        "$INIT_GLOB")
            find db/bootstrap -mindepth 1 -maxdepth 1 -type f -name '*.sql' | LC_ALL=C sort
            ;;
        "$MIGRATION_GLOB")
            find db/migrations -mindepth 2 -maxdepth 2 -type f -name '*.sql' | LC_ALL=C sort
            ;;
        "$CRON_GLOB")
            find db/maintenance -mindepth 1 -maxdepth 1 -type f -name '*.sql' | LC_ALL=C sort
            ;;
        *)
            echo "[ERROR] Неизвестный шаблон SQL-файлов: $1" >&2
            return 1
            ;;
    esac
}

apply_glob() {
    pattern="$1"
    tracked="${2:-no}"
    if [ "$tracked" = "yes" ]; then
        ensure_migration_ledger
        if ! snapshot_raw="$(migration_ledger_snapshot)"; then
            echo "[ERROR] Не удалось прочитать app.schema_migrations" >&2
            exit 1
        fi
        snapshot="$(printf '%s' "$snapshot_raw" | tr -d '\r')"
        verify_ledger_files "$snapshot"
        last_migration="$(last_migration_path "$snapshot")"
    fi
    found=0
    applied=0
    skipped=0
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        found=$((found + 1))
        if [ "$tracked" = "yes" ]; then
            checksum="$(file_checksum "$f")"
            recorded="$(recorded_checksum "$snapshot" "$f")"
            if [ -n "$recorded" ]; then
                if [ "$recorded" != "$checksum" ]; then
                    echo "[ERROR] Применённая миграция изменена: $f" >&2
                    echo "[ERROR] Создайте новый файл миграции; правка применённого файла не подхватится." >&2
                    exit 1
                fi
                echo "  [skip] $f (already applied)"
                skipped=$((skipped + 1))
                continue
            fi
            # Новая миграция не может вклиниться перед уже применённой: иначе
            # чистая и существующая БД получат разную историю.
            if [ -n "$last_migration" ] && [ "${f#db/migrations/}" != "$f" ]; then
                first="$(printf '%s\n%s\n' "$f" "$last_migration" | LC_ALL=C sort | head -n 1)"
                if [ "$first" = "$f" ] && [ "$f" != "$last_migration" ]; then
                    echo "[ERROR] Миграция вставлена перед уже применённой: $f < $last_migration" >&2
                    echo "[ERROR] Добавьте новую миграцию с более поздним глобальным префиксом." >&2
                    exit 1
                fi
            fi
            apply_tracked_sql_file "$f" "$checksum"
        else
            run_psql_file "$f"
        fi
        applied=$((applied + 1))
    done <<EOF
$(list_sql_files "$pattern")
EOF
    if [ "$found" -eq 0 ]; then
        echo "[ERROR] No SQL files match: $pattern" >&2
        exit 1
    fi
    if [ "$tracked" = "yes" ]; then
        echo "  applied=$applied skipped=$skipped"
    fi
}

apply_repeatable_glob() {
    pattern="$1"
    ensure_maintenance_ledger
    if ! snapshot_raw="$(maintenance_ledger_snapshot)"; then
        echo "[ERROR] Не удалось прочитать app.maintenance_migrations" >&2
        exit 1
    fi
    snapshot="$(printf '%s' "$snapshot_raw" | tr -d '\r')"
    verify_ledger_files "$snapshot"
    found=0
    applied=0
    skipped=0
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        found=$((found + 1))
        checksum="$(file_checksum "$f")"
        recorded="$(recorded_checksum "$snapshot" "$f")"
        if [ -n "$recorded" ] && [ "$recorded" = "$checksum" ]; then
            echo "  [skip] $f (unchanged)"
            skipped=$((skipped + 1))
            continue
        fi
        if [ -n "$recorded" ]; then
            echo "  [update] $f (checksum changed)"
        fi
        apply_repeatable_sql_file "$f" "$checksum"
        applied=$((applied + 1))
    done <<EOF
$(list_sql_files "$pattern")
EOF
    if [ "$found" -eq 0 ]; then
        echo "[ERROR] No SQL files match: $pattern" >&2
        exit 1
    fi
    echo "  applied=$applied skipped=$skipped"
}

verify_sql() {
    for pattern in "$INIT_GLOB" "$MIGRATION_GLOB" "$CRON_GLOB"; do
        found=0
        while IFS= read -r f; do
            if [ -n "$f" ]; then
                found=1
            fi
        done <<EOF
$(list_sql_files "$pattern")
EOF
        if [ "$found" -eq 0 ]; then
            echo "[ERROR] No SQL files match: $pattern" >&2
            exit 1
        fi
    done
    for stray in db/*.sql db/migrations/*.sql db/bootstrap/*/*.sql db/maintenance/*/*.sql; do
        if [ -e "$stray" ]; then
            echo "[ERROR] SQL file outside managed layout: $stray" >&2
            exit 1
        fi
    done
    if [ -f scripts/db/sql_syntax.py ]; then
        if ! run_repo_python scripts/db/sql_syntax.py; then
            echo "[ERROR] SQL syntax check failed" >&2
            exit 1
        fi
    fi
    count=0
    for pattern in "$INIT_GLOB" "$MIGRATION_GLOB" "$CRON_GLOB"; do
        while IFS= read -r f; do
            [ -n "$f" ] || continue
            if [ ! -s "$f" ]; then
                echo "[ERROR] Missing or empty SQL file: $f" >&2
                exit 1
            fi
            echo "  [OK] $f"
            count=$((count + 1))
        done <<EOF
$(list_sql_files "$pattern")
EOF
    done
    echo "Verified $count SQL files in db/."
}

cmd_init() {
    echo "==> Applying base schemas (db/bootstrap/)..."
    apply_glob "$INIT_GLOB" yes
}

cmd_migrate() {
    echo "==> Applying migrations (db/migrations/<domain>/)..."
    apply_glob "$MIGRATION_GLOB" yes
}

cmd_cron() {
    # Repeatable-миграции: неизменённый файл пропускается по checksum,
    # новый или изменённый применяется и фиксируется в app.maintenance_migrations.
    echo "==> Applying retention functions and pg_cron (db/maintenance/)..."
    apply_repeatable_glob "$CRON_GLOB"
}

cmd_status() {
    # Status можно вызвать до init: ledger'ы создаются идемпотентно.
    ensure_migration_ledger
    ensure_maintenance_ledger
    echo "==> PostgreSQL & LangGraph Persistence Status:"
    run_psql_cmd "
        SELECT
            current_setting('server_version') AS pg_version,
            EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') AS pg_cron_active,
            (SELECT count(*) FROM app.schema_migrations) AS applied_migrations,
            (SELECT count(*) FROM app.maintenance_migrations) AS maintenance_versions,
            (SELECT count(*) FROM app.runs) AS runs,
            (SELECT count(*) FROM app.conversations) AS conversations,
            (SELECT count(*) FROM app.proposals WHERE status = 'pending') AS pending_proposals,
            (SELECT count(DISTINCT thread_id) FROM langgraph.checkpoints) AS graph_threads;
    "
}

cmd_retention_lag() {
    # Read-only: не берёт advisory-lock и не удаляет строки.
    run_psql_cmd "
        SELECT zone, eligible_count, oldest_eligible_at, lag_seconds
        FROM maintenance.retention_lag()
        ORDER BY zone;
    "
}

ACTION="${1:-setup}"

case "$ACTION" in
    verify-sql)
        verify_sql
        ;;
    init)
        cmd_init
        ;;
    migrate)
        cmd_migrate
        ;;
    cron)
        cmd_cron
        ;;
    setup)
        verify_sql
        cmd_init
        cmd_migrate
        cmd_cron
        cmd_status
        ;;
    cleanup)
        echo "==> Running retention cycle (history + run journal + sessions + memory)..."
        run_cleanup_call purge_terminal_run_events "maintenance.purge_terminal_run_events(INTERVAL '30 days', 5000)"
        run_cleanup_call purge_run_messages "maintenance.purge_run_messages(INTERVAL '1 day', 5000)"
        run_cleanup_call purge_inactive_conversations "maintenance.purge_inactive_conversations(INTERVAL '6 months', 500)"
        run_cleanup_call purge_soft_deleted_conversations "maintenance.purge_soft_deleted_conversations(INTERVAL '7 days', 500)"
        run_cleanup_call purge_expired_sessions "maintenance.purge_expired_sessions(INTERVAL '1 day', 5000)"
        run_cleanup_call purge_expired_password_reset_tokens "maintenance.purge_expired_password_reset_tokens(INTERVAL '1 day', 5000)"
        run_cleanup_call purge_expired_memories "maintenance.purge_expired_memories(INTERVAL '30 days', INTERVAL '180 days', 5000)"
        # Единственный источник интервала checkpoint — pg_cron в
        # maintenance/030_versions_checkpoints.sql (6 months); ручной прогон
        # повторяет расписание и не удаляет данные раньше него.
        run_cleanup_call purge_old_checkpoints "maintenance.purge_old_checkpoints(INTERVAL '6 months', 2000)"
        run_cleanup_call purge_orphan_checkpoint_rows "maintenance.purge_orphan_checkpoint_rows(5000)"
        run_cleanup_call purge_terminal_runs "maintenance.purge_terminal_runs(INTERVAL '180 days', 500)"
        run_cleanup_call purge_mcp_call_events "maintenance.purge_mcp_call_events(INTERVAL '90 days', 5000)"
        run_cleanup_call purge_memory_events "maintenance.purge_memory_events(INTERVAL '180 days', 5000)"
        run_cleanup_call purge_deleted_conversations "maintenance.purge_deleted_conversations(INTERVAL '30 days', 5000)"
        run_cleanup_call purge_revoked_api_tokens "maintenance.purge_revoked_api_tokens(INTERVAL '30 days', 5000)"
        run_cleanup_call purge_expired_notifications "maintenance.purge_expired_notifications(INTERVAL '30 days', 5000)"
        ;;
    retention-lag)
        cmd_retention_lag
        ;;
    status)
        cmd_status
        ;;
    *)
        echo "Usage: $0 {setup|init|migrate|cron|cleanup|retention-lag|status|verify-sql}" >&2
        exit 1
        ;;
esac
