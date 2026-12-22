-- Migration 14: Daily Options IV-Rank/Skew/UOA Surface & Official SEC Fails-to-Deliver (FTD)

CREATE TABLE IF NOT EXISTS options_surface_daily (
    company_id              BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    trade_date              DATE NOT NULL,
    spot_price              NUMERIC(14,4),
    iv30                    NUMERIC(8,4),
    iv60                    NUMERIC(8,4),
    term_slope              NUMERIC(8,4),
    skew_25d                NUMERIC(8,4),
    iv_rank_252d            NUMERIC(6,2),
    total_call_vol          BIGINT NOT NULL DEFAULT 0,
    total_put_vol           BIGINT NOT NULL DEFAULT 0,
    total_call_oi           BIGINT NOT NULL DEFAULT 0,
    total_put_oi            BIGINT NOT NULL DEFAULT 0,
    put_call_vol_ratio      NUMERIC(8,3),
    uoa_score               NUMERIC(6,2) NOT NULL DEFAULT 0,
    unusual_contracts_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, trade_date)
);

CREATE INDEX IF NOT EXISTS idx_opt_surf_date_uoa
    ON options_surface_daily (trade_date DESC, uoa_score DESC);

CREATE TABLE IF NOT EXISTS sec_fails_to_deliver (
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    settlement_date     DATE NOT NULL,
    ticker              TEXT NOT NULL,
    cusip               TEXT,
    quantity            BIGINT NOT NULL,
    price               NUMERIC(14,4),
    dollar_value_usd    NUMERIC(16,2),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, settlement_date)
);

CREATE INDEX IF NOT EXISTS idx_sec_ftd_date_val
    ON sec_fails_to_deliver (settlement_date DESC, dollar_value_usd DESC);
