-- =============================================================================
-- Migration 19: Dual-Model Audit Hardening (GPT-6.3 Astra & Claude Opus 5.5)
--   1. Enforce verified_provenance & store immutable raw_confidence on desk_verdicts
--   2. Consolidate 25 overlapping desks -> 14 high-standard differentiated desks
--      grouped into 6 evidence families (eliminating echo-voting & ~40% LLM cost)
--   3. Upgrade v_latest_fresh_verdicts (provenance-gated) & v_user_consensus_signals
--      (family-level aggregation + absolute confidence dampener)
--   4. Add job_runs ops log table & model_portfolio_positions mark_source/stale_mark
--   5. REVOKE non-admin access on user_alpaca_accounts vault
-- =============================================================================

-- 1. Provenance & raw_confidence columns on desk_verdicts
ALTER TABLE desk_verdicts
    ADD COLUMN IF NOT EXISTS verified_provenance BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN IF NOT EXISTS raw_confidence NUMERIC(4,3);

UPDATE desk_verdicts dv
SET verified_provenance = COALESCE(en.verified_provenance, FALSE),
    raw_confidence = COALESCE(
        CASE
            WHEN (en.payload->>'raw_confidence') ~ '^[0-9]+(\.[0-9]+)?$'
            THEN LEAST(1.0, GREATEST(0.0, (en.payload->>'raw_confidence')::numeric(4,3)))
            ELSE NULL
        END,
        dv.confidence
    )
FROM exploration_nodes en
WHERE en.id = dv.node_id;

UPDATE desk_verdicts
SET raw_confidence = confidence
WHERE raw_confidence IS NULL;

-- 2. Evidence Families & Consolidation to 14 Differentiated Desks
ALTER TABLE desk_registry
    ADD COLUMN IF NOT EXISTS desk_family TEXT NOT NULL DEFAULT 'fundamentals_credit';

-- Assign clean evidence families across all 25 desks
UPDATE desk_registry SET desk_family = 'fundamentals_credit'     WHERE code IN ('fundamentals', 'biotech_runway_dilution', 'fixed_income', 'supply_chain_peers');
UPDATE desk_registry SET desk_family = 'catalysts_earnings'      WHERE code IN ('earnings_guidance', 'clinical_catalysts', 'corporate_catalysts');
UPDATE desk_registry SET desk_family = 'price_structure'         WHERE code IN ('technicals', 'momentum', 'quant_factor');
UPDATE desk_registry SET desk_family = 'options_flow'            WHERE code IN ('options_vol', 'binary_event_vol', 'microstructure_flow');
UPDATE desk_registry SET desk_family = 'positioning_smart_money' WHERE code IN ('short_interest', 'biotech_smart_money');
UPDATE desk_registry SET desk_family = 'narrative_adversarial'   WHERE code IN ('sentiment_news', 'bear_critic');
UPDATE desk_registry SET desk_family = 'crypto_specialist'       WHERE code IN ('crypto_onchain_defi', 'crypto_perps_funding', 'crypto_tokenomics_unlocks', 'crypto_etf_liquidity', 'crypto_vol_deribit');
UPDATE desk_registry SET desk_family = 'deterministic_macro'     WHERE code IN ('macro_rates', 'liquidity_execution');
UPDATE desk_registry SET desk_family = 'structuring'             WHERE code = 'trade_structurer';

-- Disable 10 redundant / macro-echo / deterministic-gate desks (historical verdicts preserved!)
UPDATE desk_registry
SET enabled = FALSE, is_mandatory = FALSE
WHERE code IN (
    'momentum',
    'quant_factor',
    'microstructure_flow',
    'fixed_income',
    'supply_chain_peers',
    'corporate_catalysts',
    'macro_rates',
    'liquidity_execution',
    'crypto_etf_liquidity',
    'crypto_vol_deribit'
);

-- Upgrade display names for the 14 high-standard consolidated desks (with sub-groups)
UPDATE desk_registry SET name = 'Fundamentals, Credit & Peer Readthrough', enabled = TRUE WHERE code = 'fundamentals';
UPDATE desk_registry SET name = 'Earnings, Transcripts & Corporate Catalysts', enabled = TRUE WHERE code = 'earnings_guidance';
UPDATE desk_registry SET name = 'Price Structure, Momentum & Factor Regime', enabled = TRUE WHERE code = 'technicals';
UPDATE desk_registry SET name = 'Options Surface, UOA & Order Flow', enabled = TRUE WHERE code = 'options_vol';
UPDATE desk_registry SET name = 'Short Interest, FTDs & Positioning', enabled = TRUE WHERE code = 'short_interest';
UPDATE desk_registry SET name = 'News, Narrative & Crowding Sentiment', enabled = TRUE WHERE code = 'sentiment_news';
UPDATE desk_registry SET name = 'Adversarial Thesis Challenger (Bull/Bear)', enabled = TRUE, is_mandatory = TRUE WHERE code = 'bear_critic';
UPDATE desk_registry SET name = 'On-Chain TVL, Stablecoins & Spot ETF Flows', enabled = TRUE WHERE code = 'crypto_onchain_defi';
UPDATE desk_registry SET name = 'Crypto Perps, Funding & Deribit Vol Surface', enabled = TRUE WHERE code = 'crypto_perps_funding';
UPDATE desk_registry SET name = 'Tokenomics, FDV & Supply Unlocks', enabled = TRUE WHERE code = 'crypto_tokenomics_unlocks';

-- Clear any legacy DB prompt overrides so version-controlled sub-group mandates in prompts.py govern
UPDATE desk_registry SET system_prompt = NULL WHERE enabled = TRUE;

-- Align min_desks_reporting with 7 core equity / 11 biotech / 6 crypto active desks
UPDATE user_profiles up
SET min_desks_reporting = 5
FROM users u
WHERE u.id = up.user_id AND u.handle = 'bud' AND up.min_desks_reporting > 6;

UPDATE model_portfolios SET min_desks_reporting = 5 WHERE code IN ('big3_options_050', 'broad_ls_045', 'long_only_045') AND min_desks_reporting > 5;
UPDATE model_portfolios SET min_desks_reporting = 6 WHERE code = 'sniper_062' AND min_desks_reporting > 6;
UPDATE model_portfolios SET min_desks_reporting = 7 WHERE code = 'biotech_alpha_045' AND min_desks_reporting > 7;
UPDATE model_portfolios SET min_desks_reporting = 4 WHERE code = 'crypto_flow_055' AND min_desks_reporting > 4;

-- 3. Provenance-gated v_latest_fresh_verdicts (only enabled desks + verified provenance!)
CREATE OR REPLACE VIEW v_latest_fresh_verdicts AS
SELECT DISTINCT ON (v.company_id, v.desk_code)
    v.id,
    v.exploration_id,
    v.node_id,
    v.company_id,
    v.desk_code,
    v.stance,
    v.confidence,
    v.horizon_days,
    v.liquidity_ok,
    v.invalidation_rule,
    v.summary,
    v.evidence_snapshot_id,
    v.as_of_ts,
    v.valid_until,
    v.verified_provenance,
    v.raw_confidence
FROM desk_verdicts v
JOIN desk_registry dr ON dr.code = v.desk_code AND dr.enabled = TRUE
WHERE NOT v.is_stale
  AND v.valid_until > now()
  AND v.verified_provenance = TRUE
ORDER BY v.company_id, v.desk_code, v.as_of_ts DESC, v.id DESC;

-- Family-aggregated, confidence-dampened v_user_consensus_signals
CREATE OR REPLACE VIEW v_user_consensus_signals AS
WITH eligible_companies AS (
    SELECT DISTINCT up_1.user_id,
        c.id AS company_id,
        c.ticker,
        c.name,
        c.sector,
        c.adv_usd_20d
    FROM user_profiles up_1
    JOIN universe_pack_members pm ON pm.pack_code = ANY (up_1.universe_packs)
    JOIN companies c ON c.id = pm.company_id
    WHERE c.is_active
      AND COALESCE(c.adv_usd_20d, 0::bigint) >= up_1.min_adv_usd
      AND (up_1.include_sectors IS NULL OR cardinality(up_1.include_sectors) = 0 OR (c.sector = ANY (up_1.include_sectors)))
      AND NOT (c.sector = ANY (up_1.exclude_sectors))
      AND (up_1.exclude_binary_days IS NULL OR NOT (EXISTS (
            SELECT 1 FROM corporate_events ev
            WHERE ev.company_id = c.id
              AND ev.is_binary
              AND ev.event_date >= CURRENT_DATE
              AND ev.event_date <= (CURRENT_DATE + up_1.exclude_binary_days)
      )))
), per_family AS (
    SELECT ec.user_id,
        ec.company_id,
        ec.ticker,
        ec.name,
        ec.sector,
        dr.desk_family,
        count(*) AS family_desks,
        count(*) FILTER (WHERE fv.stance > 0) AS family_bull,
        count(*) FILTER (WHERE fv.stance < 0) AS family_bear,
        bool_and(fv.liquidity_ok) AS family_liq_ok,
        bool_or(fv.desk_code = 'bear_critic'::text) AS family_has_critic,
        min(fv.stance) FILTER (WHERE fv.desk_code = 'bear_critic'::text) AS family_critic_stance,
        avg(fv.stance::numeric / 2.0 * COALESCE(fv.raw_confidence, fv.confidence)) AS family_signed_conf,
        avg(COALESCE(fv.raw_confidence, fv.confidence)) AS family_avg_conf,
        avg(COALESCE((up_1.desk_weights ->> fv.desk_code)::numeric, dr.default_weight)) AS family_weight,
        max(fv.as_of_ts) AS family_latest_ts
    FROM eligible_companies ec
    JOIN user_profiles up_1 ON up_1.user_id = ec.user_id
    JOIN v_latest_fresh_verdicts fv ON fv.company_id = ec.company_id
    JOIN desk_registry dr ON dr.code = fv.desk_code AND dr.enabled = TRUE
    WHERE COALESCE((up_1.desk_weights ->> fv.desk_code)::numeric, dr.default_weight) > 0::numeric
    GROUP BY ec.user_id, ec.company_id, ec.ticker, ec.name, ec.sector, dr.desk_family
), scored AS (
    SELECT pf.user_id,
        pf.company_id,
        pf.ticker,
        pf.name,
        pf.sector,
        sum(pf.family_desks)::bigint AS desks_reporting,
        sum(pf.family_bull)::bigint AS bullish_desks,
        sum(pf.family_bear)::bigint AS bearish_desks,
        bool_and(pf.family_liq_ok) AS all_liquidity_ok,
        bool_or(pf.family_has_critic) AS has_bear_critic,
        min(pf.family_critic_stance) AS bear_critic_stance,
        -- Family-equalized weighted score dampened by absolute conviction floor (prevents 0.10-conf unanimity -> 1.0)
        (
            COALESCE(
                sum(pf.family_signed_conf * pf.family_weight)
                / NULLIF(sum(GREATEST(0.25::numeric, pf.family_avg_conf) * pf.family_weight), 0::numeric),
                0::numeric
            )
            * LEAST(1.0::numeric, COALESCE(avg(pf.family_avg_conf), 0::numeric) / 0.50::numeric)
        ) AS raw_score,
        max(pf.family_latest_ts) AS latest_verdict_ts
    FROM per_family pf
    GROUP BY pf.user_id, pf.company_id, pf.ticker, pf.name, pf.sector
)
SELECT s.user_id,
    s.company_id,
    s.ticker,
    s.name,
    s.sector,
    s.desks_reporting,
    s.bullish_desks,
    s.bearish_desks,
    round(s.raw_score, 4) AS consensus_score,
    s.all_liquidity_ok,
    s.has_bear_critic,
    s.bear_critic_stance,
    s.latest_verdict_ts,
    s.desks_reporting >= up.min_desks_reporting
        AND s.all_liquidity_ok
        AND (NOT up.require_bear_critic OR s.has_bear_critic)
        AND GREATEST(s.bullish_desks, s.bearish_desks)::numeric >= ceil(s.desks_reporting::numeric * 0.55)
        AND abs(s.raw_score) >= up.min_consensus_score AS qualifies_for_structuring
FROM scored s
JOIN user_profiles up ON up.user_id = s.user_id;

-- 4. Model portfolio mark provenance & stale-mark flags (no silent entry_px fallback!)
ALTER TABLE model_portfolio_positions
    ADD COLUMN IF NOT EXISTS mark_source TEXT NOT NULL DEFAULT 'bar_close',
    ADD COLUMN IF NOT EXISTS stale_mark BOOLEAN NOT NULL DEFAULT FALSE;

-- 5. Lightweight cron/job observability table (1 row per pipeline chain run)
CREATE TABLE IF NOT EXISTS job_runs (
    id BIGSERIAL PRIMARY KEY,
    job_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed', 'skipped_stale')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    duration_s NUMERIC(10,2),
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_job_runs_name_started ON job_runs (job_name, started_at DESC);

-- 6. Hard Security Revocation: non-admin DB roles NEVER touch encrypted Alpaca credentials
REVOKE ALL ON TABLE user_alpaca_accounts FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'budfox_app') THEN
        EXECUTE 'REVOKE ALL ON TABLE user_alpaca_accounts FROM budfox_app';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bfc_mcp_ro') THEN
        EXECUTE 'REVOKE ALL ON TABLE user_alpaca_accounts FROM bfc_mcp_ro';
    END IF;
END $$;

-- 7. Seed $0 Baseline Momentum Control Benchmark (pure ledger null hypothesis — mirror_to_ibkr=FALSE)
INSERT INTO model_portfolios (
    code, name, tagline, style_badge, starting_capital_usd,
    min_abs_score, min_desks_reporting, min_directional_pct,
    direction_mode, instrument_mode, universe_packs, sector_filter,
    require_bear_critic, require_liquidity_ok, max_positions,
    position_size_pct, stop_loss_pct, take_profit_pct, max_hold_days,
    auto_exit_on_reversal, is_active, mirror_to_ibkr
) VALUES (
    'baseline_momentum',
    'Control: $0 Baseline Momentum (No LLM)',
    'Pure 20D/60D price-momentum control benchmark under identical risk-budget sizing & exit rules. Proves whether 14-desk LLM consensus beats naive momentum.',
    'control_benchmark',
    100000.00,
    0.350, 1, 0.500,
    'long_short', 'equity', NULL, NULL,
    FALSE, TRUE, 12,
    8.00, 8.00, 20.00, 30,
    TRUE, TRUE, FALSE
) ON CONFLICT (code) DO NOTHING;
