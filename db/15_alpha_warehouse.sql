-- Migration 15: Net-New High-Alpha Warehouse Tables
-- 1. Historical Earnings Surprises & Beat/Miss Streaks (`earnings_history`)
-- 2. 20-Year FRED Macro Time Series & Daily Regime Labels (`macro_series_daily`, `macro_regime_daily`)
-- 3. Live SEC Schedule 13D/13G Activist & >5% Stake Feed (`activist_filings_13dg`)
-- 4. Hourly Intraday OHLCV + VWAP Bars via Alpaca (`market_bars_1h`)
-- 5. Historical 60D FTD Z-Score column on `sec_fails_to_deliver`

CREATE TABLE IF NOT EXISTS earnings_history (
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    reported_date       DATE NOT NULL,
    fiscal_quarter      TEXT,
    eps_actual          NUMERIC(12,4),
    eps_estimate        NUMERIC(12,4),
    eps_surprise_pct    NUMERIC(10,3),
    rev_actual_usd      NUMERIC(18,2),
    rev_estimate_usd    NUMERIC(18,2),
    rev_surprise_pct    NUMERIC(10,3),
    beat_streak         INTEGER NOT NULL DEFAULT 0,
    source              TEXT NOT NULL DEFAULT 'yfinance',
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, reported_date)
);

CREATE INDEX IF NOT EXISTS idx_earnings_hist_date
    ON earnings_history (reported_date DESC, eps_surprise_pct DESC);

CREATE TABLE IF NOT EXISTS macro_series_daily (
    series_id           TEXT NOT NULL,
    obs_date            DATE NOT NULL,
    value               DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (series_id, obs_date)
);

CREATE INDEX IF NOT EXISTS idx_macro_series_date
    ON macro_series_daily (obs_date DESC, series_id);

CREATE TABLE IF NOT EXISTS macro_regime_daily (
    obs_date            DATE PRIMARY KEY,
    regime_label        TEXT NOT NULL
                        CHECK (regime_label IN ('risk_on', 'tightening', 'credit_stress', 'recession_watch')),
    yield_curve_10y2y   DOUBLE PRECISION,
    hy_oas_pct          DOUBLE PRECISION,
    vix                 DOUBLE PRECISION,
    fed_funds           DOUBLE PRECISION,
    nfci                DOUBLE PRECISION,
    dgs10               DOUBLE PRECISION,
    summary             TEXT
);

CREATE TABLE IF NOT EXISTS activist_filings_13dg (
    id                  BIGSERIAL PRIMARY KEY,
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    accession_number    TEXT NOT NULL UNIQUE,
    form_type           TEXT NOT NULL,
    filing_date         DATE NOT NULL,
    filer_name          TEXT,
    ownership_pct       NUMERIC(6,2),
    is_activist         BOOLEAN NOT NULL DEFAULT FALSE,
    headline_summary    TEXT,
    source_url          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_activist_13dg_date
    ON activist_filings_13dg (filing_date DESC, is_activist DESC);

CREATE INDEX IF NOT EXISTS idx_activist_13dg_company
    ON activist_filings_13dg (company_id, filing_date DESC);

CREATE TABLE IF NOT EXISTS market_bars_1h (
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ts                  TIMESTAMPTZ NOT NULL,
    open                NUMERIC(14,4) NOT NULL,
    high                NUMERIC(14,4) NOT NULL,
    low                 NUMERIC(14,4) NOT NULL,
    close               NUMERIC(14,4) NOT NULL,
    volume              BIGINT NOT NULL DEFAULT 0,
    vwap                NUMERIC(14,4),
    PRIMARY KEY (company_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_bars_1h_ts
    ON market_bars_1h (ts DESC);

ALTER TABLE sec_fails_to_deliver
    ADD COLUMN IF NOT EXISTS ftd_zscore_60d NUMERIC(8,2);

CREATE INDEX IF NOT EXISTS idx_sec_ftd_zscore
    ON sec_fails_to_deliver (settlement_date DESC, ftd_zscore_60d DESC NULLS LAST);
