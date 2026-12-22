-- =============================================================================
-- Migration 20: Permanent Paid Historical Data Warehouse (FMP + Massive OPRA)
-- Banks multi-year Wall Street grades, 10Y estimates/ratios, and 2Y historical
-- daily OPRA option contract bars locally so Bud Fox owns its history outright.
-- =============================================================================

CREATE TABLE IF NOT EXISTS analyst_grade_history (
    id              BIGSERIAL PRIMARY KEY,
    company_id      BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    grade_date      DATE NOT NULL,
    firm            TEXT NOT NULL,
    action          TEXT NOT NULL DEFAULT '',
    prev_grade      TEXT NOT NULL DEFAULT '',
    new_grade       TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT 'fmp_stable',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, grade_date, firm, new_grade)
);

CREATE INDEX IF NOT EXISTS idx_analyst_grades_company_date
    ON analyst_grade_history (company_id, grade_date DESC);

CREATE TABLE IF NOT EXISTS analyst_estimates_history (
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    fiscal_date         DATE NOT NULL,
    rev_low             NUMERIC(20,2),
    rev_high            NUMERIC(20,2),
    rev_avg             NUMERIC(20,2),
    eps_low             NUMERIC(12,4),
    eps_high            NUMERIC(12,4),
    eps_avg             NUMERIC(12,4),
    ebitda_avg          NUMERIC(20,2),
    num_analysts_eps    INTEGER,
    ratios_json         JSONB NOT NULL DEFAULT '{}'::jsonb,
    source              TEXT NOT NULL DEFAULT 'fmp_stable',
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, fiscal_date)
);

CREATE INDEX IF NOT EXISTS idx_analyst_estimates_fiscal
    ON analyst_estimates_history (fiscal_date DESC);

CREATE TABLE IF NOT EXISTS options_bars_1d (
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    contract_symbol     TEXT NOT NULL,
    expiry_date         DATE NOT NULL,
    strike              NUMERIC(12,4) NOT NULL,
    option_right        CHAR(1) NOT NULL CHECK (option_right IN ('C', 'P')),
    bar_date            DATE NOT NULL,
    open                NUMERIC(12,4),
    high                NUMERIC(12,4),
    low                 NUMERIC(12,4),
    close               NUMERIC(12,4) NOT NULL,
    vwap                NUMERIC(12,4),
    volume              BIGINT NOT NULL DEFAULT 0,
    trades              INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (company_id, contract_symbol, bar_date)
);

CREATE INDEX IF NOT EXISTS idx_options_bars_1d_lookup
    ON options_bars_1d (company_id, expiry_date, option_right, strike, bar_date DESC);

-- Dual-Graph Upgrade: permit elite 13F co-ownership crowding edges in Graph 1 (`company_relations`)
ALTER TABLE company_relations DROP CONSTRAINT IF EXISTS company_relations_rel_check;
ALTER TABLE company_relations ADD CONSTRAINT company_relations_rel_check
    CHECK (rel = ANY (ARRAY['peer'::text, 'supplier'::text, 'customer'::text, 'competitor'::text, 'credit_proxy'::text, 'sector_etf'::text, 'shared_13f_crowding'::text]));
