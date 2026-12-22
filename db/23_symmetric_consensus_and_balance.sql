-- Migration 23: Symmetric Stance Intensity & Adversarial Challenger Brake
-- Fixes two structural short-skew biases discovered on Day 1 of live real-time paper trading:
--   1. `stance / 2.0` compressed normal Bullish (+1) verdicts to 0.50, making it mathematically
--      impossible for unanimous +1 longs to clear +0.45 once the contrarian `bear_critic` reported.
--      Replaced with symmetric intensity: +/-1 -> +/-0.78, +/-2 -> +/-1.00, 0 -> 0.00.
--   2. `bear_critic` (weight 1.50) previously averaged directly into directional votes, acting as
--      an accelerator on shorts while suppressing longs. Separated into a pure symmetric
--      adversarial BRAKE: reduces conviction up to 35% ONLY when opposing specialist consensus,
--      and NEVER inflates/accelerates conviction when agreeing.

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
), weighted_verdicts AS (
    SELECT ec.user_id,
        ec.company_id,
        ec.ticker,
        ec.name,
        ec.sector,
        fv.desk_code,
        dr.desk_family,
        fv.stance,
        CASE fv.stance
            WHEN  2 THEN  1.00::numeric
            WHEN  1 THEN  0.78::numeric
            WHEN -1 THEN -0.78::numeric
            WHEN -2 THEN -1.00::numeric
            ELSE 0.00::numeric
        END AS stance_intensity,
        COALESCE(fv.raw_confidence, fv.confidence) AS eff_conf,
        COALESCE((up_1.desk_weights ->> fv.desk_code)::numeric, dr.default_weight) AS eff_weight,
        fv.liquidity_ok,
        fv.as_of_ts
    FROM eligible_companies ec
    JOIN user_profiles up_1 ON up_1.user_id = ec.user_id
    JOIN v_latest_fresh_verdicts fv ON fv.company_id = ec.company_id
    JOIN desk_registry dr ON dr.code = fv.desk_code AND dr.enabled = TRUE
    WHERE COALESCE((up_1.desk_weights ->> fv.desk_code)::numeric, dr.default_weight) > 0::numeric
), spec_families AS (
    SELECT user_id,
        company_id,
        ticker,
        name,
        sector,
        desk_family,
        count(*) AS family_desks,
        count(*) FILTER (WHERE stance > 0) AS family_bull,
        count(*) FILTER (WHERE stance < 0) AS family_bear,
        bool_and(liquidity_ok) AS family_liq_ok,
        avg(stance_intensity * eff_conf) AS family_signed_conf,
        avg(eff_conf) AS family_avg_conf,
        avg(eff_weight) AS family_weight,
        max(as_of_ts) AS family_latest_ts
    FROM weighted_verdicts
    WHERE desk_code <> 'bear_critic'::text
    GROUP BY user_id, company_id, ticker, name, sector, desk_family
), spec_agg AS (
    SELECT user_id,
        company_id,
        ticker,
        name,
        sector,
        sum(family_desks)::bigint AS spec_desks,
        sum(family_bull)::bigint AS spec_bull,
        sum(family_bear)::bigint AS spec_bear,
        bool_and(family_liq_ok) AS spec_liq_ok,
        (
            COALESCE(
                sum(family_signed_conf * family_weight)
                / NULLIF(sum(GREATEST(0.25::numeric, family_avg_conf) * family_weight), 0::numeric),
                0::numeric
            )
            * LEAST(1.0::numeric, COALESCE(avg(family_avg_conf), 0::numeric) / 0.50::numeric)
        ) AS spec_score,
        max(family_latest_ts) AS spec_latest_ts
    FROM spec_families
    GROUP BY user_id, company_id, ticker, name, sector
), critic_agg AS (
    SELECT user_id,
        company_id,
        min(stance) AS bear_critic_stance,
        avg(abs(stance_intensity)) AS critic_abs_int,
        avg(eff_conf) AS critic_conf,
        avg(eff_weight) AS critic_weight,
        bool_and(liquidity_ok) AS critic_liq_ok,
        max(as_of_ts) AS critic_latest_ts
    FROM weighted_verdicts
    WHERE desk_code = 'bear_critic'::text
    GROUP BY user_id, company_id
), scored AS (
    SELECT sa.user_id,
        sa.company_id,
        sa.ticker,
        sa.name,
        sa.sector,
        (sa.spec_desks + CASE WHEN ca.bear_critic_stance IS NOT NULL THEN 1 ELSE 0 END)::bigint AS desks_reporting,
        sa.spec_desks,
        (sa.spec_bull + CASE WHEN COALESCE(ca.bear_critic_stance, 0) > 0 THEN 1 ELSE 0 END)::bigint AS bullish_desks,
        (sa.spec_bear + CASE WHEN COALESCE(ca.bear_critic_stance, 0) < 0 THEN 1 ELSE 0 END)::bigint AS bearish_desks,
        sa.spec_bull,
        sa.spec_bear,
        (sa.spec_liq_ok AND COALESCE(ca.critic_liq_ok, TRUE)) AS all_liquidity_ok,
        (ca.bear_critic_stance IS NOT NULL) AS has_bear_critic,
        ca.bear_critic_stance,
        -- Symmetric adversarial BRAKE: dampens conviction ONLY when critic opposes specialist consensus
        CASE
            WHEN ca.bear_critic_stance IS NOT NULL
                 AND ((sa.spec_score > 0::numeric AND ca.bear_critic_stance < 0)
                      OR (sa.spec_score < 0::numeric AND ca.bear_critic_stance > 0))
            THEN sa.spec_score * (
                1.0::numeric - LEAST(
                    0.35::numeric,
                    0.25::numeric * ca.critic_abs_int * ca.critic_conf * LEAST(1.5::numeric, ca.critic_weight / 1.50::numeric)
                )
            )
            ELSE sa.spec_score
        END AS raw_score,
        GREATEST(sa.spec_latest_ts, COALESCE(ca.critic_latest_ts, sa.spec_latest_ts)) AS latest_verdict_ts
    FROM spec_agg sa
    LEFT JOIN critic_agg ca
           ON ca.user_id = sa.user_id AND ca.company_id = sa.company_id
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
        AND GREATEST(s.spec_bull, s.spec_bear)::numeric >= ceil(GREATEST(1, s.spec_desks)::numeric * 0.55)
        AND abs(s.raw_score) >= up.min_consensus_score AS qualifies_for_structuring
FROM scored s
JOIN user_profiles up ON up.user_id = s.user_id;

GRANT SELECT ON v_user_consensus_signals TO budfox_app;
