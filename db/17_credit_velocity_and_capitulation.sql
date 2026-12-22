-- Migration 17: Credit Spread Velocity/Path, Company Refi-Risk Profiles & Anti-Capitulation Index

ALTER TABLE macro_regime_daily
    ADD COLUMN IF NOT EXISTS hy_oas_chg_20d       DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS hy_oas_chg_60d       DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS hy_oas_1y_peak       DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS hy_oas_off_peak      DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS spread_phase         TEXT NOT NULL DEFAULT 'calm',
    ADD COLUMN IF NOT EXISTS capitulation_index   DOUBLE PRECISION NOT NULL DEFAULT 0.0;

CREATE TABLE IF NOT EXISTS company_refi_profiles (
    company_id              BIGINT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    ticker                  TEXT NOT NULL,
    cash_usd                NUMERIC(18,2),
    total_debt_usd          NUMERIC(18,2),
    net_debt_usd            NUMERIC(18,2),
    ttm_opinc_usd           NUMERIC(18,2),
    ttm_fcf_usd             NUMERIC(18,2),
    cash_to_debt_ratio      NUMERIC(10,3),
    net_debt_to_opinc       NUMERIC(10,2),
    fcf_to_debt_ratio       NUMERIC(10,3),
    has_active_shelf_or_atm BOOLEAN NOT NULL DEFAULT FALSE,
    refi_risk_score         NUMERIC(6,2) NOT NULL DEFAULT 30.0,
    refi_tier               TEXT NOT NULL DEFAULT 'manageable'
                            CHECK (refi_tier IN ('fortress_net_cash', 'manageable', 'elevated_refi_risk', 'acute_funding_stress')),
    credit_spread_note      TEXT NOT NULL DEFAULT '',
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_refi_profiles_score
    ON company_refi_profiles (refi_risk_score DESC);
