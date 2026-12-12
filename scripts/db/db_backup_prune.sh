#!/usr/bin/env sh
# Удаляет устаревшие sisyphus_*.dump и парные .sha256 старше срока хранения.
# Каталог — BACKUP_DIR (backups/), срок — SISYPHUS_BACKUP_RETENTION_DAYS (30 дней, 0 — не удалять).
# Файлы вне BACKUP_DIR и с другим именем не затрагиваются.
set -eu

OUT_DIR="${BACKUP_DIR:-backups}"
RETENTION_DAYS="${SISYPHUS_BACKUP_RETENTION_DAYS:-30}"

case "$RETENTION_DAYS" in
    ''|*[!0-9]*)
        echo "[ERROR] SISYPHUS_BACKUP_RETENTION_DAYS: ожидается целое число дней, получено '$RETENTION_DAYS'" >&2
        exit 1
        ;;
esac

if [ "$RETENTION_DAYS" -eq 0 ]; then
    echo "prune: retention отключён (SISYPHUS_BACKUP_RETENTION_DAYS=0)"
    exit 0
fi

if [ ! -d "$OUT_DIR" ]; then
    echo "prune: каталог $OUT_DIR не найден, удалять нечего"
    exit 0
fi

DELETED=0
for FILE in "$OUT_DIR"/sisyphus_*.dump "$OUT_DIR"/sisyphus_*.dump.sha256; do
    [ -f "$FILE" ] || continue
    [ -n "$(find "$FILE" -maxdepth 0 -mtime "+$RETENTION_DAYS" -print)" ] || continue
    rm -f -- "$FILE"
    DELETED=$((DELETED + 1))
done
echo "prune: удалено файлов: $DELETED (retention $RETENTION_DAYS дн.)"
