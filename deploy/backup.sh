#!/usr/bin/env bash
# Nightly consistent backup of the YarisOBD SQLite database (keeps the newest 14).
# Uses `sqlite3 .backup`, which is safe while the API is running (WAL mode).
#
# Cron example (as user yarisobd):   17 3 * * * /opt/yaris-obd-mcp/deploy/backup.sh
set -euo pipefail

DB_PATH="${YARIS_DB_PATH:-/opt/yaris-obd-mcp/data/yaris_obd.db}"
BACKUP_DIR="${YARIS_BACKUP_DIR:-/opt/yaris-obd-mcp/backups}"
KEEP="${YARIS_BACKUP_KEEP:-14}"

if [[ ! -f "$DB_PATH" ]]; then
  echo "backup: database not found: $DB_PATH" >&2
  exit 1
fi
command -v sqlite3 >/dev/null || { echo "backup: sqlite3 not installed" >&2; exit 1; }

umask 077
mkdir -p "$BACKUP_DIR"

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
target="$BACKUP_DIR/yaris_obd-$stamp.db"
tmp="$target.partial"

sqlite3 "$DB_PATH" ".timeout 10000" ".backup '$tmp'"
check="$(sqlite3 "$tmp" 'PRAGMA integrity_check;')"
if [[ "$check" != "ok" ]]; then
  rm -f "$tmp"
  echo "backup: integrity_check failed: $check" >&2
  exit 1
fi
mv "$tmp" "$target"
gzip -f "$target"

# Rotation: keep the newest $KEEP compressed backups.
ls -1t "$BACKUP_DIR"/yaris_obd-*.db.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f --
echo "backup: wrote $target.gz (kept newest $KEEP)"
