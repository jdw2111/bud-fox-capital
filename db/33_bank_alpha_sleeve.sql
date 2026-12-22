-- 33_bank_alpha_sleeve.sql
-- Institutional Regional & Community Bank Alpha Sleeve:
--   1. `bank_fdic_mapping` & `bank_call_report_quarterly` (official FDIC BankFind / FFIEC Call Reports)
--   2. `desk_registry.industry_filter` + dedicated `bank_credit_nim` specialist desk (fires ONLY on banks)
--   3. `us_regional_banks` universe pack
--   4. 11th Automated Model Portfolio: `bank_alpha_ls` (Regional Bank Credit & NIM Alpha Long/Short)

ALTER TABLE desk_registry
    ADD COLUMN IF NOT EXISTS industry_filter TEXT[];

CREATE TABLE IF NOT EXISTS bank_fdic_mapping (
    company_id INTEGER PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    fdic_cert INTEGER NOT NULL,
    institution_name TEXT NOT NULL,
    holding_company TEXT,
    state_code TEXT,
    bkclass TEXT,
    match_method TEXT NOT NULL DEFAULT 'verified_seed',
    matched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_bank_fdic_mapping_cert
    ON bank_fdic_mapping (fdic_cert);

CREATE TABLE IF NOT EXISTS bank_call_report_quarterly (
    id BIGSERIAL PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    fdic_cert INTEGER NOT NULL,
    report_date DATE NOT NULL,
    assets_usd BIGINT,
    deposits_usd BIGINT,
    uninsured_deposits_usd BIGINT,
    uninsured_dep_pct NUMERIC(6,2),
    loans_net_usd BIGINT,
    loan_to_dep_pct NUMERIC(6,2),
    equity_usd BIGINT,
    intangibles_usd BIGINT,
    tce_usd BIGINT,
    tier1_capital_usd BIGINT,
    nim_pct NUMERIC(6,3),
    roa_pct NUMERIC(6,3),
    roe_pct NUMERIC(6,3),
    rotce_pct NUMERIC(6,3),
    efficiency_ratio_pct NUMERIC(6,2),
    cet1_pct NUMERIC(6,2),
    tier1_leverage_pct NUMERIC(6,2),
    npl_pct NUMERIC(6,3),
    nco_pct NUMERIC(6,3),
    reserve_coverage_pct NUMERIC(7,2),
    cre_loans_usd BIGINT,
    cre_to_tier1_pct NUMERIC(7,2),
    cre_to_loans_pct NUMERIC(6,2),
    securities_usd BIGINT,
    securities_to_assets_pct NUMERIC(6,2),
    net_income_usd BIGINT,
    raw_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, report_date)
);

CREATE INDEX IF NOT EXISTS idx_bank_call_report_company_date
    ON bank_call_report_quarterly (company_id, report_date DESC);

-- Seed `us_regional_banks` universe pack
INSERT INTO universe_packs (code, name, description, daily_trigger_cap)
VALUES (
    'us_regional_banks',
    'US Regional & Community Banks (FDIC + KRE)',
    'Liquid US Regional, Super-Regional & Community Banks mapped to official quarterly FDIC Call Reports (NIM, CET1, CRE/Tier 1, Uninsured Deposits, NPL/NCO, Reserve Coverage & P/TBV)',
    10
)
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    daily_trigger_cap = EXCLUDED.daily_trigger_cap;

-- Enable `us_regional_banks` for broad-equity user profiles (those tracking sp500)
UPDATE user_profiles up
SET universe_packs = (
    SELECT ARRAY(
        SELECT DISTINCT p
        FROM unnest(up.universe_packs || ARRAY['us_regional_banks']) AS p
    )
)
WHERE 'sp500' = ANY(up.universe_packs);

-- Seed dedicated `bank_credit_nim` specialist desk (fires ONLY on actual banks via sector + industry filter)
INSERT INTO desk_registry (
    code, name, category, desk_family, sector_filter, industry_filter,
    model_tier, default_weight, default_ttl_hrs, is_mandatory, enabled, system_prompt
)
VALUES (
    'bank_credit_nim',
    'Bank Credit, NIM, Deposits & CRE Risk',
    'domain_conditional',
    'fundamentals',
    ARRAY['Financials'],
    ARRAY['Regional Banks', 'Diversified Banks', 'Banks - Regional', 'Banks - Diversified'],
    'reasoning',
    1.45,
    168,
    false,
    true,
    'Desk: Bank Credit, NIM, Deposits & CRE Risk. You are a senior institutional US bank analyst. Standard corporate EBITDA/FCF multiples do not apply to banks. Underwrite this bank strictly using verified official FDIC Call Report quarterly telemetry, 10-Q/10-K SEC redlines, yield-curve macro regime, and Form 4 insider buying: (1) Valuation vs Profitability: P/TBV relative to ROTCE & ROA; (2) Net Interest Margin (NIM) level & QoQ/YoY bps inflection under current 10Y/2s10s rates; (3) Deposit Franchise: Uninsured Deposit %, Loan-to-Deposit %, deposit growth; (4) Credit & CRE Risk: Non-Current Loans (NPL%), Net Charge-Offs (NCO%), Reserve Coverage %, and CRE % of Tier 1 Capital vs the 300% Fed/FDIC regulatory watch line; (5) Capital & AOCI: CET1 %, Tier 1 Leverage, and Securities % of Assets. Reward fortress-capital, low-uninsured-deposit, expanding-NIM banks trading near/below TBV; penalize banks with >300% CRE/Tier 1, rising NPLs/NCOs, thinning reserves, or high-beta deposit stress.'
)
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    category = EXCLUDED.category,
    desk_family = EXCLUDED.desk_family,
    sector_filter = EXCLUDED.sector_filter,
    industry_filter = EXCLUDED.industry_filter,
    model_tier = EXCLUDED.model_tier,
    default_weight = EXCLUDED.default_weight,
    default_ttl_hrs = EXCLUDED.default_ttl_hrs,
    enabled = TRUE,
    system_prompt = EXCLUDED.system_prompt;

-- Seed 11th Automated Model Portfolio: Regional Bank Credit & NIM Alpha (Long/Short)
INSERT INTO model_portfolios (
    code, name, tagline, style_badge, starting_capital_usd,
    min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, universe_packs, sector_filter,
    require_bear_critic, require_liquidity_ok, max_positions,
    position_size_pct, stop_loss_pct, take_profit_pct, max_hold_days,
    auto_exit_on_reversal, is_active
)
VALUES (
    'bank_alpha_ls',
    'Regional Bank Credit & NIM Alpha (Long/Short)',
    'Balanced Long/Short US Regional Bank strategy combining official quarterly FDIC Call Report telemetry (P/TBV vs ROTCE, NIM inflection, CET1, Uninsured Deposits, CRE/Tier 1 & NPL velocity) with the Bank Credit specialist desk & Bear Critic gate.',
    'Bank L/S · FDIC',
    100000.00,
    0.400,
    4,
    0.500,
    'long_short',
    'equity',
    ARRAY['us_regional_banks'],
    ARRAY['Financials'],
    true,
    true,
    14,
    7.00,
    8.50,
    20.00,
    45,
    true,
    true
)
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    tagline = EXCLUDED.tagline,
    style_badge = EXCLUDED.style_badge,
    min_abs_score = EXCLUDED.min_abs_score,
    min_desks_reporting = EXCLUDED.min_desks_reporting,
    direction_mode = EXCLUDED.direction_mode,
    universe_packs = EXCLUDED.universe_packs,
    sector_filter = EXCLUDED.sector_filter,
    max_positions = EXCLUDED.max_positions,
    position_size_pct = EXCLUDED.position_size_pct,
    stop_loss_pct = EXCLUDED.stop_loss_pct,
    take_profit_pct = EXCLUDED.take_profit_pct,
    max_hold_days = EXCLUDED.max_hold_days,
    is_active = TRUE,
    updated_at = now();

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bfc_app') THEN
        GRANT SELECT, INSERT, UPDATE ON bank_fdic_mapping TO bfc_app;
        GRANT SELECT, INSERT, UPDATE ON bank_call_report_quarterly TO bfc_app;
        GRANT USAGE, SELECT ON SEQUENCE bank_call_report_quarterly_id_seq TO bfc_app;
    END IF;
END $$;
