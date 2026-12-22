-- Migration 18: Per-User Multi-Tenant Encrypted Alpaca Paper Trading Accounts
-- Allows each invited user (e.g. Harry / @biotech_partner) to connect up to 3 of their own
-- Alpaca Paper Trading accounts with strict tenant isolation and pgcrypto encryption at rest.

CREATE TABLE IF NOT EXISTS user_alpaca_accounts (
    id              BIGSERIAL PRIMARY KEY,
    user_id         UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slot            SMALLINT NOT NULL CHECK (slot BETWEEN 1 AND 3),
    label           TEXT NOT NULL DEFAULT 'Alpaca Paper Account',
    bound_model     TEXT NOT NULL DEFAULT 'manual',
    base_url        TEXT NOT NULL DEFAULT 'https://paper-api.alpaca.markets'
                    CHECK (base_url ILIKE '%paper-api.alpaca.markets%'),
    api_key_enc     BYTEA NOT NULL,
    api_secret_enc  BYTEA NOT NULL,
    key_hint        TEXT NOT NULL,
    account_number  TEXT,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, slot)
);

CREATE INDEX IF NOT EXISTS idx_user_alpaca_user_active
    ON user_alpaca_accounts (user_id, slot) WHERE is_active;
