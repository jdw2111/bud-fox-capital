-- Extend model_portfolios & model_portfolio_positions constraints for Volatility Regime structures
-- and seed the automated `vol_regime_alpha` Volatility Arbitrage paper portfolio.

ALTER TABLE model_portfolios
    DROP CONSTRAINT IF EXISTS model_portfolios_instrument_mode_check;

ALTER TABLE model_portfolios
    ADD CONSTRAINT model_portfolios_instrument_mode_check
    CHECK (instrument_mode = ANY (ARRAY['equity'::text, 'options_preferred'::text, 'vol_options'::text]));

ALTER TABLE model_portfolio_positions
    DROP CONSTRAINT IF EXISTS model_portfolio_positions_structure_kind_check;

ALTER TABLE model_portfolio_positions
    ADD CONSTRAINT model_portfolio_positions_structure_kind_check
    CHECK (structure_kind = ANY (ARRAY[
        'equity_long'::text,
        'equity_short'::text,
        'call_spread'::text,
        'put_spread'::text,
        'collar'::text,
        'iron_condor'::text,
        'calendar_spread'::text,
        'long_straddle'::text
    ]));

INSERT INTO model_portfolios (
    code, name, tagline, style_badge, starting_capital_usd,
    min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, universe_packs, sector_filter,
    require_bear_critic, require_liquidity_ok, max_positions,
    position_size_pct, stop_loss_pct, take_profit_pct, max_hold_days,
    auto_exit_on_reversal, is_active
)
VALUES (
    'vol_regime_alpha',
    'Volatility Regime Alpha (VRP · Condors · Convexity)',
    'Automated multi-sleeve vol book: Rich-Vol Iron Condors (Catalyst Guarded), Cheap-Vol R:R Verticals & Convexity, and Backwardation Event Calendars — all marked to live OPRA quotes.',
    'Vol Arbitrage',
    100000.00,
    0.000,
    1,
    0.000,
    'long_short',
    'vol_options',
    NULL,
    NULL,
    false,
    true,
    12,
    6.00,
    50.00,
    50.00,
    45,
    false,
    true
)
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    tagline = EXCLUDED.tagline,
    style_badge = EXCLUDED.style_badge,
    instrument_mode = EXCLUDED.instrument_mode,
    max_positions = EXCLUDED.max_positions,
    position_size_pct = EXCLUDED.position_size_pct,
    is_active = TRUE,
    updated_at = now();
