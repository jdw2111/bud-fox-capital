#!/usr/bin/env bash
# =============================================================================
# Bud Fox Capital — Automated Cron Schedule Installer (OVH SYS-3)
# Installs idempotent cron jobs for:
#   1. Nightly AES-256 encrypted PostgreSQL backup -> Cloudflare R2 (03:15 UTC)
#   2. Weekday pre-market FREE data ingestion (EDGAR + FRED + ClinicalTrials) (12:30 UTC / 07:30 ET)
#   3. Weekday Tier-1 deterministic screener (14:00 UTC / 09:00 ET & 17:30 UTC / 12:30 ET)
# =============================================================================
set -euo pipefail

APP_DIR="${1:-/opt/bud-fox-capital}"
LOG_DIR="/var/log/budfox"
sudo mkdir -p "${LOG_DIR}"
sudo chown "${USER}:${USER}" "${LOG_DIR}"

CRON_BLOCK=$(cat <<EOF
# >>> BUD_FOX_CAPITAL_MANAGED_CRONS >>>
15 3 * * * ${APP_DIR}/scripts/backup-r2.sh >> ${LOG_DIR}/backup.log 2>&1
30 12 * * 1-5 cd ${APP_DIR} && docker compose --profile engine run --rm engine ingest-free --edgar-limit 100 --trials-limit 80 >> ${LOG_DIR}/ingest-free.log 2>&1
45 12 * * 1-5 cd ${APP_DIR} && docker compose --profile engine run --rm engine ingest-enrichment --limit 150 >> ${LOG_DIR}/enrichment.log 2>&1
30 21 * * 1-5 cd ${APP_DIR} && docker compose --profile engine run --rm engine ingest-market-free --bars-limit 800 --period 1mo --options-limit 150 >> ${LOG_DIR}/ingest-market.log 2>&1
0 5 * * 0 cd ${APP_DIR} && docker compose --profile engine run --rm engine build-relations >> ${LOG_DIR}/relations.log 2>&1
30 5 * * 0 cd ${APP_DIR} && docker compose --profile engine run --rm engine ingest-sec-financials --limit 700 >> ${LOG_DIR}/sec-financials.log 2>&1
0 6 * * 0 cd ${APP_DIR} && docker compose --profile engine run --rm engine ingest-sec-corpus --limit 150 >> ${LOG_DIR}/sec-corpus.log 2>&1
30 6 * * 0 cd ${APP_DIR} && docker compose --profile engine run --rm engine ingest-13f --quarters 2 >> ${LOG_DIR}/sec-13f.log 2>&1
0 14,17,22 * * 1-5 cd ${APP_DIR} && docker compose --profile engine run --rm engine screen >> ${LOG_DIR}/screen.log 2>&1
30 13 * * 1-5 cd ${APP_DIR} && grep -q '^RESEND_API_KEY=.' .env && docker compose --profile engine run --rm engine send-digest --session "Pre-Market Briefing" >> ${LOG_DIR}/digest.log 2>&1
15 22 * * 1-5 cd ${APP_DIR} && grep -q '^RESEND_API_KEY=.' .env && docker compose --profile engine run --rm engine send-digest --session "Post-Close Recap" >> ${LOG_DIR}/digest.log 2>&1
# <<< BUD_FOX_CAPITAL_MANAGED_CRONS <<<
EOF
)

EXISTING="$(crontab -l 2>/dev/null || true)"
CLEANED="$(printf '%s\n' "${EXISTING}" | sed '/# >>> BUD_FOX_CAPITAL_MANAGED_CRONS >>>/,/# <<< BUD_FOX_CAPITAL_MANAGED_CRONS <<</d')"

{
  printf '%s\n' "${CLEANED}"
  printf '%s\n' "${CRON_BLOCK}"
} | sed '/^$/N;/^\n$/D' | crontab -

echo "Installed Bud Fox Capital managed crons:"
crontab -l | sed -n '/BUD_FOX_CAPITAL_MANAGED_CRONS/,/BUD_FOX_CAPITAL_MANAGED_CRONS/p'
