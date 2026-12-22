-- Seed the 10th automated Model Portfolio: `smart_money_insiders`
-- Orthogonal factor: Discretionary Form 4 Insider Buys + Multi-Fund Elite 13F Accumulation,
-- gated by Bud Fox AI specialist desks + Bear Critic to filter out value traps.

INSERT INTO model_portfolios (
    code, name, tagline, style_badge, starting_capital_usd,
    min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, universe_packs, sector_filter,
    require_bear_critic, require_liquidity_ok, max_positions,
    position_size_pct, stop_loss_pct, take_profit_pct, max_hold_days,
    auto_exit_on_reversal, is_active
)
VALUES (
    'smart_money_insiders',
    'Smart Money & Insider Conviction (Form 4 + 13F)',
    'Patient 90-day long-only equity book following discretionary open-market Form 4 insider buy clusters and multi-fund Elite 13F accumulation — gated by AI specialist desks & Bear Critic to filter out value traps.',
    'Smart Money · 90D',
    100000.00,
    0.450,
    3,
    0.500,
    'long_only',
    'equity',
    NULL,
    NULL,
    true,
    true,
    12,
    8.00,
    10.00,
    32.00,
    90,
    true,
    true
)
ON CONFLICT (code) DO UPDATE SET
    name = EXCLUDED.name,
    tagline = EXCLUDED.tagline,
    style_badge = EXCLUDED.style_badge,
    direction_mode = EXCLUDED.direction_mode,
    max_positions = EXCLUDED.max_positions,
    position_size_pct = EXCLUDED.position_size_pct,
    stop_loss_pct = EXCLUDED.stop_loss_pct,
    take_profit_pct = EXCLUDED.take_profit_pct,
    max_hold_days = EXCLUDED.max_hold_days,
    is_active = TRUE,
    updated_at = now();
