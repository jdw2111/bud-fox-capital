-- Migration 21: Tier-1 High-Alpha Primary & Segmentation Datasets ($0 extra API spend)
-- 1. SEC 8-K Structured Event & Executive-Turnover Feed + FDA Orange Book Patent Cliffs
-- 2. FINRA Daily Reg SHO Short Volume + CFTC Weekly COT Positioning (5Y history)
-- 3. FMP Revenue Geographic/Product Segmentation + 10-K Debt Maturity Term-Structure Walls

BEGIN;

-- 1A. Structured SEC 8-K Material Events (Item 5.02 CFO/CEO exits, 1.01 deals, 2.02 pre-announces, 2.05 restructuring, 7.01/8.01 FDA/offerings)
CREATE TABLE IF NOT EXISTS sec_8k_events (
    id                BIGSERIAL PRIMARY KEY,
    company_id        BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker            TEXT NOT NULL,
    accession_number  TEXT NOT NULL,
    filing_date       DATE NOT NULL,
    items_json        JSONB NOT NULL DEFAULT '[]'::jsonb,
    event_category    TEXT NOT NULL DEFAULT 'general_8k',
    severity_flag     TEXT NOT NULL DEFAULT 'normal',
    headline          TEXT NOT NULL DEFAULT '',
    excerpt           TEXT NOT NULL DEFAULT '',
    source_url        TEXT,
    ingested_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, accession_number)
);
CREATE INDEX IF NOT EXISTS idx_sec_8k_company_date ON sec_8k_events (company_id, filing_date DESC);
CREATE INDEX IF NOT EXISTS idx_sec_8k_category_date ON sec_8k_events (event_category, filing_date DESC);

-- 1B. Official FDA Orange Book Patent & Exclusivity Cliffs (Biotech / Pharma LOE dates)
CREATE TABLE IF NOT EXISTS fda_patent_cliffs (
    id                      BIGSERIAL PRIMARY KEY,
    company_id              BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker                  TEXT NOT NULL,
    applicant_name          TEXT NOT NULL,
    drug_name               TEXT NOT NULL,
    active_ingredient       TEXT NOT NULL DEFAULT '',
    earliest_patent_expiry  DATE,
    latest_patent_expiry    DATE,
    exclusivity_expiry      DATE,
    patent_count            INTEGER NOT NULL DEFAULT 0,
    as_of_date              DATE NOT NULL DEFAULT CURRENT_DATE,
    UNIQUE (company_id, drug_name)
);
CREATE INDEX IF NOT EXISTS idx_fda_cliffs_company ON fda_patent_cliffs (company_id, earliest_patent_expiry ASC);

-- 2A. Official FINRA Reg SHO Daily Off-Exchange Short Volume & 20D Build/Cover Z-Score
CREATE TABLE IF NOT EXISTS finra_short_volume_daily (
    company_id            BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker                TEXT NOT NULL,
    trade_date            DATE NOT NULL,
    short_volume          BIGINT NOT NULL DEFAULT 0,
    short_exempt_volume   BIGINT NOT NULL DEFAULT 0,
    total_volume          BIGINT NOT NULL DEFAULT 0,
    short_vol_ratio_pct   NUMERIC(6,2) NOT NULL DEFAULT 0,
    ratio_20d_avg         NUMERIC(6,2),
    ratio_zscore          NUMERIC(6,2),
    PRIMARY KEY (company_id, trade_date)
);
CREATE INDEX IF NOT EXISTS idx_finra_shvol_date ON finra_short_volume_daily (trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_finra_shvol_ticker_date ON finra_short_volume_daily (ticker, trade_date DESC);

-- 2B. Official CFTC Commitments of Traders (Weekly Leveraged Fund / Managed Money Positioning & 3Y Crowding Percentile)
CREATE TABLE IF NOT EXISTS cftc_cot_weekly (
    contract_code      TEXT NOT NULL,
    report_date        DATE NOT NULL,
    contract_name      TEXT NOT NULL,
    symbol_alias       TEXT NOT NULL,
    asset_class        TEXT NOT NULL,
    open_interest      BIGINT NOT NULL DEFAULT 0,
    lev_money_long     BIGINT NOT NULL DEFAULT 0,
    lev_money_short    BIGINT NOT NULL DEFAULT 0,
    lev_money_net      BIGINT NOT NULL DEFAULT 0,
    asset_mgr_net      BIGINT NOT NULL DEFAULT 0,
    dealer_net         BIGINT NOT NULL DEFAULT 0,
    net_pct_oi         NUMERIC(7,2) NOT NULL DEFAULT 0,
    lev_net_3y_pctile  NUMERIC(5,1),
    PRIMARY KEY (contract_code, report_date)
);
CREATE INDEX IF NOT EXISTS idx_cftc_cot_alias_date ON cftc_cot_weekly (symbol_alias, report_date DESC);

-- 3A. Revenue Geographic & Product Segmentation (China/Region Exposure + Core Segment Growth)
CREATE TABLE IF NOT EXISTS company_revenue_segments (
    id                BIGSERIAL PRIMARY KEY,
    company_id        BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker            TEXT NOT NULL,
    segment_type      TEXT NOT NULL CHECK (segment_type IN ('geographic', 'product')),
    period_date       DATE NOT NULL,
    fiscal_year       INTEGER,
    total_revenue_usd NUMERIC(20,2),
    china_pct         NUMERIC(6,2),
    us_pct            NUMERIC(6,2),
    top_segment_name  TEXT,
    top_segment_pct   NUMERIC(6,2),
    segments_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
    ingested_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, segment_type, period_date)
);
CREATE INDEX IF NOT EXISTS idx_rev_seg_company ON company_revenue_segments (company_id, segment_type, period_date DESC);

-- 3B. Debt Maturity Term-Structure Walls (Deterministically parsed from local 10-K debt footnotes)
CREATE TABLE IF NOT EXISTS company_debt_maturity_wall (
    company_id              BIGINT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    ticker                  TEXT NOT NULL,
    filing_date             DATE NOT NULL,
    unit_scale              TEXT NOT NULL DEFAULT 'millions',
    total_scheduled_usd     NUMERIC(20,2),
    due_12m_usd             NUMERIC(20,2),
    due_24m_usd             NUMERIC(20,2),
    due_36m_usd             NUMERIC(20,2),
    pct_due_within_24m      NUMERIC(6,2),
    near_term_wall_flag     BOOLEAN NOT NULL DEFAULT false,
    maturity_schedule_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
    excerpt                 TEXT NOT NULL DEFAULT '',
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'budfox_app') THEN
        GRANT SELECT ON sec_8k_events, fda_patent_cliffs, finra_short_volume_daily,
                        cftc_cot_weekly, company_revenue_segments, company_debt_maturity_wall
        TO budfox_app;
    END IF;
END $$;

COMMIT;
