-- =============================================================================
-- Bud Fox Capital — Google OAuth & Invite-Only Allowlist Migration (Idempotent)
-- =============================================================================

ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub TEXT UNIQUE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS invited_emails (
    email           TEXT PRIMARY KEY CHECK (email = lower(trim(email))),
    role            TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin','member')),
    default_handle  TEXT,
    default_packs   TEXT[] NOT NULL DEFAULT ARRAY['sp500','nasdaq100','dow30'],
    invited_by      UUID REFERENCES users(id) ON DELETE SET NULL,
    note            TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    accepted_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_invited_emails_created ON invited_emails(created_at DESC);
