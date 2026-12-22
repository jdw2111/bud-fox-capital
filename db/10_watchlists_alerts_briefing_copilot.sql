-- ============================================================================
-- Migration 10: Watchlists, Conviction-Flip Alerts & "Ask Bud" Copilot History
-- ============================================================================

-- 1. User Watchlists & Members
CREATE TABLE IF NOT EXISTS user_watchlists (
    id          BIGSERIAL PRIMARY KEY,
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    color       TEXT NOT NULL DEFAULT '#f5c249',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, name)
);

CREATE TABLE IF NOT EXISTS user_watchlist_items (
    watchlist_id BIGINT NOT NULL REFERENCES user_watchlists(id) ON DELETE CASCADE,
    company_id   BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    note         TEXT NOT NULL DEFAULT '',
    added_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (watchlist_id, company_id)
);

CREATE INDEX IF NOT EXISTS idx_wl_items_cid ON user_watchlist_items(company_id);

-- 2. Conviction-Flip, Catalyst Warning & Smart-Money Alerts (Top-Bar Bell)
CREATE TABLE IF NOT EXISTS user_alerts (
    id           BIGSERIAL PRIMARY KEY,
    user_id      UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    company_id   BIGINT REFERENCES companies(id) ON DELETE CASCADE,
    ticker       TEXT NOT NULL DEFAULT '',
    alert_type   TEXT NOT NULL CHECK (alert_type IN (
        'conviction_flip', 'threshold_cross', 'catalyst_warning', 'insider_cluster', 'model_fill', 'macro_shift'
    )),
    severity     TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warn', 'critical')),
    title        TEXT NOT NULL,
    detail       TEXT NOT NULL DEFAULT '',
    dedupe_key   TEXT NOT NULL,
    is_read      BOOLEAN NOT NULL DEFAULT false,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_user_alerts_unread ON user_alerts(user_id, is_read, created_at DESC);

-- 3. "Ask Bud" Grounded Research Copilot Chat History
CREATE TABLE IF NOT EXISTS copilot_messages (
    id             BIGSERIAL PRIMARY KEY,
    user_id        UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role           TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content        TEXT NOT NULL,
    citations_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    model_used     TEXT NOT NULL DEFAULT '',
    tokens_used    INTEGER NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_copilot_user_time ON copilot_messages(user_id, created_at DESC);

-- 4. Seed Starter Watchlists for @bud and @biotech_partner (Idempotent)
DO $$
DECLARE
    v_bud UUID;
    v_bio UUID;
    v_wl  BIGINT;
BEGIN
    SELECT id INTO v_bud FROM users WHERE handle = 'bud' LIMIT 1;
    SELECT id INTO v_bio FROM users WHERE handle = 'biotech_partner' LIMIT 1;

    IF v_bud IS NOT NULL THEN
        INSERT INTO user_watchlists (user_id, name, description, color)
        VALUES
            (v_bud, 'Core AI & Semis', 'High-beta silicon, foundry & AI infrastructure leaders', '#f5c249'),
            (v_bud, 'Power, Nuclear & Space', 'AI data-center power, SMR nuclear & aerospace growth', '#60a5fa'),
            (v_bud, 'Crypto Majors & Perps', 'Flagship Layer-1s, DeFi & spot ETF benchmarks', '#2fd08a')
        ON CONFLICT (user_id, name) DO NOTHING;

        SELECT id INTO v_wl FROM user_watchlists WHERE user_id = v_bud AND name = 'Core AI & Semis';
        IF v_wl IS NOT NULL THEN
            INSERT INTO user_watchlist_items (watchlist_id, company_id)
            SELECT v_wl, id FROM companies WHERE ticker IN ('NVDA','AMD','TSM','AVGO','MRVL','MSFT','META','SMCI')
            ON CONFLICT DO NOTHING;
        END IF;

        SELECT id INTO v_wl FROM user_watchlists WHERE user_id = v_bud AND name = 'Power, Nuclear & Space';
        IF v_wl IS NOT NULL THEN
            INSERT INTO user_watchlist_items (watchlist_id, company_id)
            SELECT v_wl, id FROM companies WHERE ticker IN ('VRT','OKLO','CCJ','LEU','RKLB','ASTS')
            ON CONFLICT DO NOTHING;
        END IF;

        SELECT id INTO v_wl FROM user_watchlists WHERE user_id = v_bud AND name = 'Crypto Majors & Perps';
        IF v_wl IS NOT NULL THEN
            INSERT INTO user_watchlist_items (watchlist_id, company_id)
            SELECT v_wl, id FROM companies WHERE ticker IN ('BTC','ETH','SOL','HYPE','TAO','LINK','IBIT')
            ON CONFLICT DO NOTHING;
        END IF;
    END IF;

    IF v_bio IS NOT NULL THEN
        INSERT INTO user_watchlists (user_id, name, description, color)
        VALUES (v_bio, 'Biotech Binary Readouts', 'Flagship Phase 2/3 & commercial biotech names', '#f472b6')
        ON CONFLICT (user_id, name) DO NOTHING;

        SELECT id INTO v_wl FROM user_watchlists WHERE user_id = v_bio AND name = 'Biotech Binary Readouts';
        IF v_wl IS NOT NULL THEN
            INSERT INTO user_watchlist_items (watchlist_id, company_id)
            SELECT v_wl, id FROM companies WHERE ticker IN ('VRTX','REGN','ALNY','ARGX','VKTX','PCVX','NVO','LLY')
            ON CONFLICT DO NOTHING;
        END IF;
    END IF;
END $$;
