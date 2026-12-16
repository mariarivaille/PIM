#!/bin/sh
# Восстановление базы из копии: pim-restore /var/backups/pim/pim-2026-12-16.db  (или .db.gz из Telegram).
# Останавливает бота, откладывает текущую базу рядом (pim.db.before-restore-<время>), проверяет копию
# (PRAGMA integrity_check), кладёт её на место и запускает бота. Ставится в /usr/local/bin/pim-restore, запуск — sudo.
# Для проверки без остановки бота: DB=/tmp/drill/pim.db SERVICE= pim-restore <копия>
set -e
umask 077
SRC=$1
DB=${DB:-/opt/pim/app/pim.db}
SERVICE=${SERVICE-pim}
OWNER=${OWNER:-pim}

[ -f "$SRC" ] || { echo "нет файла: $SRC" >&2; exit 1; }
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
case "$SRC" in
  *.gz) gzip -dc "$SRC" > "$TMP" ;;
  *) cp "$SRC" "$TMP" ;;
esac
CHECK=$(sqlite3 "$TMP" "PRAGMA integrity_check;" 2>&1 || true)
[ "$CHECK" = "ok" ] || { echo "копия повреждена: $CHECK" >&2; exit 1; }
echo "копия цела: $(sqlite3 "$TMP" "SELECT (SELECT COUNT(*) FROM users) || ' польз., ' ||
  (SELECT COUNT(*) FROM tasks WHERE status = 'open') || ' открытых дел, ' ||
  (SELECT COUNT(*) FROM events WHERE cancelled = 0) || ' событий, ' ||
  (SELECT COUNT(*) FROM memories) || ' фактов'")"

[ -n "$SERVICE" ] && systemctl stop "$SERVICE"
mkdir -p "$(dirname "$DB")"
if [ -f "$DB" ]; then
  KEEP="$DB.before-restore-$(date +%Y%m%d-%H%M%S)"
  mv "$DB" "$KEEP"
  echo "прежняя база: $KEEP"
fi
rm -f "$DB-wal" "$DB-shm"  # журнал прежней базы к копии не относится
install -m 600 "$TMP" "$DB"
id "$OWNER" >/dev/null 2>&1 && chown "$OWNER:$OWNER" "$DB"
[ -n "$SERVICE" ] && systemctl start "$SERVICE" && echo "бот запущен на восстановленной базе"
echo "готово: $DB"
