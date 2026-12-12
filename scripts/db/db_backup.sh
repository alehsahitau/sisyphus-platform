#!/usr/bin/env sh
# Резервная копия PostgreSQL (custom-format + checksum); DSN не печатается.
# Источник — BACKUP_DATABASE_URL либо DATABASE_URL, каталог — BACKUP_DIR.
# Дамп содержит PII: файл и checksum создаются с правами только владельца.
set -eu
umask 077

DB_MODE="${DB_MODE:-compose}"
COMPOSE="${COMPOSE:-docker compose}"
DB_SERVICE="${DB_SERVICE:-db}"
PGUSER="${PGUSER:-sisyphus_user}"
PGDATABASE="${PGDATABASE:-sisyphus_dev}"
DSN="${BACKUP_DATABASE_URL:-${DATABASE_URL:-}}"
if [ "$DB_MODE" = "direct" ] && [ -z "$DSN" ]; then
    echo "[ERROR] DB_MODE=direct требует BACKUP_DATABASE_URL или DATABASE_URL" >&2
    exit 1
fi

# Клиент другой мажорной версии (например, WSL PG18 против сервера PG16)
# ломает restore на `transaction_timeout`. Контейнер с клиентом той же версии
# даёт pg_dump/pg_restore без предупреждений.
DOCKER_BIN="${DOCKER:-}"
if [ "$DB_MODE" = "direct" ] && [ -n "${PG_CLIENT_CONTAINER:-}" ] && [ -z "$DOCKER_BIN" ]; then
    if command -v docker.exe >/dev/null 2>&1; then
        DOCKER_BIN=docker.exe
    elif command -v docker >/dev/null 2>&1; then
        DOCKER_BIN=docker
    else
        echo "[ERROR] PG_CLIENT_CONTAINER задан, но docker/docker.exe не найден" >&2
        exit 1
    fi
fi

OUT_DIR="${BACKUP_DIR:-backups}"
RETENTION_DAYS="${SISYPHUS_BACKUP_RETENTION_DAYS:-30}"
case "$RETENTION_DAYS" in
    ''|*[!0-9]*)
        echo "[ERROR] SISYPHUS_BACKUP_RETENTION_DAYS: ожидается целое число дней, получено '$RETENTION_DAYS'" >&2
        exit 1
        ;;
esac
mkdir -p "$OUT_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
FILE="$OUT_DIR/sisyphus_${STAMP}.dump"

if [ "$DB_MODE" = "direct" ]; then
    if [ -n "${PG_CLIENT_CONTAINER:-}" ]; then
        "$DOCKER_BIN" exec "$PG_CLIENT_CONTAINER" pg_dump "$DSN" \
            --format=custom --no-owner --no-privileges > "$FILE"
    else
        pg_dump "$DSN" --format=custom --no-owner --no-privileges > "$FILE"
    fi
else
    $COMPOSE exec -T "$DB_SERVICE" pg_dump -U "$PGUSER" -d "$PGDATABASE" \
        --format=custom --no-owner --no-privileges > "$FILE"
fi
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$FILE" > "$FILE.sha256"
else
    shasum -a 256 "$FILE" > "$FILE.sha256"
fi

echo "backup: $FILE"
echo "checksum: $FILE.sha256"

if [ "$RETENTION_DAYS" != "0" ]; then
    SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
    BACKUP_DIR="$OUT_DIR" SISYPHUS_BACKUP_RETENTION_DAYS="$RETENTION_DAYS" \
        sh "$SCRIPT_DIR/db_backup_prune.sh"
fi
