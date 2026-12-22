-- Migration 22: Regime-Conditioned Meta-Weighter (Self-Improvement Engine v2)
-- Adds `desk_regime_calibration` for hierarchical empirical-Bayes weights over
-- (desk, macro_regime, sector_group, model_provider) + 15-year walk-forward
-- quantitative bootstrap priors, and seeds the `meta_adaptive_shadow` model
-- portfolio to race Regime-Conditioned Weights head-to-head against static weights.

CREATE TABLE IF NOT EXISTS desk_regime_calibration (
    id                  BIGSERIAL PRIMARY KEY,
    as_of_date          DATE NOT NULL DEFAULT CURRENT_DATE,
    source_kind         TEXT NOT NULL DEFAULT 'live_forward'
                        CHECK (source_kind IN ('walkforward_15y', 'live_forward', 'blended')),
    desk_code           TEXT NOT NULL REFERENCES desk_registry(code) ON DELETE CASCADE,
    regime_bucket       TEXT NOT NULL,
    sector_group        TEXT NOT NULL DEFAULT 'all',
    model_provider      TEXT NOT NULL DEFAULT 'all',
    sample_count        INTEGER NOT NULL DEFAULT 0,
    hit_rate            NUMERIC(6,4),
    avg_excess_ret_pct  NUMERIC(8,4),
    info_coeff          NUMERIC(6,4),
    brier_score         NUMERIC(6,4),
    max_corr_peer       TEXT,
    max_corr_value      NUMERIC(5,3),
    corr_discount       NUMERIC(5,3) NOT NULL DEFAULT 1.000,
    prior_weight        NUMERIC(5,2) NOT NULL DEFAULT 1.00,
    bootstrap_weight    NUMERIC(5,2),
    learned_weight      NUMERIC(5,2) NOT NULL DEFAULT 1.00,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider)
);

CREATE INDEX IF NOT EXISTS idx_drc_lookup
    ON desk_regime_calibration (source_kind, regime_bucket, as_of_date DESC);

CREATE INDEX IF NOT EXISTS idx_drc_desk_date
    ON desk_regime_calibration (desk_code, as_of_date DESC);

-- Dedicated A/B Shadow Model Portfolio: identical rules to `broad_ls_045`,
-- except consensus scoring uses active Regime-Conditioned Meta-Weights.
INSERT INTO model_portfolios (
    code, name, tagline, style_badge,
    starting_capital_usd, min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, require_bear_critic, require_liquidity_ok,
    max_positions, position_size_pct, stop_loss_pct, take_profit_pct,
    max_hold_days, auto_exit_on_reversal, is_active
) VALUES (
    'meta_adaptive_shadow',
    'Shadow: Regime-Adaptive Meta-Weights (0.45+)',
    'Controlled A/B race vs Broad Consensus Long/Short — identical rules, dynamically weighted by current macro regime & 15Y walk-forward + live IC.',
    'meta_adaptive',
    100000.00, 0.450, 5, 0.580,
    'long_short', 'equity', TRUE, TRUE,
    15, 6.50, 8.00, 20.00,
    45, TRUE, TRUE
)
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    tagline = EXCLUDED.tagline,
    style_badge = EXCLUDED.style_badge,
    is_active = TRUE;

GRANT SELECT ON desk_regime_calibration TO budfox_app;
