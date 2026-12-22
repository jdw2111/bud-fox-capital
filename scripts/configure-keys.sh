#!/usr/bin/env bash
# =============================================================================
# Bud Fox Capital — Interactive API Key Configuration Helper
# Run on SYS-3 to safely populate .env without putting keys in shell history:
#   /opt/bud-fox-capital/scripts/configure-keys.sh
# =============================================================================
set -euo pipefail

ENV_FILE="/opt/bud-fox-capital/.env"
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "ERROR: ${ENV_FILE} not found." >&2
  exit 1
fi

set_key() {
  local key="$1"
  local prompt="$2"
  local val=""
  read -r -s -p "${prompt} (leave blank to skip): " val
  echo ""
  if [[ -n "${val}" ]]; then
    if grep -q "^${key}=" "${ENV_FILE}"; then
      sed -i "s|^${key}=.*|${key}=${val}|" "${ENV_FILE}"
    else
      echo "${key}=${val}" >> "${ENV_FILE}"
    fi
    echo "  -> Updated ${key}"
  fi
}

echo "=== Bud Fox Capital — Secure API Key Setup (${ENV_FILE}) ==="
set_key "OPENROUTER_API_KEY"     "OpenRouter API key (recommended — DeepSeek V3.2 / V4 Pro)"
set_key "GOOGLE_CLIENT_ID"       "Google OAuth Client ID (for budfox.capital invite-only login)"
set_key "GOOGLE_CLIENT_SECRET"   "Google OAuth Client Secret"
set_key "BFC_ADMIN_EMAIL"        "Admin Google email to bootstrap the invite-only allowlist"
set_key "ANTHROPIC_API_KEY"      "Anthropic API key (optional direct reasoning fallback)"
set_key "GEMINI_API_KEY"         "Gemini API key (fast desks)"
set_key "OPENAI_API_KEY"         "OpenAI API key (fallback)"
set_key "FRED_API_KEY"           "FRED API key (FREE — macro & IG/HY credit OAS)"
set_key "FMP_API_KEY"            "FMP Ultimate API key (index constituents, fundamentals, transcripts)"
set_key "MASSIVE_API_KEY"        "Massive / Polygon.io API key (equities bars)"
set_key "UNUSUAL_WHALES_API_KEY" "Unusual Whales API key (options flow & dark pool)"
set_key "ORTEX_API_KEY"          "ORTEX API key (short interest & borrow cost)"
set_key "TIINGO_API_KEY"         "Tiingo API key (news & EOD)"
set_key "TELEGRAM_BOT_TOKEN"     "Telegram BotFather token (Approve/Reject gate)"
set_key "R2_ENDPOINT"            "Cloudflare R2 endpoint URL"
set_key "R2_ACCESS_KEY_ID"       "Cloudflare R2 Access Key ID"
set_key "R2_SECRET_ACCESS_KEY"   "Cloudflare R2 Secret Access Key"

chmod 600 "${ENV_FILE}"
echo ""
echo "Done! Restart services to pick up new keys:"
echo "  cd /opt/bud-fox-capital && docker compose --profile engine up -d"
