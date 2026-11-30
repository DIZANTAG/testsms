#!/usr/bin/env bash
# Ежедневный бэкап базы. Добавить в crontab root:
#   15 3 * * * /opt/smshub/deploy/backup.sh
set -euo pipefail

APP_DIR="/opt/smshub"
BACKUP_DIR="/var/backups/smshub"
KEEP_DAYS=14

mkdir -p "$BACKUP_DIR"
STAMP="$(date +%F_%H%M)"

# .backup — корректный снимок даже при активной записи
sqlite3 "$APP_DIR/data/panel.db" ".backup '$BACKUP_DIR/panel-$STAMP.db'"
gzip -f "$BACKUP_DIR/panel-$STAMP.db"

find "$BACKUP_DIR" -name 'panel-*.db.gz' -mtime +"$KEEP_DAYS" -delete

echo "бэкап готов: $BACKUP_DIR/panel-$STAMP.db.gz"
