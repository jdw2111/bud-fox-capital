#!/usr/bin/env bash
# Creates a dedicated non-superuser application role (NOBYPASSRLS) so that
# PostgreSQL Row-Level Security (RLS) on user portfolios & trades is strictly enforced.
set -euo pipefail

APP_USER="${BFC_APP_DB_USER:-budfox_app}"
APP_PASS="${BFC_APP_DB_PASSWORD:?BFC_APP_DB_PASSWORD must be set}"

psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" \
  -v app_user="${APP_USER}" \
  -v app_pass="${APP_PASS}" <<'SQL'
SELECT format(
  'CREATE ROLE %I LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS',
  :'app_user', :'app_pass'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user')
\gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'app_user')
\gexec
SQL
