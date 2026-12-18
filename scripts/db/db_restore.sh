#!/usr/bin/env sh
# usage: DB_MODE=direct RESTORE_DATABASE_URL=postgresql://... SISYPHUS_RESTORE_CONFIRM=YES \
#   sh scripts/db/db_restore.sh backups/sisyphus_....dump
# Восстановление деструктивно: требует явного подтверждения.

# DB_MODE=direct — pg_restore в RESTORE_DATABASE_URL (restore drill в отдельную БД);
# DB_MODE=compose — pg_restore в контейнере в PGDATABASE с --clean --if-exists (перезапись стенда).
# После direct-restore обязателен replay удалений из внешнего реестра, иначе БД не принята.

# SISYPHUS_SKIP_DELETION_REPLAY=1 отключает replay осознанно (проверка копии без приёмки).
# Без парного <dump>.sha256 restore отменяется; SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1
# разрешает восстановление без проверки целостности явным opt-in.
set -eu
umask 077

# Корень проверяется по маркеру файла: неверная глубина `..` иначе даёт работу
# в пустом каталоге вместо репозитория.
REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
if [ ! -f "$REPO_ROOT/pyproject.toml" ]; then
    echo "[ERROR] не найден корень репозитория от $0: $REPO_ROOT" >&2
    exit 1
fi
LEDGER_DIR="${SISYPHUS_DELETION_LEDGER_DIR:-$REPO_ROOT/deletions}"
LEDGER_FILE="$LEDGER_DIR/deletions.jsonl"

DUMP="${1:-}"
if [ -z "$DUMP" ] || [ ! -f "$DUMP" ]; then
    echo "Usage: RESTORE_DATABASE_URL=... SISYPHUS_RESTORE_CONFIRM=YES $0 <dump>" >&2
    exit 1
fi

DB_MODE="${DB_MODE:-compose}"
COMPOSE="${COMPOSE:-docker compose}"
DB_SERVICE="${DB_SERVICE:-db}"
PGUSER="${PGUSER:-sisyphus_user}"
PGDATABASE="${PGDATABASE:-sisyphus_dev}"
TARGET="${RESTORE_DATABASE_URL:-}"
if [ -n "$TARGET" ] && [ "$DB_MODE" != "direct" ]; then
    echo "[ERROR] RESTORE_DATABASE_URL задан, но DB_MODE=$DB_MODE: compose-режим пишет в БД стенда. Для отдельной БД задайте DB_MODE=direct" >&2
    exit 1
fi
if [ "$DB_MODE" = "direct" ] && [ -z "$TARGET" ]; then
    echo "[ERROR] DB_MODE=direct требует RESTORE_DATABASE_URL" >&2
    exit 1
fi
if [ "${SISYPHUS_RESTORE_CONFIRM:-}" != "YES" ]; then
    echo "[ERROR] Восстановление перезаписывает объекты. Установите SISYPHUS_RESTORE_CONFIRM=YES" >&2
    exit 1
fi

# См. db_backup.sh: контейнер с клиентом той же мажорной версии, что сервер.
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

CHECKSUM_FILE="$DUMP.sha256"
if [ -f "$CHECKSUM_FILE" ]; then
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum -c "$CHECKSUM_FILE"
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 -c "$CHECKSUM_FILE"
    else
        echo "[ERROR] checksum есть, но не найден sha256sum/shasum: $CHECKSUM_FILE" >&2
        exit 1
    fi
elif [ "${SISYPHUS_ALLOW_UNVERIFIED_RESTORE:-}" = "1" ]; then
    echo "[WARN] checksum не найден: $CHECKSUM_FILE; восстановление без проверки (SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1)" >&2
else
    echo "[ERROR] checksum не найден: $CHECKSUM_FILE; восстановление отменено. Установите SISYPHUS_ALLOW_UNVERIFIED_RESTORE=1 для явного пропуска" >&2
    exit 1
fi

if [ "$DB_MODE" = "direct" ]; then
    if [ -n "${PG_CLIENT_CONTAINER:-}" ]; then
        "$DOCKER_BIN" exec -i "$PG_CLIENT_CONTAINER" pg_restore -d "$TARGET" \
            --clean --if-exists --no-owner --no-privileges < "$DUMP"
    else
        pg_restore -d "$TARGET" --clean --if-exists --no-owner --no-privileges "$DUMP"
    fi
    if [ "${SISYPHUS_SKIP_DELETION_REPLAY:-}" = "1" ]; then
        echo "[WARN] replay удалений пропущен (SISYPHUS_SKIP_DELETION_REPLAY=1): удалённые аккаунты могли вернуться из копии" >&2
    elif [ -f "$LEDGER_FILE" ]; then
        echo "restore: replay удалений из $LEDGER_FILE"
        # WSL-дистрибутив на Windows часто без `uv`: там доступен `uv.exe`
        # через interop, а явный UV позволяет указать свой launcher.
        if [ -n "${UV:-}" ]; then
            REPLAY_UV="$UV"
        elif command -v uv >/dev/null 2>&1; then
            REPLAY_UV="uv"
        elif command -v uv.exe >/dev/null 2>&1; then
            REPLAY_UV="uv.exe"
        else
            echo "[ERROR] не найден uv/uv.exe для replay удалений; задайте UV=..." >&2
            exit 1
        fi
        if ! ( cd "$REPO_ROOT" && SISYPHUS_DELETION_LEDGER_DIR="$LEDGER_DIR" $REPLAY_UV run python scripts/db/replay_deletions.py --dsn "$TARGET" --ledger-dir "$LEDGER_DIR" ); then
            echo "[ERROR] replay удалений не выполнен: восстановленная БД не принята, PII могла вернуться из копии" >&2
            exit 1
        fi
    else
        echo "[WARN] реестр удалений не найден: $LEDGER_FILE; удалённые аккаунты могли вернуться из копии" >&2
    fi
else
    $COMPOSE exec -T "$DB_SERVICE" pg_restore -U "$PGUSER" -d "$PGDATABASE" \
        --clean --if-exists --no-owner --no-privileges < "$DUMP"
    echo "[WARN] compose-режим: replay удалений автоматически не выполняется." >&2
    echo "        После проверки выполните: REPLAY_DELETIONS_DATABASE_URL=... uv run python scripts/db/replay_deletions.py" >&2
    if [ "${SISYPHUS_SKIP_DELETION_REPLAY:-}" != "1" ] && [ -f "$LEDGER_FILE" ]; then
        echo "[WARN] найден реестр удалений: $LEDGER_FILE — без replay удалённые аккаунты останутся в БД стенда" >&2
    fi
fi
echo "restore: $DUMP"
