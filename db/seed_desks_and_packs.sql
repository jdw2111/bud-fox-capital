-- =============================================================================
-- Bud Fox Capital — Initial Seed: Universe Packs, 15 Core Desks + 4 Biotech
-- Conditional Desks, Trade Structurer, and Starter User Profiles
-- =============================================================================

-- 1. Universe Packs
INSERT INTO universe_packs (code, name, description, daily_trigger_cap) VALUES
    ('sp500',                  'S&P 500',                   'Core US large-cap benchmark (~503 tickers)', 15),
    ('nasdaq100',              'NASDAQ-100',                'Top 100 non-financial NASDAQ equities',       8),
    ('dow30',                  'Dow Jones Industrial 30',   '30 blue-chip industrials (overlaps S&P 500)', 5),
    ('macro_credit_etfs',      'Macro, Sector & Credit ETFs','SPY, QQQ, DIA, VIX, TLT, HYG, LQD, X* sector proxies', 5),
    ('healthcare_biotech_200', 'Healthcare & Biotech 200',  'XBI / IBB clinical & commercial biotech/medtech expansion', 10)
ON CONFLICT (code) DO NOTHING;

-- 2. Specialist Desk Registry (15 Core + 4 Conditional Biotech + Trade Structurer)
INSERT INTO desk_registry (code, name, category, sector_filter, model_tier, default_weight, default_ttl_hrs, is_mandatory) VALUES
    -- Price & Flow Desks (5)
    ('technicals',             'Technicals & Market Structure',  'price_flow',         NULL, 'fast',      1.00,  72, false),
    ('momentum',               'Momentum & Relative Strength',   'price_flow',         NULL, 'fast',      1.00,  72, false),
    ('microstructure_flow',    'Microstructure & Dark Pool Flow','price_flow',         NULL, 'fast',      1.10,  48, false),
    ('short_interest',         'Short Interest & Positioning',   'price_flow',         NULL, 'fast',      0.90, 120, false),
    ('quant_factor',           'Quantitative Multi-Factor',      'price_flow',         NULL, 'fast',      1.00,  72, false),

    -- Fundamental & Credit Desks (5)
    ('fundamentals',           'Fundamentals & Valuation',       'fundamental_credit', NULL, 'reasoning', 1.20, 336, false),
    ('earnings_guidance',      'Earnings & Estimate Revisions',  'fundamental_credit', NULL, 'fast',      1.15, 168, false),
    ('fixed_income',           'Fixed Income & Credit Spreads',  'fundamental_credit', NULL, 'fast',      0.90, 168, false),
    ('supply_chain_peers',     'Supply Chain & Peer Readthrough','fundamental_credit', NULL, 'fast',      0.85, 240, false),
    ('corporate_catalysts',    'Corporate Actions & Insiders',   'fundamental_credit', NULL, 'fast',      0.95, 168, false),

    -- Derivatives, Macro & Risk Desks (5)
    ('options_vol',            'Options & Volatility Surface',   'derivatives_macro',  NULL, 'reasoning', 1.25,  48, false),
    ('macro_rates',            'Macro, Rates & Sector Rotation', 'derivatives_macro',  NULL, 'fast',      0.85, 168, false),
    ('sentiment_news',         'News & Narrative Sentiment',     'derivatives_macro',  NULL, 'fast',      0.80,  48, false),
    ('liquidity_execution',    'Liquidity & Execution Gate',     'derivatives_macro',  NULL, 'fast',      1.00,  48, true),
    ('bear_critic',            'Adversarial Bear Critic',        'risk_critic',        NULL, 'reasoning', 1.50, 120, true),

    -- Domain-Conditional Healthcare & Biotech Desks (fire ONLY on Healthcare / Biotechnology!)
    ('clinical_catalysts',     'Clinical Trials & FDA Catalysts','domain_conditional', ARRAY['Healthcare','Biotechnology'], 'reasoning', 1.80, 168, false),
    ('biotech_runway_dilution','Cash Runway & S-3 Dilution Risk','domain_conditional', ARRAY['Healthcare','Biotechnology'], 'fast',      1.60, 336, false),
    ('biotech_smart_money',    'Biotech Specialist 13F/13D Flow','domain_conditional', ARRAY['Healthcare','Biotechnology'], 'fast',      1.30, 336, false),
    ('binary_event_vol',       'Binary Event Options Implied Move','domain_conditional', ARRAY['Healthcare','Biotechnology'], 'reasoning', 1.25,  48, false),

    -- Tier-3 Portfolio Manager / Trade Structurer (runs after SQL consensus passes)
    ('trade_structurer',       'PM & Trade Structurer',          'structuring',        NULL, 'reasoning', 0.00,  24, false)
ON CONFLICT (code) DO NOTHING;

-- 3. Starter Example Users & Trusted Circle (customize handles/emails after deploy)
WITH u_founder AS (
    INSERT INTO users (handle, display_name, role)
    VALUES ('founder', 'Founder — Big-3 & Options', 'admin')
    ON CONFLICT (handle) DO UPDATE SET display_name = EXCLUDED.display_name
    RETURNING id
),
u_biotech AS (
    INSERT INTO users (handle, display_name, role)
    VALUES ('biotech_partner', 'Partner — Healthcare & Biotech', 'member')
    ON CONFLICT (handle) DO UPDATE SET display_name = EXCLUDED.display_name
    RETURNING id
),
circle AS (
    INSERT INTO user_circles (name, owner_id)
    SELECT 'Bud Fox Core Circle', id FROM u_founder
    RETURNING id
)
INSERT INTO user_circle_members (circle_id, user_id)
SELECT circle.id, u_founder.id FROM circle, u_founder
UNION ALL
SELECT circle.id, u_biotech.id FROM circle, u_biotech
ON CONFLICT DO NOTHING;

-- Founder Profile: Big-3 + Options Spreads (excludes binary FDA catalysts within 14d)
INSERT INTO user_profiles (
    user_id, universe_packs, include_sectors, exclude_sectors,
    allowed_instruments, desk_weights, min_consensus_score, min_desks_reporting,
    min_adv_usd, exclude_binary_days, sharing_default
)
SELECT
    id,
    ARRAY['sp500','nasdaq100','dow30','macro_credit_etfs'],
    NULL,
    ARRAY[]::TEXT[],
    ARRAY['equity','call_spread','put_spread'],
    '{"options_vol": 1.5, "momentum": 1.3, "technicals": 1.2, "fundamentals": 1.2, "bear_critic": 1.5}'::jsonb,
    0.650,
    10,
    50000000,
    14,
    'trusted_circle'
FROM users WHERE handle = 'founder'
ON CONFLICT (user_id) DO NOTHING;

-- Biotech Partner Profile: Healthcare & Biotech 200 (heavy FDA + Runway + 13F weights, Fixed Income = 0)
INSERT INTO user_profiles (
    user_id, universe_packs, include_sectors, exclude_sectors,
    allowed_instruments, desk_weights, min_consensus_score, min_desks_reporting,
    min_adv_usd, exclude_binary_days, sharing_default
)
SELECT
    id,
    ARRAY['healthcare_biotech_200','sp500'],
    ARRAY['Healthcare','Biotechnology'],
    ARRAY[]::TEXT[],
    ARRAY['equity','call_spread','collar'],
    '{"clinical_catalysts": 2.0, "biotech_runway_dilution": 1.8, "biotech_smart_money": 1.5, "binary_event_vol": 1.3, "bear_critic": 1.5, "fixed_income": 0.0}'::jsonb,
    0.600,
    6,
    10000000,
    NULL,
    'trusted_circle'
FROM users WHERE handle = 'biotech_partner'
ON CONFLICT (user_id) DO NOTHING;
