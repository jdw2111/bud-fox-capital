-- =============================================================================
-- Bud Fox Capital — Real Economy & Mid-Cap Cyclicals 200 Pack
-- Flattens S&P 500 large-cap skew across Materials/Chemicals (CC, WLK, OLN...),
-- Mid-Cap Energy/Services, Freight/Industrials, Regionals/BDCs, Homebuilders/Retail,
-- Mid-Cap Staples, Industrial/Specialty REITs, Optical/Mid-Cap Tech, IPPs & Telecom.
-- =============================================================================

INSERT INTO universe_packs (code, name, description, daily_trigger_cap) VALUES
    (
        'real_economy_midcap_200',
        'Real Economy & Mid-Cap Cyclicals 200',
        '200 liquid US real-economy mid-cap & cyclical bellwethers across Chemicals (CC), Metals, E&P/Oilfield Services, Freight/Building Products, Regional Banks/BDCs, Homebuilders/Retail, Food Distributors, Industrial REITs, Optical/Semis & Utilities',
        12
    )
ON CONFLICT (code) DO UPDATE
SET name = EXCLUDED.name,
    description = EXCLUDED.description,
    daily_trigger_cap = EXCLUDED.daily_trigger_cap;

-- Enable for all broad-equity user profiles (those already tracking sp500)
UPDATE user_profiles up
SET universe_packs = (
    SELECT ARRAY(
        SELECT DISTINCT p
        FROM unnest(up.universe_packs || ARRAY['real_economy_midcap_200']) AS p
    )
)
WHERE 'sp500' = ANY(up.universe_packs);

-- Enable for broad-equity automated model portfolios (those already tracking sp500)
UPDATE model_portfolios mp
SET universe_packs = (
    SELECT ARRAY(
        SELECT DISTINCT p
        FROM unnest(mp.universe_packs || ARRAY['real_economy_midcap_200']) AS p
    )
)
WHERE mp.universe_packs IS NOT NULL AND 'sp500' = ANY(mp.universe_packs);
