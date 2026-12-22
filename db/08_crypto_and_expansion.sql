-- =============================================================================
-- Bud Fox Capital — Mid-Cap/ADR Expansion Pack + Native 5-Desk Crypto Module
-- =============================================================================

-- 1. Allow desks to exclude specific asset-class sectors (e.g., equity-only desks skip Crypto)
ALTER TABLE desk_registry
    ADD COLUMN IF NOT EXISTS exclude_sectors TEXT[];

-- 2. Extend instruments.kind constraint to support native 'crypto' instruments
ALTER TABLE instruments DROP CONSTRAINT IF EXISTS instruments_kind_check;
ALTER TABLE instruments
    ADD CONSTRAINT instruments_kind_check
    CHECK (kind IN ('equity','option_contract','bond','etf','index','crypto'));

-- 3. Add the 2 new Universe Packs
INSERT INTO universe_packs (code, name, description, daily_trigger_cap) VALUES
    ('growth_adrs_leaders', 'High-Beta Growth, ADRs & Crypto Equities',
     'Liquid mid-cap AI/power/space/fintech leaders, flagship global ADRs (TSM, NVO, BABA, MELI, NU), and Spot BTC/ETH ETFs & miners', 10),
    ('crypto_top_30', 'Crypto Top 30 (L1/L2, DeFi & AI Tokens)',
     'Top 30 liquid crypto assets evaluated by 5 native Crypto desks + 8 asset-agnostic desks (24/7 spot, perps, TVL, unlocks, Deribit vol)', 8)
ON CONFLICT (code) DO NOTHING;

-- 4. Suppress equity-only desks on Crypto so Crypto assets NEVER receive irrelevant 10-K/EPS prompts
UPDATE desk_registry
SET exclude_sectors = ARRAY['Crypto']
WHERE code IN (
    'fundamentals',
    'earnings_guidance',
    'fixed_income',
    'supply_chain_peers',
    'corporate_catalysts',
    'short_interest',
    'options_vol'
);

-- 5. Register 5 Native Crypto Specialist Desks (fire ONLY on sector = 'Crypto')
INSERT INTO desk_registry (
    code, name, category, sector_filter, exclude_sectors,
    model_tier, default_weight, default_ttl_hrs, is_mandatory
) VALUES
(
    'crypto_perps_funding',
    'Crypto Perps, Funding & Positioning',
    'domain_conditional', ARRAY['Crypto'], NULL,
    'fast', 1.35, 24, false
),
(
    'crypto_onchain_defi',
    'On-Chain TVL, Fees & Stablecoin Flow',
    'domain_conditional', ARRAY['Crypto'], NULL,
    'reasoning', 1.40, 72, false
),
(
    'crypto_tokenomics_unlocks',
    'Tokenomics, FDV & Supply Overhang',
    'domain_conditional', ARRAY['Crypto'], NULL,
    'reasoning', 1.30, 168, false
),
(
    'crypto_vol_deribit',
    'Crypto Options & Vol Surface (Deribit)',
    'domain_conditional', ARRAY['Crypto'], NULL,
    'fast', 1.15, 24, false
),
(
    'crypto_etf_liquidity',
    'Spot ETF Flows & Global Liquidity',
    'domain_conditional', ARRAY['Crypto'], NULL,
    'fast', 1.20, 48, false
)
ON CONFLICT (code) DO NOTHING;

-- 6. Enable the new packs in @bud's profile (leave @biotech_partner strictly Healthcare/Biotech focused)
UPDATE user_profiles up
SET universe_packs = (
    SELECT ARRAY(
        SELECT DISTINCT p
        FROM unnest(up.universe_packs || ARRAY['growth_adrs_leaders','crypto_top_30']) AS p
    )
)
FROM users u
WHERE u.id = up.user_id AND u.handle = 'bud';

-- 7. Seed 6th Competing Automated $100K Model Paper Portfolio: Crypto Native Momentum & Flow
INSERT INTO model_portfolios (
    code, name, tagline, style_badge, starting_capital_usd,
    min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, universe_packs, sector_filter,
    require_bear_critic, require_liquidity_ok,
    max_positions, position_size_pct, stop_loss_pct, take_profit_pct, max_hold_days
) VALUES (
    'crypto_flow_055',
    'Crypto Momentum & Flow (0.55+)',
    'Dedicated 24/7 Crypto Top 30 book driven by Perps Funding, On-Chain TVL, Tokenomics, Deribit Vol & Bear Critic.',
    'Crypto 13-Desk',
    100000.00, 0.550, 8, 0.600, 'long_short', 'equity',
    ARRAY['crypto_top_30'], ARRAY['Crypto'],
    true, true, 8, 12.50, 12.00, 35.00, 30
)
ON CONFLICT (code) DO NOTHING;
