-- Daily Top-Down Macro & Cross-Asset Strategist Briefs (1 synthesis per trading day)
CREATE TABLE IF NOT EXISTS macro_strategist_briefs (
    as_of_date DATE PRIMARY KEY,
    regime_label TEXT NOT NULL DEFAULT 'risk_on',
    macro_stance TEXT NOT NULL DEFAULT 'neutral',
    headline TEXT NOT NULL,
    executive_summary TEXT NOT NULL,
    rates_dollar_note TEXT NOT NULL DEFAULT '',
    econ_data_note TEXT NOT NULL DEFAULT '',
    sector_tilts_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    key_risks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    telemetry_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_used TEXT NOT NULL DEFAULT 'deterministic',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_macro_strategist_briefs_date
    ON macro_strategist_briefs (as_of_date DESC);
