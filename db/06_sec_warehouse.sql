-- =============================================================================
-- Bud Fox Capital — Institutional SEC Warehouse Schema (Idempotent)
--
-- Adds 4 high-signal persistent Graph-1 institutional datasets (all $0 via SEC):
--   1. company_financials        : 5+ years of quarterly & annual GAAP statements
--   2. sec_filings               : Full-text 10-K, 10-Q, 8-K corpus + FTS GIN index
--   3. insider_transactions      : Parsed Form 4 XML open-market buys & sells ($)
--   4. institutional_holdings_13f: Quarterly 13F-HR positions of elite funds
-- =============================================================================

-- 1. Multi-year quarterly & annual financial statements (from SEC XBRL companyfacts)
CREATE TABLE IF NOT EXISTS company_financials (
    company_id              BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    period_end              DATE NOT NULL,
    fiscal_period           TEXT NOT NULL,          -- 'Q1','Q2','Q3','Q4','FY'
    form_type               TEXT NOT NULL,          -- '10-Q','10-K'
    filed_date              DATE,
    revenue_usd             NUMERIC(20,2),
    gross_profit_usd        NUMERIC(20,2),
    operating_income_usd    NUMERIC(20,2),
    rd_expense_usd          NUMERIC(20,2),
    net_income_usd          NUMERIC(20,2),
    eps_diluted             NUMERIC(12,4),
    cash_usd                NUMERIC(20,2),
    total_debt_usd          NUMERIC(20,2),
    shareholders_equity_usd NUMERIC(20,2),
    operating_cf_usd        NUMERIC(20,2),
    capex_usd               NUMERIC(20,2),
    free_cash_flow_usd      NUMERIC(20,2),
    shares_diluted          NUMERIC(20,2),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, period_end, form_type)
);
CREATE INDEX IF NOT EXISTS idx_compfin_company_period ON company_financials(company_id, period_end DESC);

-- 2. Full-text SEC 10-K, 10-Q & 8-K corpus (TOAST-compressed + GIN FTS index)
CREATE TABLE IF NOT EXISTS sec_filings (
    id                BIGSERIAL PRIMARY KEY,
    company_id        BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    form_type         TEXT NOT NULL,                -- '10-K','10-Q','8-K'
    accession_number  TEXT NOT NULL UNIQUE,
    filing_date       DATE NOT NULL,
    report_date       DATE,
    primary_doc       TEXT NOT NULL,
    source_url        TEXT NOT NULL,
    sha256            TEXT NOT NULL,
    char_count        INT NOT NULL DEFAULT 0,
    sections          JSONB NOT NULL DEFAULT '{}',  -- extracted MD&A, Risk Factors, Liquidity, Peers
    full_text         TEXT NOT NULL DEFAULT '',
    search_tsv        TSVECTOR GENERATED ALWAYS AS (
                          to_tsvector('english', left(coalesce(full_text, ''), 250000))
                      ) STORED,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_secfilings_company_date ON sec_filings(company_id, filing_date DESC);
CREATE INDEX IF NOT EXISTS idx_secfilings_form_date    ON sec_filings(form_type, filing_date DESC);
CREATE INDEX IF NOT EXISTS idx_secfilings_tsv          ON sec_filings USING GIN (search_tsv);

-- 3. Parsed SEC Form 4 XML insider transactions (exact open-market buys & sells)
CREATE TABLE IF NOT EXISTS insider_transactions (
    id                  BIGSERIAL PRIMARY KEY,
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    accession_number    TEXT NOT NULL,
    filing_date         DATE NOT NULL,
    transaction_date    DATE,
    insider_name        TEXT NOT NULL,
    insider_title       TEXT NOT NULL DEFAULT '',
    is_officer          BOOLEAN NOT NULL DEFAULT false,
    is_director         BOOLEAN NOT NULL DEFAULT false,
    is_ten_pct_owner    BOOLEAN NOT NULL DEFAULT false,
    tx_code             TEXT NOT NULL,              -- 'P' purchase, 'S' sale, 'A' award, 'M' exercise
    acquired_disposed   TEXT NOT NULL DEFAULT '',   -- 'A' | 'D'
    shares              NUMERIC(18,4) NOT NULL DEFAULT 0,
    price_usd           NUMERIC(14,4),
    dollar_value_usd    NUMERIC(20,2),
    shares_after        NUMERIC(18,4),
    is_10b5_1           BOOLEAN NOT NULL DEFAULT false,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, accession_number, insider_name, transaction_date, tx_code, shares)
);
CREATE INDEX IF NOT EXISTS idx_insider_company_date ON insider_transactions(company_id, transaction_date DESC NULLS LAST);
CREATE INDEX IF NOT EXISTS idx_insider_code_val     ON insider_transactions(tx_code, dollar_value_usd DESC NULLS LAST);

-- 4. Elite specialist & institutional fund 13F-HR quarterly holdings
CREATE TABLE IF NOT EXISTS institutional_holdings_13f (
    id                  BIGSERIAL PRIMARY KEY,
    fund_cik            TEXT NOT NULL,
    fund_name           TEXT NOT NULL,
    fund_style          TEXT NOT NULL DEFAULT 'institutional', -- 'biotech_specialist','tech_growth','value_macro'
    accession_number    TEXT NOT NULL,
    report_date         DATE NOT NULL,
    filing_date         DATE NOT NULL,
    cusip               TEXT NOT NULL,
    issuer_name         TEXT NOT NULL,
    company_id          BIGINT REFERENCES companies(id) ON DELETE SET NULL,
    value_usd           BIGINT NOT NULL DEFAULT 0,
    shares              BIGINT NOT NULL DEFAULT 0,
    put_call            TEXT NOT NULL DEFAULT '',   -- 'CALL' | 'PUT' | '' (equity)
    pct_of_fund         NUMERIC(7,3),
    qoq_shares_pct      NUMERIC(9,2),               -- QoQ share change % vs prior 13F quarter
    position_action     TEXT,                       -- 'NEW','INCREASED','TRIMMED','UNCHANGED'
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (fund_cik, report_date, cusip, put_call)
);
CREATE INDEX IF NOT EXISTS idx_13f_company_date ON institutional_holdings_13f(company_id, report_date DESC) WHERE company_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_13f_fund_date    ON institutional_holdings_13f(fund_cik, report_date DESC);

-- Ensure non-superuser app role can read warehouse tables cleanly
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'budfox_app') THEN
        GRANT SELECT ON company_financials, sec_filings, insider_transactions, institutional_holdings_13f TO budfox_app;
    END IF;
END $$;
