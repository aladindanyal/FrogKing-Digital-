#!/usr/bin/env bash
# Automated PostgreSQL Backup Script with 14-day retention rotation.
# Usage (cron daily at 03:00):
#   0 3 * * * /path/to/frogking-ai-shop-bot/scripts/backup_db.sh >> /var/log/shop_db_backup.log 2>&1

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${PROJECT_DIR}/backups"
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"

mkdir -p "${BACKUP_DIR}"

# Load POSTGRES_USER and POSTGRES_DB from .env
if [ -f "${PROJECT_DIR}/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    source "${PROJECT_DIR}/.env"
    set +a
fi

DB_CONTAINER="${DB_CONTAINER_NAME:-frogking-ai-shop-bot-db-1}"
PG_USER="${POSTGRES_USER:-shop_user}"
PG_DB="${POSTGRES_DB:-shop_db}"
OUT_FILE="${BACKUP_DIR}/${PG_DB}_${TIMESTAMP}.dump"

echo "[$(date -u)] Starting PostgreSQL backup -> ${OUT_FILE}"
docker exec "${DB_CONTAINER}" pg_dump -U "${PG_USER}" -d "${PG_DB}" -Fc > "${OUT_FILE}"

# Verify non-empty backup
if [ ! -s "${OUT_FILE}" ]; then
    echo "[$(date -u)] ERROR: Backup file is empty! Removing ${OUT_FILE}"
    rm -f "${OUT_FILE}"
    exit 1
fi

# Prune backups older than RETENTION_DAYS
find "${BACKUP_DIR}" -name "${PG_DB}_*.dump" -type f -mtime +"${RETENTION_DAYS}" -delete

echo "[$(date -u)] Backup completed successfully ($(du -h "${OUT_FILE}" | cut -f1))."
