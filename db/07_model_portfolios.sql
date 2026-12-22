-- =============================================================================
-- Bud Fox Capital — Automated Model Paper Portfolios
-- Competing rule-based model books auto-trading the highest-conviction signals
-- across distinct thresholds, styles, instruments, and universe packs.
-- =============================================================================

CREATE TABLE IF NOT EXISTS model_portfolios (
    id                      SERIAL PRIMARY KEY,
    code                    TEXT NOT NULL UNIQUE,
    name                    TEXT NOT NULL,
    tagline                 TEXT NOT NULL DEFAULT '',
    style_badge             TEXT NOT NULL DEFAULT 'long_short',
    starting_capital_usd    NUMERIC(14,2) NOT NULL DEFAULT 100000.00,
    min_abs_score           NUMERIC(5,3) NOT NULL DEFAULT 0.500,
    min_desks_reporting     INT NOT NULL DEFAULT 10,
    min_directional_pct     NUMERIC(5,3) NOT NULL DEFAULT 0.580,
    direction_mode          TEXT NOT NULL DEFAULT 'long_short'
                            CHECK (direction_mode IN ('long_short','long_only','short_only')),
    instrument_mode         TEXT NOT NULL DEFAULT 'equity'
                            CHECK (instrument_mode IN ('equity','options_preferred')),
    universe_packs          TEXT[],
    sector_filter           TEXT[],
    require_bear_critic     BOOLEAN NOT NULL DEFAULT true,
    require_liquidity_ok    BOOLEAN NOT NULL DEFAULT true,
    max_positions           INT NOT NULL DEFAULT 15,
    position_size_pct       NUMERIC(5,2) NOT NULL DEFAULT 6.50,
    stop_loss_pct           NUMERIC(5,2) NOT NULL DEFAULT 8.00,
    take_profit_pct         NUMERIC(5,2) NOT NULL DEFAULT 20.00,
    max_hold_days           INT NOT NULL DEFAULT 45,
    auto_exit_on_reversal   BOOLEAN NOT NULL DEFAULT true,
    is_active               BOOLEAN NOT NULL DEFAULT true,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS model_portfolio_positions (
    id                      BIGSERIAL PRIMARY KEY,
    portfolio_id            INT NOT NULL REFERENCES model_portfolios(id) ON DELETE CASCADE,
    company_id              BIGINT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    ticker                  TEXT NOT NULL,
    sector                  TEXT NOT NULL DEFAULT 'Unknown',
    direction               TEXT NOT NULL CHECK (direction IN ('bullish','bearish')),
    structure_kind          TEXT NOT NULL CHECK (structure_kind IN (
                                'equity_long','equity_short','call_spread','put_spread','collar'
                            )),
    structure_spec          JSONB NOT NULL DEFAULT '{}'::jsonb,
    entry_consensus_score   NUMERIC(6,4) NOT NULL,
    entry_alignment         TEXT NOT NULL DEFAULT '',
    entry_rationale         TEXT NOT NULL DEFAULT '',
    allocated_usd           NUMERIC(14,2) NOT NULL,
    shares_or_contracts     NUMERIC(14,4) NOT NULL DEFAULT 0,
    entry_px                NUMERIC(14,4) NOT NULL,
    mark_px                 NUMERIC(14,4),
    exit_px                 NUMERIC(14,4),
    stop_px                 NUMERIC(14,4),
    target_px               NUMERIC(14,4),
    unrealized_pct          NUMERIC(8,3) NOT NULL DEFAULT 0,
    unrealized_usd          NUMERIC(14,2) NOT NULL DEFAULT 0,
    realized_pct            NUMERIC(8,3),
    realized_usd            NUMERIC(14,2),
    r_multiple              NUMERIC(7,3) NOT NULL DEFAULT 0,
    status                  TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    exit_reason             TEXT,
    opened_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at               TIMESTAMPTZ,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_mp_pos_port_status ON model_portfolio_positions(portfolio_id, status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_mp_pos_company ON model_portfolio_positions(portfolio_id, company_id, status);

CREATE TABLE IF NOT EXISTS model_portfolio_nav_history (
    id                  BIGSERIAL PRIMARY KEY,
    portfolio_id        INT NOT NULL REFERENCES model_portfolios(id) ON DELETE CASCADE,
    snap_date           DATE NOT NULL DEFAULT CURRENT_DATE,
    nav_usd             NUMERIC(14,2) NOT NULL,
    cash_usd            NUMERIC(14,2) NOT NULL,
    deployed_usd        NUMERIC(14,2) NOT NULL,
    total_return_pct    NUMERIC(8,3) NOT NULL DEFAULT 0,
    spy_close           NUMERIC(14,4),
    spy_return_pct      NUMERIC(8,3) NOT NULL DEFAULT 0,
    open_positions      INT NOT NULL DEFAULT 0,
    closed_trades       INT NOT NULL DEFAULT 0,
    win_rate_pct        NUMERIC(6,2),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (portfolio_id, snap_date)
);

-- Seed 5 distinct institutional Model Portfolios for live head-to-head comparison
INSERT INTO model_portfolios (
    code, name, tagline, style_badge, starting_capital_usd,
    min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, universe_packs, sector_filter,
    require_bear_critic, require_liquidity_ok,
    max_positions, position_size_pct, stop_loss_pct, take_profit_pct, max_hold_days
) VALUES
(
    'sniper_062',
    'Sniper 0.62+ (All Stars Align)',
    'Concentrated top-decile book: only trades when >=70% of desks agree and weighted score hits +/-0.62+.',
    'Concentrated L/S',
    100000.00, 0.620, 10, 0.700, 'long_short', 'equity', NULL, NULL,
    true, true, 10, 10.00, 7.00, 20.00, 45
),
(
    'big3_options_050',
    'Big-3 Options Spreads (0.50+)',
    'S&P 500 + NASDAQ-100 + Dow 30 defined-risk 30-60D call/put spreads on liquid chains (equity fallback).',
    'Options Spreads',
    100000.00, 0.500, 10, 0.600, 'long_short', 'options_preferred',
    ARRAY['sp500','nasdaq100','dow30'], NULL,
    true, true, 15, 6.50, 8.00, 18.00, 42
),
(
    'long_only_045',
    'Long-Only Quality Core (0.45+)',
    'Strictly long equity on strong bullish multi-desk alignment (>= +0.45) with zero short exposure.',
    'Long-Only Equity',
    100000.00, 0.450, 10, 0.580, 'long_only', 'equity', NULL, NULL,
    true, true, 15, 6.50, 8.00, 22.00, 60
),
(
    'biotech_alpha_045',
    'Healthcare & Biotech Specialist (0.45+)',
    'Dedicated Healthcare & Biotech 200 book harnessing all 19 desks (Clinical Trials, S-3 Runway & Elite 13Fs).',
    'Biotech 19-Desk',
    100000.00, 0.450, 12, 0.550, 'long_short', 'equity',
    ARRAY['healthcare_biotech_200'], ARRAY['Healthcare','Biotechnology'],
    true, true, 12, 8.00, 10.00, 25.00, 45
),
(
    'broad_ls_045',
    'Broad Consensus Long/Short (0.45+)',
    'Diversified 20-name long/short benchmark testing broader 0.45+ breadth against the concentrated Sniper book.',
    'Diversified L/S',
    100000.00, 0.450, 10, 0.550, 'long_short', 'equity', NULL, NULL,
    true, true, 20, 5.00, 6.00, 15.00, 30
)
ON CONFLICT (code) DO NOTHING;
