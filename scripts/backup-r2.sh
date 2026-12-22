#!/usr/bin/env bash
# =============================================================================
# Bud Fox Capital — Encrypted Nightly PostgreSQL Backup to Cloudflare R2
# Add to crontab (03:15 UTC daily):
#   15 3 * * * /opt/bud-fox-capital/scripts/backup-r2.sh >> /var/log/bfc-backup.log 2>&1
# =============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set -a
source "${APP_DIR}/.env"
set +a

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOCAL_DIR="/var/backups/budfox"
DUMP_FILE="${LOCAL_DIR}/budfox_${STAMP}.dump.gz.enc"
mkdir -p "${LOCAL_DIR}"

echo "[$(date -u +%FT%TZ)] Starting encrypted pg_dump -> ${DUMP_FILE}"

docker exec bfc-postgres \
  pg_dump -U "${POSTGRES_USER:-budfox}" -d "${POSTGRES_DB:-budfox}" -Fc --no-owner --no-acl \
  | gzip -6 \
  | openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass env:BACKUP_ENCRYPTION_KEY \
  > "${DUMP_FILE}"

chmod 600 "${DUMP_FILE}"
SIZE_MB=$(du -m "${DUMP_FILE}" | cut -f1)
echo "[$(date -u +%FT%TZ)] Local encrypted dump created (${SIZE_MB} MB)"

# Upload to Cloudflare R2 (or any S3-compatible bucket) via rclone env vars
if [[ -n "${R2_ACCESS_KEY_ID:-}" && -n "${R2_SECRET_ACCESS_KEY:-}" && -n "${R2_ENDPOINT:-}" ]]; then
  RCLONE_CONFIG_R2_TYPE=s3 \
  RCLONE_CONFIG_R2_PROVIDER=Cloudflare \
  RCLONE_CONFIG_R2_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID}" \
  RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY}" \
  RCLONE_CONFIG_R2_ENDPOINT="${R2_ENDPOINT}" \
  rclone copyto "${DUMP_FILE}" "r2:${R2_BUCKET}/postgres/budfox_${STAMP}.dump.gz.enc"
  echo "[$(date -u +%FT%TZ)] Uploaded to r2:${R2_BUCKET}/postgres/budfox_${STAMP}.dump.gz.enc"
else
  echo "[$(date -u +%FT%TZ)] R2 credentials not set; keeping local backup only."
fi

# Prune local backups older than BACKUP_RETENTION_DAYS
find "${LOCAL_DIR}" -name 'budfox_*.dump.gz.enc' -mtime +"${BACKUP_RETENTION_DAYS:-30}" -delete
echo "[$(date -u +%FT%TZ)] Backup finished cleanly."
