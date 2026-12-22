-- =============================================================================
-- Bud Fox Capital — Consensus Normalization & Abstention Hygiene (Idempotent)
--
-- Fixes two scoring artifacts:
--   1. Desks that abstain due to N/A data (stance=0 AND confidence < 0.35) no
--      longer dilute active desks in the denominator.
--   2. Denominator uses conviction-weighted (confidence * desk_weight) so a
--      strong 11/15 directional consensus reaches 0.50–0.80 cleanly while
--      requiring >=55% directional desk agreement + Bear Critic + Liquidity.
-- =============================================================================

CREATE OR REPLACE VIEW v_user_consensus_signals AS
WITH eligible_companies AS (
    SELECT DISTINCT up.user_id, c.id AS company_id, c.ticker, c.name, c.sector, c.adv_usd_20d
    FROM user_profiles up
    JOIN universe_pack_members pm ON pm.pack_code = ANY(up.universe_packs)
    JOIN companies c ON c.id = pm.company_id
    WHERE c.is_active
      AND COALESCE(c.adv_usd_20d, 0) >= up.min_adv_usd
      AND (up.include_sectors IS NULL OR cardinality(up.include_sectors) = 0 OR c.sector = ANY(up.include_sectors))
      AND NOT (c.sector = ANY(up.exclude_sectors))
      AND (
          up.exclude_binary_days IS NULL
          OR NOT EXISTS (
              SELECT 1 FROM corporate_events ev
              WHERE ev.company_id = c.id
                AND ev.is_binary
                AND ev.event_date BETWEEN CURRENT_DATE AND (CURRENT_DATE + up.exclude_binary_days)
          )
      )
),
scored AS (
    SELECT
        ec.user_id,
        ec.company_id,
        ec.ticker,
        ec.name,
        ec.sector,
        COUNT(*) AS desks_reporting,
        COUNT(*) FILTER (WHERE fv.stance > 0) AS bullish_desks,
        COUNT(*) FILTER (WHERE fv.stance < 0) AS bearish_desks,
        BOOL_AND(fv.liquidity_ok) AS all_liquidity_ok,
        BOOL_OR(fv.desk_code = 'bear_critic') AS has_bear_critic,
        MIN(fv.stance) FILTER (WHERE fv.desk_code = 'bear_critic') AS bear_critic_stance,
        SUM(
            (fv.stance::NUMERIC / 2.0) * fv.confidence *
            COALESCE((up.desk_weights ->> fv.desk_code)::NUMERIC, dr.default_weight)
        ) AS weighted_num,
        NULLIF(SUM(
            CASE
                WHEN fv.stance = 0 AND fv.confidence < 0.35 THEN 0::NUMERIC
                ELSE fv.confidence * COALESCE((up.desk_weights ->> fv.desk_code)::NUMERIC, dr.default_weight)
            END
        ), 0) AS weighted_den,
        MAX(fv.as_of_ts) AS latest_verdict_ts
    FROM eligible_companies ec
    JOIN user_profiles up ON up.user_id = ec.user_id
    JOIN v_latest_fresh_verdicts fv ON fv.company_id = ec.company_id
    JOIN desk_registry dr ON dr.code = fv.desk_code
    WHERE COALESCE((up.desk_weights ->> fv.desk_code)::NUMERIC, dr.default_weight) > 0
    GROUP BY ec.user_id, ec.company_id, ec.ticker, ec.name, ec.sector
)
SELECT
    s.user_id,
    s.company_id,
    s.ticker,
    s.name,
    s.sector,
    s.desks_reporting,
    s.bullish_desks,
    s.bearish_desks,
    ROUND(COALESCE(s.weighted_num / s.weighted_den, 0), 4) AS consensus_score,
    s.all_liquidity_ok,
    s.has_bear_critic,
    s.bear_critic_stance,
    s.latest_verdict_ts,
    (
        s.desks_reporting >= up.min_desks_reporting
        AND s.all_liquidity_ok
        AND (NOT up.require_bear_critic OR s.has_bear_critic)
        AND GREATEST(s.bullish_desks, s.bearish_desks) >= CEIL(s.desks_reporting * 0.55)
        AND ABS(COALESCE(s.weighted_num / s.weighted_den, 0)) >= up.min_consensus_score
    ) AS qualifies_for_structuring
FROM scored s
JOIN user_profiles up ON up.user_id = s.user_id;

-- Calibrate default structuring threshold on existing seeded profiles (tunable anytime in UI)
UPDATE user_profiles
SET min_consensus_score = 0.480
WHERE min_consensus_score = 0.650;
