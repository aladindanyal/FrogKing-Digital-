#!/usr/bin/env bash
# Automated PostgreSQL Backup Script with 14-day retention rotation.
# Usage (cron daily at 03:00):
#   0 3 * * * /path/to/frogking-ai-shop-bot/scripts/backup_db.sh >> /var/log/shop_db_backup.log 2>&1

set -euo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${PROJECT_DIR}/backups"
TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"

mkdir -p -m 700 "${BACKUP_DIR}"

# Safely extract only needed keys from .env without executing shell code (no `source`/`eval`)
_read_env_key() {
    local key="$1"
    local env_file="${PROJECT_DIR}/.env"
    [ -f "${env_file}" ] || return 0
    local value=""
    while IFS= read -r raw_line || [ -n "${raw_line}" ]; do
        raw_line="${raw_line%$'\r'}"
        case "${raw_line}" in
            ''|'#'*) continue ;;
        esac
        if [[ "${raw_line}" == "${key}="* ]]; then
            value="${raw_line#*=}"
        fi
    done < "${env_file}"
    if [[ "${value}" == \"*\" && "${value}" == *\" ]]; then
        value="${value#\"}"
        value="${value%\"}"
    elif [[ "${value}" == \'*\' && "${value}" == *\' ]]; then
        value="${value#\'}"
        value="${value%\'}"
    fi
    printf '%s' "${value}"
}

ENV_PG_USER="$(_read_env_key POSTGRES_USER)"
ENV_PG_DB="$(_read_env_key POSTGRES_DB)"
ENV_DB_CONTAINER="$(_read_env_key DB_CONTAINER_NAME)"
ENV_RETENTION="$(_read_env_key BACKUP_RETENTION_DAYS)"

RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-${ENV_RETENTION:-14}}"
DB_CONTAINER="${DB_CONTAINER_NAME:-${ENV_DB_CONTAINER:-frogking-ai-shop-bot-db-1}}"
PG_USER="${POSTGRES_USER:-${ENV_PG_USER:-shop_user}}"
PG_DB="${POSTGRES_DB:-${ENV_PG_DB:-shop_db}}"
OUT_FILE="${BACKUP_DIR}/${PG_DB}_${TIMESTAMP}.dump"

echo "[$(date -u)] Starting PostgreSQL backup -> ${OUT_FILE}"
docker exec "${DB_CONTAINER}" pg_dump -U "${PG_USER}" -d "${PG_DB}" -Fc > "${OUT_FILE}"
chmod 600 "${OUT_FILE}"

# Verify non-empty backup
if [ ! -s "${OUT_FILE}" ]; then
    echo "[$(date -u)] ERROR: Backup file is empty! Removing ${OUT_FILE}"
    rm -f "${OUT_FILE}"
    exit 1
fi

# Prune backups older than RETENTION_DAYS
find "${BACKUP_DIR}" -name "${PG_DB}_*.dump" -type f -mtime +"${RETENTION_DAYS}" -delete

echo "[$(date -u)] Backup completed successfully ($(du -h "${OUT_FILE}" | cut -f1))."
