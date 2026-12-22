-- ============================================================================
-- Migration 09: Interactive Brokers (IBKR) Execution Bridge & Post-Catalyst
-- Auto-Invalidation Audit Tables
-- ============================================================================

-- 1. Singleton runtime broker guardrails & Emergency Kill Switch
CREATE TABLE IF NOT EXISTS broker_settings (
    id                  SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    kill_switch         BOOLEAN NOT NULL DEFAULT false,
    max_order_usd       NUMERIC(14,2) NOT NULL DEFAULT 25000.00,
    max_daily_orders    INTEGER NOT NULL DEFAULT 40,
    auto_mirror_enabled BOOLEAN NOT NULL DEFAULT false,
    updated_by          TEXT NOT NULL DEFAULT 'system',
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO broker_settings (id, kill_switch, max_order_usd, max_daily_orders, auto_mirror_enabled, updated_by)
VALUES (1, false, 25000.00, 40, false, 'migration_09')
ON CONFLICT (id) DO NOTHING;

-- 2. Per-Model Portfolio opt-in mirror flag for IBKR Paper execution
ALTER TABLE model_portfolios
    ADD COLUMN IF NOT EXISTS mirror_to_ibkr BOOLEAN NOT NULL DEFAULT false;

-- 3. Immutable Broker Order & Fill Audit Ledger (Paper + Human-Gated Live)
CREATE TABLE IF NOT EXISTS broker_orders (
    id                       BIGSERIAL PRIMARY KEY,
    broker                   TEXT NOT NULL DEFAULT 'ibkr',
    trading_mode             TEXT NOT NULL CHECK (trading_mode IN ('paper', 'live')),
    account_id               TEXT NOT NULL DEFAULT '',
    order_ref                TEXT NOT NULL,
    source_type              TEXT NOT NULL CHECK (source_type IN ('approval', 'model_portfolio', 'manual')),
    source_id                TEXT,
    company_id               BIGINT REFERENCES companies(id) ON DELETE SET NULL,
    ticker                   TEXT NOT NULL,
    structure_kind           TEXT NOT NULL,
    side                     TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    quantity                 NUMERIC(14,4) NOT NULL,
    order_type               TEXT NOT NULL DEFAULT 'LMT',
    limit_px                 NUMERIC(14,4),
    stop_px                  NUMERIC(14,4),
    target_px                NUMERIC(14,4),
    notional_usd             NUMERIC(14,2),
    legs_json                JSONB NOT NULL DEFAULT '[]'::jsonb,
    ibkr_order_id            INTEGER,
    ibkr_perm_id             BIGINT,
    status                   TEXT NOT NULL CHECK (status IN ('previewed', 'submitted', 'filled', 'cancelled', 'rejected', 'blocked')),
    fill_px                  NUMERIC(14,4),
    commission_usd           NUMERIC(10,4),
    whatif_margin_impact_usd NUMERIC(14,2),
    error_message            TEXT,
    created_by               TEXT NOT NULL DEFAULT 'system',
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_broker_orders_created ON broker_orders(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_broker_orders_ref ON broker_orders(order_ref, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_broker_orders_status ON broker_orders(status, created_at DESC);

-- 4. Post-Catalyst Auto-Invalidation & Earnings/FDA Drift Log
CREATE TABLE IF NOT EXISTS catalyst_invalidations (
    id                       BIGSERIAL PRIMARY KEY,
    company_id               BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker                   TEXT NOT NULL,
    event_id                 BIGINT REFERENCES corporate_events(id) ON DELETE SET NULL,
    event_type               TEXT NOT NULL,
    event_title              TEXT NOT NULL DEFAULT '',
    event_date               DATE NOT NULL,
    verdicts_expired         INTEGER NOT NULL DEFAULT 0,
    pre_event_consensus      NUMERIC(6,4),
    pre_event_close          NUMERIC(14,4),
    post_event_close         NUMERIC(14,4),
    post_event_return_pct    NUMERIC(8,3),
    directional_hit          BOOLEAN,
    re_screen_exploration_id BIGINT REFERENCES explorations(id) ON DELETE SET NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, event_type, event_date)
);

CREATE INDEX IF NOT EXISTS idx_cat_inv_date ON catalyst_invalidations(event_date DESC);
