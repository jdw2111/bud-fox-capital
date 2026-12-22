"""Automated Model Paper Portfolios Engine.

Runs multiple competing rule-based paper portfolios side by side (different
consensus thresholds, Long/Short vs. Long-Only, Equity vs. 30-60D Options
Spreads, Big-3 vs. Healthcare/Biotech 200), auto-entering the highest-conviction
fresh consensus ideas, marking every open position live against TimescaleDB
closes, enforcing stop-loss / take-profit / reversal / max-hold exits, and
recording daily NAV vs. SPY history.
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence

from bfc.agents.consensus import (
    ConsensusEvaluator,
    fetch_latest_option_liquidity,
    validate_vertical_spread_economics,
)
from bfc.db import Database
from bfc.ops.risk import _load_pair_correlations, check_entry_guardrails

log = logging.getLogger("bfc.model_portfolios")

OPTION_STRUCTURES = ("call_spread", "put_spread", "iron_condor", "calendar_spread", "long_straddle")


def stance_to_intensity(stance: int) -> float:
    """Symmetric conviction intensity map (+/-1 -> +/-0.78, +/-2 -> +/-1.00, 0 -> 0.0)."""
    s = int(stance)
    if s >= 2:
        return 1.00
    if s == 1:
        return 0.78
    if s == -1:
        return -0.78
    if s <= -2:
        return -1.00
    return 0.0


def apply_symmetric_critic_brake(
    spec_score: float,
    critic_stance: int | None,
    critic_conf: float | None,
    critic_weight: float = 1.50,
) -> float:
    """Pure symmetric adversarial BRAKE: dampens conviction ONLY when opposing specialist consensus.

    Never inflates or accelerates a directional call when the critic agrees with specialists.
    """
    if critic_stance is None or critic_stance == 0 or spec_score == 0:
        return round(float(spec_score), 4)
    opposes = (spec_score > 0 and critic_stance < 0) or (spec_score < 0 and critic_stance > 0)
    if not opposes:
        return round(float(spec_score), 4)
    abs_int = abs(stance_to_intensity(int(critic_stance)))
    conf = max(0.0, min(1.0, float(critic_conf or 0.5)))
    w_factor = min(1.5, max(0.0, float(critic_weight)) / 1.50)
    penalty = min(0.35, 0.25 * abs_int * conf * w_factor)
    return round(float(spec_score) * (1.0 - penalty), 4)


def check_long_short_side_cap(
    *,
    direction_mode: str,
    candidate_direction: str,
    open_positions: Sequence[Mapping[str, Any]],
    max_positions: int,
    max_side_pct: float = 0.60,
) -> tuple[bool, str | None]:
    """Prevents long/short model portfolios from concentrating >60% of slots on one side."""
    if direction_mode != "long_short":
        return True, None
    cap = max(1, int(math.ceil(max(1, int(max_positions)) * float(max_side_pct))))
    same_side = sum(1 for p in open_positions if str(p.get("direction") or "") == candidate_direction)
    if same_side >= cap:
        return False, f"long_short_side_cap: {same_side}/{cap} {candidate_direction} slots full"
    return True, None


def compute_risk_budget_allocation(
    *,
    nav_usd: float,
    cash_usd: float,
    capital_cap_pct: float,
    stop_loss_pct: float,
    structure_kind: str,
    sector: str = "",
    size_multiplier: float = 1.0,
) -> float:
    """Sizes every position by risk budget rather than raw notional.

    Prevents the 12.5x risk mismatch where an 8% equity slot (8% stop -> 0.64% NAV risk)
    had the same dollar allocation as an 8% debit spread (100% debit loss -> 8.0% NAV risk).
    """
    if nav_usd <= 0 or cash_usd <= 0:
        return 0.0
    cap_usd = nav_usd * (float(capital_cap_pct) / 100.0) * float(size_multiplier)
    # Target per-trade NAV risk budget anchored to equity sleeve risk (typically 0.5% - 1.5% NAV)
    risk_budget_pct = max(0.35, min(1.5, float(capital_cap_pct) * (float(stop_loss_pct) / 100.0)))
    risk_usd = nav_usd * (risk_budget_pct / 100.0) * float(size_multiplier)

    if structure_kind in OPTION_STRUCTURES:
        # Defined-risk option structure (debit paid or credit max-risk collateral) can lose 100% of max risk
        loss_frac = 1.0
    elif sector in ("Biotechnology", "Healthcare") and float(stop_loss_pct) < 20.0:
        # Conservative binary gap allowance for biotech equities
        loss_frac = 0.25
    else:
        loss_frac = max(0.04, float(stop_loss_pct) / 100.0)

    alloc = min(cash_usd, cap_usd, risk_usd / loss_frac)
    return round(max(0.0, alloc), 2)


def compute_position_pnl(
    *,
    entry_px: float,
    mark_px: float,
    direction: str,
    structure_kind: str,
    structure_spec: dict[str, Any] | None,
    allocated_usd: float,
    stop_loss_pct: float,
    spread_mark_value: float | None = None,
) -> tuple[float, float, float]:
    """Computes (return_pct, pnl_usd, r_multiple) for equities or quote-marked option spreads.

    Option spreads are NEVER marked with a synthetic linear formula: they require real
    `spread_mark_value` from `options_chain_snapshots` (long bid - short ask or mid).
    """
    if entry_px <= 0 or allocated_usd <= 0:
        return 0.0, 0.0, 0.0

    spec = structure_spec or {}
    if structure_kind == "iron_condor" and spec.get("net_credit") and spec.get("max_risk_per_share"):
        credit = float(spec["net_credit"])
        max_risk = float(spec["max_risk_per_share"])
        if credit <= 0 or max_risk <= 0 or spread_mark_value is None:
            return 0.0, 0.0, 0.0
        # For Iron Condor, spread_mark_value = conservative cost-to-close per share
        cost_to_close = max(0.0, float(spread_mark_value))
        pnl_per_share = max(-max_risk, min(credit, credit - cost_to_close))
        ret_pct = round((pnl_per_share / max_risk) * 100.0, 2)
        pnl_usd = round(allocated_usd * (ret_pct / 100.0), 2)
        r_mult = round(ret_pct / 100.0, 2)
        return ret_pct, pnl_usd, r_mult

    if structure_kind in ("calendar_spread", "long_straddle") and spec.get("net_debit"):
        debit = float(spec["net_debit"])
        if debit <= 0 or spread_mark_value is None:
            return 0.0, 0.0, 0.0
        val = max(0.0, float(spread_mark_value))
        ret_pct = round(max(-100.0, min(400.0, ((val / debit) - 1.0) * 100.0)), 2)
        pnl_usd = round(allocated_usd * (ret_pct / 100.0), 2)
        r_mult = round(ret_pct / 100.0, 2)
        return ret_pct, pnl_usd, r_mult

    if structure_kind in ("call_spread", "put_spread") and spec.get("net_debit") and spec.get("width"):
        debit = float(spec["net_debit"])
        width = float(spec["width"])
        if debit <= 0 or spread_mark_value is None:
            return 0.0, 0.0, 0.0
        max_profit = max(0.01, width - debit)
        max_ret_pct = (max_profit / debit) * 100.0
        clamped_val = max(0.0, min(width, float(spread_mark_value)))
        spread_ret_pct = ((clamped_val / debit) - 1.0) * 100.0
        ret_pct = round(max(-100.0, min(max_ret_pct, spread_ret_pct)), 2)
        pnl_usd = round(allocated_usd * (ret_pct / 100.0), 2)
        # For debit spreads, 1R = 100% of initial max loss (full debit at risk)
        r_mult = round(ret_pct / 100.0, 2)
        return ret_pct, pnl_usd, r_mult

    if mark_px <= 0:
        return 0.0, 0.0, 0.0
    raw_eq_pct = ((mark_px / entry_px) - 1.0) * 100.0
    dir_eq_pct = -raw_eq_pct if direction == "bearish" else raw_eq_pct
    ret_pct = round(dir_eq_pct, 2)
    pnl_usd = round(allocated_usd * (ret_pct / 100.0), 2)
    r_mult = round(ret_pct / max(1.0, float(stop_loss_pct)), 2)
    return ret_pct, pnl_usd, r_mult


def evaluate_exit_trigger(
    *,
    entry_px: float,
    mark_px: float,
    direction: str,
    stop_loss_pct: float,
    take_profit_pct: float,
    days_held: float,
    max_hold_days: int,
    auto_exit_on_reversal: bool,
    current_consensus_score: float | None,
    structure_kind: str = "equity_long",
    spread_ret_pct: float | None = None,
    spread_max_ret_pct: float | None = None,
    min_leg_dte: int | None = None,
) -> str | None:
    """Deterministic risk & exit rule evaluator (supports vertical spreads, iron condors, calendars & DTE<=5 exit)."""
    if structure_kind == "iron_condor":
        if min_leg_dte is not None and min_leg_dte <= 5:
            return "expiry_management_dte5"
        if spread_ret_pct is not None and spread_max_ret_pct is not None and spread_max_ret_pct > 0:
            # Institutional Iron Condor rule: harvest at 50% of max credit; stop at -100% of credit (after >= 1D held)
            if spread_ret_pct >= (0.50 * spread_max_ret_pct):
                return "vol_take_profit_50pct"
            if days_held >= 1.0 and spread_ret_pct <= -(1.00 * spread_max_ret_pct):
                return "vol_stop_loss_2x_credit"
        if days_held >= max_hold_days:
            return "max_hold_days"
        return None

    if structure_kind in ("calendar_spread", "long_straddle"):
        if min_leg_dte is not None and min_leg_dte <= 5:
            return "expiry_management_dte5"
        if spread_ret_pct is not None:
            tp_thr = 45.0 if structure_kind == "calendar_spread" else 75.0
            if days_held >= 1.0 and spread_ret_pct <= -45.0:
                return "vol_stop_loss"
            if spread_ret_pct >= tp_thr:
                return "vol_take_profit"
        if days_held >= max_hold_days:
            return "max_hold_days"
        return None

    if structure_kind in ("call_spread", "put_spread"):
        if min_leg_dte is not None and min_leg_dte <= 5:
            return "expiry_management_dte5"
        if spread_ret_pct is not None:
            if spread_ret_pct <= -50.0:
                return "spread_stop_loss"
            if spread_max_ret_pct is not None and spread_max_ret_pct > 0 and spread_ret_pct >= (0.80 * spread_max_ret_pct):
                return "spread_take_profit"
        if days_held >= max_hold_days:
            return "max_hold_days"
        if auto_exit_on_reversal and current_consensus_score is not None:
            if direction == "bullish" and current_consensus_score <= -0.25:
                return "consensus_reversal"
            if direction == "bearish" and current_consensus_score >= 0.25:
                return "consensus_reversal"
        return None

    if entry_px <= 0 or mark_px <= 0:
        return None
    raw_pct = ((mark_px / entry_px) - 1.0) * 100.0
    dir_pct = -raw_pct if direction == "bearish" else raw_pct

    if dir_pct <= -abs(stop_loss_pct):
        return "stop_loss"
    if dir_pct >= abs(take_profit_pct):
        return "take_profit"
    if days_held >= max_hold_days:
        return "max_hold_days"
    if auto_exit_on_reversal and current_consensus_score is not None:
        if direction == "bullish" and current_consensus_score <= -0.25:
            return "consensus_reversal"
        if direction == "bearish" and current_consensus_score >= 0.25:
            return "consensus_reversal"
    return None


def _lookup_spread_mark(
    conn,
    company_id: int,
    structure_spec: dict[str, Any] | None,
    *,
    structure_kind: str = "call_spread",
) -> tuple[float | None, int | None, str]:
    """Marks any 2-leg or 4-leg option structure (verticals, iron condors, calendars, straddles) from live quotes.

    Returns:
      - For debit structures (`call_spread`, `put_spread`, `calendar_spread`, `long_straddle`): net liquidation value.
      - For credit structures (`iron_condor`): conservative cost-to-close per share.
      - Plus (min_leg_dte, mark_source).
    """
    spec = structure_spec or {}
    legs = spec.get("legs") or []
    if len(legs) not in (2, 4):
        return None, None, "unpriced_option"

    today = date.today()
    dtes: list[int] = []
    exp_dates: set[str] = set()
    strikes_set: set[float] = set()
    for l in legs:
        exp_raw = str(l.get("expiry") or "")[:10]
        if exp_raw:
            exp_dates.add(exp_raw)
            try:
                exp_d = date.fromisoformat(exp_raw)
                dtes.append((exp_d - today).days)
            except Exception:  # noqa: BLE001
                pass
        try:
            strikes_set.add(float(l["strike"]))
        except Exception:  # noqa: BLE001
            return None, None, "unpriced_option"
    min_dte = min(dtes) if dtes else None
    if not exp_dates or not strikes_set:
        return None, min_dte, "unpriced_option"

    rows = conn.execute(
        """
        SELECT DISTINCT ON (expiry_date, option_right, strike)
               expiry_date::text AS exp_str,
               option_right,
               strike::float8 AS strike,
               bid::float8 AS bid,
               ask::float8 AS ask,
               last_price::float8 AS last_price
        FROM options_chain_snapshots
        WHERE company_id = %s
          AND ts >= now() - INTERVAL '7 days'
          AND expiry_date = ANY(%s::date[])
          AND strike = ANY(%s::numeric[])
        ORDER BY expiry_date, option_right, strike, ts DESC
        """,
        (company_id, list(exp_dates), list(strikes_set)),
    ).fetchall()

    q_map: dict[tuple[str, str, float], dict[str, Any]] = {}
    for r in rows:
        rk = "C" if str(r["option_right"]).upper().startswith("C") else "P"
        q_map[(str(r["exp_str"])[:10], rk, round(float(r["strike"]), 4))] = dict(r)

    used_mid = False
    is_credit_struct = structure_kind == "iron_condor"
    # Multi-leg vol structures (4-leg condors, calendars, straddles) are entered & marked at composite mid
    # to avoid crossing 4 wide after-hours bid/ask quotes simultaneously; 2-leg verticals keep conservative liq mark.
    use_composite_mid = structure_kind in ("iron_condor", "calendar_spread", "long_straddle")
    net_val = 0.0
    for l in legs:
        exp_s = str(l.get("expiry") or "")[:10]
        rk = "C" if str(l.get("right") or "").upper().startswith("C") else "P"
        k_val = round(float(l["strike"]), 4)
        q = q_map.get((exp_s, rk, k_val))
        if not q:
            return None, min_dte, "stale_option"
        bid = float(q.get("bid") or 0.0)
        ask = float(q.get("ask") or 0.0)
        lp = float(q.get("last_price") or 0.0)
        mid = ((bid + ask) / 2.0) if (bid > 0 and ask > 0) else max(bid, ask, lp, 0.0)
        if mid <= 0 and ask <= 0:
            return None, min_dte, "stale_option"
        side = str(l.get("side") or "BUY").upper()
        if use_composite_mid:
            used_mid = True
            if is_credit_struct:
                net_val += mid if side == "SELL" else -mid
            else:
                net_val += mid if side == "BUY" else -mid
        elif is_credit_struct:
            if side == "SELL":
                px = ask if ask > 0 else mid
                net_val += px
            else:
                if bid > 0:
                    px = bid
                else:
                    px = mid
                    used_mid = True
                net_val -= px
        else:
            if side == "BUY":
                if bid > 0:
                    px = bid
                else:
                    px = mid
                    used_mid = True
                net_val += px
            else:
                px = ask if ask > 0 else mid
                net_val -= px

    return round(max(0.0, net_val), 2), min_dte, ("option_quote_mid" if used_mid else "option_quote_liq")


def _load_betas_vs_spy(conn, company_ids: list[int]) -> dict[int, float]:
    """Computes trailing 60-day beta vs SPY from existing daily bars for portfolio net-beta capping."""
    if not company_ids:
        return {}
    spy = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
    if not spy:
        return {}
    spy_id = int(spy["id"])
    all_ids = list({spy_id, *company_ids})
    rows = conn.execute(
        """
        WITH daily AS (
            SELECT company_id, ts::date AS d, last(close, ts)::float8 AS close
            FROM market_bars_1m
            WHERE company_id = ANY(%s) AND ts >= now() - INTERVAL '110 days'
            GROUP BY 1, 2
        )
        SELECT company_id, d, close
        FROM daily
        ORDER BY company_id, d ASC
        """,
        (all_ids,),
    ).fetchall()
    series: dict[int, dict[Any, float]] = {}
    for r in rows:
        series.setdefault(int(r["company_id"]), {})[r["d"]] = float(r["close"])

    spy_pts = series.get(spy_id) or {}
    spy_dates = sorted(spy_pts.keys())
    if len(spy_dates) < 20:
        return {}
    spy_rets: dict[Any, float] = {}
    for i in range(1, len(spy_dates)):
        p0, p1 = spy_pts[spy_dates[i - 1]], spy_pts[spy_dates[i]]
        if p0 > 0:
            spy_rets[spy_dates[i]] = (p1 / p0) - 1.0

    betas: dict[int, float] = {}
    for cid in company_ids:
        pts = series.get(cid) or {}
        ds = sorted(pts.keys())
        pairs: list[tuple[float, float]] = []
        for i in range(1, len(ds)):
            d1 = ds[i]
            if d1 in spy_rets and pts[ds[i - 1]] > 0:
                pairs.append(((pts[d1] / pts[ds[i - 1]]) - 1.0, spy_rets[d1]))
        pairs = pairs[-60:]
        if len(pairs) < 15:
            betas[cid] = 1.0
            continue
        mx = sum(a for a, _ in pairs) / len(pairs)
        my = sum(b for _, b in pairs) / len(pairs)
        var_y = sum((b - my) ** 2 for _, b in pairs)
        if var_y <= 1e-10:
            betas[cid] = 1.0
            continue
        cov = sum((a - mx) * (b - my) for a, b in pairs)
        betas[cid] = round(max(0.2, min(3.0, cov / var_y)), 2)
    return betas


def _compute_global_consensus_signals(
    conn,
    *,
    desk_weights_override: dict[str, float] | None = None,
) -> dict[int, dict[str, Any]]:
    """Computes symmetric, family-equalized specialist consensus with adversarial `bear_critic` brake.

    Matches `v_user_consensus_signals` (Migration 23):
      - Symmetric stance intensity: +/-1 -> +/-0.78, +/-2 -> +/-1.00, 0 -> 0.00.
      - Specialist desks (`desk_code <> 'bear_critic'`) set the directional score.
      - `bear_critic` acts strictly as a symmetric adversarial BRAKE (up to -35% dampening
        when opposing specialist consensus; NEVER accelerates or piles onto either side).
    """
    override_json = json.dumps(desk_weights_override or {})
    rows = conn.execute(
        """
        WITH weighted_verdicts AS (
            SELECT
                fv.company_id,
                c.ticker,
                c.name,
                c.sector,
                fv.desk_code,
                dr.desk_family,
                fv.stance,
                CASE fv.stance
                    WHEN  2 THEN  1.00::float8
                    WHEN  1 THEN  0.78::float8
                    WHEN -1 THEN -0.78::float8
                    WHEN -2 THEN -1.00::float8
                    ELSE 0.00::float8
                END AS stance_intensity,
                COALESCE(fv.raw_confidence, fv.confidence)::float8 AS eff_conf,
                COALESCE((%s::jsonb ->> fv.desk_code)::float8, dr.default_weight::float8) AS eff_weight,
                fv.liquidity_ok
            FROM v_latest_fresh_verdicts fv
            JOIN companies c ON c.id = fv.company_id
            JOIN desk_registry dr ON dr.code = fv.desk_code
            WHERE c.is_active AND NOT c.is_etf
              AND dr.enabled AND dr.category <> 'structuring'
              AND COALESCE((%s::jsonb ->> fv.desk_code)::float8, dr.default_weight::float8) > 0.0
        ),
        spec_families AS (
            SELECT
                company_id,
                ticker,
                name,
                sector,
                desk_family,
                COUNT(*) AS family_desks,
                COUNT(*) FILTER (WHERE stance > 0) AS family_bull,
                COUNT(*) FILTER (WHERE stance < 0) AS family_bear,
                BOOL_AND(liquidity_ok) AS family_liq_ok,
                AVG(stance_intensity * eff_conf) AS family_signed_conf,
                AVG(eff_conf) AS family_avg_conf,
                AVG(eff_weight) AS family_weight
            FROM weighted_verdicts
            WHERE desk_code <> 'bear_critic'
            GROUP BY company_id, ticker, name, sector, desk_family
        ),
        spec_agg AS (
            SELECT
                company_id,
                ticker,
                name,
                sector,
                SUM(family_desks)::int AS spec_desks,
                SUM(family_bull)::int AS spec_bull,
                SUM(family_bear)::int AS spec_bear,
                BOOL_AND(family_liq_ok) AS spec_liq_ok,
                (
                    COALESCE(
                        SUM(family_signed_conf * family_weight)
                        / NULLIF(SUM(GREATEST(0.25, family_avg_conf) * family_weight), 0.0),
                        0.0
                    )
                    * LEAST(1.0, COALESCE(AVG(family_avg_conf), 0.0) / 0.50)
                ) AS spec_score
            FROM spec_families
            GROUP BY company_id, ticker, name, sector
        ),
        critic_agg AS (
            SELECT
                company_id,
                MIN(stance) AS bear_critic_stance,
                AVG(ABS(stance_intensity)) AS critic_abs_int,
                AVG(eff_conf) AS critic_conf,
                AVG(eff_weight) AS critic_weight,
                BOOL_AND(liquidity_ok) AS critic_liq_ok
            FROM weighted_verdicts
            WHERE desk_code = 'bear_critic'
            GROUP BY company_id
        ),
        packs AS (
            SELECT company_id, ARRAY_AGG(DISTINCT pack_code) AS pack_codes
            FROM universe_pack_members
            GROUP BY company_id
        ),
        latest_px AS (
            SELECT DISTINCT ON (company_id) company_id, close::float8 AS close, ts AS close_ts
            FROM market_bars_1m
            ORDER BY company_id, ts DESC
        )
        SELECT
            sa.company_id,
            sa.ticker,
            sa.name,
            sa.sector,
            COALESCE(p.pack_codes, ARRAY[]::text[]) AS pack_codes,
            px.close AS latest_close,
            px.close_ts AS latest_close_ts,
            (sa.spec_desks + CASE WHEN ca.bear_critic_stance IS NOT NULL THEN 1 ELSE 0 END)::int AS desks_reporting,
            sa.spec_desks,
            (sa.spec_bull + CASE WHEN COALESCE(ca.bear_critic_stance, 0) > 0 THEN 1 ELSE 0 END)::int AS bullish_desks,
            (sa.spec_bear + CASE WHEN COALESCE(ca.bear_critic_stance, 0) < 0 THEN 1 ELSE 0 END)::int AS bearish_desks,
            sa.spec_bull,
            sa.spec_bear,
            (ca.bear_critic_stance IS NOT NULL) AS has_bear_critic,
            (sa.spec_liq_ok AND COALESCE(ca.critic_liq_ok, TRUE)) AS all_liquidity_ok,
            ROUND(
                (
                    CASE
                        WHEN ca.bear_critic_stance IS NOT NULL
                             AND ((sa.spec_score > 0 AND ca.bear_critic_stance < 0)
                                  OR (sa.spec_score < 0 AND ca.bear_critic_stance > 0))
                        THEN sa.spec_score * (
                            1.0 - LEAST(
                                0.35,
                                0.25 * ca.critic_abs_int * ca.critic_conf * LEAST(1.5, ca.critic_weight / 1.50)
                            )
                        )
                        ELSE sa.spec_score
                    END
                )::NUMERIC,
                4
            )::float8 AS consensus_score
        FROM spec_agg sa
        LEFT JOIN critic_agg ca ON ca.company_id = sa.company_id
        LEFT JOIN packs p ON p.company_id = sa.company_id
        LEFT JOIN latest_px px ON px.company_id = sa.company_id
        """,
        (override_json, override_json),
    ).fetchall()
    return {int(r["company_id"]): dict(r) for r in rows}


def _select_structure_for_model(
    conn,
    *,
    company_id: int,
    direction: str,
    instrument_mode: str,
) -> tuple[str, dict[str, Any]]:
    """Selects equity or validated 25-65D option spread legs using the shared deterministic liquidity gate."""
    if instrument_mode == "options_preferred":
        kind = "call_spread" if direction == "bullish" else "put_spread"
        opt = fetch_latest_option_liquidity(conn, company_id)
        total_oi = int(opt["total_oi"] or 0)
        avg_spread = opt["avg_spread"]
        if total_oi >= 1000 and avg_spread is not None and avg_spread <= 0.10:
            legs = ConsensusEvaluator._select_concrete_option_legs(conn, company_id, kind)
            if len(legs) == 2:
                econ = validate_vertical_spread_economics(legs[0], legs[1], kind)
                if econ is not None:
                    return kind, {"legs": legs, **econ}

    return ("equity_long" if direction == "bullish" else "equity_short"), {}


def _compute_smart_money_signals(
    conn,
    global_signals: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Computes Smart-Money & Insider Conviction signals (Form 4 discretionary buys + Elite 13F adds),
    strictly gated by constructive AI specialist desk consensus (>= +0.15) to filter out value traps.
    """
    import math as _math

    ins_rows = conn.execute(
        """
        SELECT it.company_id,
               COUNT(DISTINCT it.insider_name)::int AS distinct_insiders,
               SUM(it.dollar_value_usd)::float8 AS total_buy_usd,
               MAX(it.transaction_date) AS latest_buy_date
        FROM insider_transactions it
        JOIN companies c ON c.id = it.company_id
        WHERE it.tx_code = 'P'
          AND COALESCE(it.is_10b5_1, FALSE) = FALSE
          AND it.dollar_value_usd >= 50000
          AND it.transaction_date >= CURRENT_DATE - INTERVAL '120 days'
          AND c.is_active = TRUE
          AND NOT c.is_etf
        GROUP BY it.company_id
        """
    ).fetchall()
    ins_map = {int(r["company_id"]): dict(r) for r in ins_rows}

    f13_rows = conn.execute(
        """
        WITH latest AS (
            SELECT DISTINCT ON (fund_cik, company_id)
                   company_id, fund_cik, position_action, value_usd
            FROM institutional_holdings_13f
            WHERE company_id IS NOT NULL AND COALESCE(put_call, '') = ''
            ORDER BY fund_cik, company_id, report_date DESC
        )
        SELECT l.company_id,
               COUNT(*)::int AS total_funds,
               COUNT(*) FILTER (WHERE l.position_action IN ('NEW', 'INCREASED'))::int AS adding_funds,
               SUM(l.value_usd)::float8 AS combined_val_usd
        FROM latest l
        JOIN companies c ON c.id = l.company_id
        WHERE c.is_active = TRUE AND NOT c.is_etf
        GROUP BY l.company_id
        HAVING COUNT(*) FILTER (WHERE l.position_action IN ('NEW', 'INCREASED')) >= 3
        """
    ).fetchall()
    f13_map = {int(r["company_id"]): dict(r) for r in f13_rows}

    out: dict[int, dict[str, Any]] = {}
    cand_cids = set(ins_map.keys()) | set(f13_map.keys())
    for cid in cand_cids:
        base = global_signals.get(cid)
        if not base:
            continue
        ai_sc = float(base.get("consensus_score") or 0.0)
        # Anti-value-trap AI gate: require constructive AI consensus (>= +0.15)
        if ai_sc < 0.15:
            continue

        ins = ins_map.get(cid)
        f13 = f13_map.get(cid)
        ins_pts = 0.0
        f13_pts = 0.0
        bits: list[str] = []

        if ins:
            n_ins = int(ins["distinct_insiders"] or 0)
            usd = float(ins["total_buy_usd"] or 0.0)
            # Log-scaled insider conviction (0.25 to 0.50) — strongly rewards multi-insider clusters & large open-market buys
            ins_pts = min(0.50, 0.20 + 0.05 * min(4, n_ins) + 0.045 * max(0.0, _math.log10(max(usd, 50000.0)) - 4.7))
            bits.append(f"Form 4: {n_ins} insider(s) bought ${usd/1e6:.2f}M")

        if f13:
            adding = int(f13["adding_funds"] or 0)
            tot_f = int(f13["total_funds"] or 0)
            # Breadth-scaled institutional accumulation (0.154 to 0.32)
            f13_pts = min(0.32, 0.10 + 0.018 * min(12, adding))
            bits.append(f"13F: {adding}/{tot_f} elite funds adding")

        dual_bonus = 0.06 if (ins and f13) else 0.0
        # Spread composite across ~0.50-0.96 without saturating dual-signal candidates
        composite = round(min(0.96, ins_pts + f13_pts + dual_bonus + 0.15 * ai_sc), 4)
        if composite < 0.45:
            continue

        row = dict(base)
        row["consensus_score"] = composite
        row["smart_money_note"] = " · ".join(bits) + f" · AI gate {ai_sc:+.2f}"
        out[cid] = row
    return out


def _compute_bank_alpha_signals(
    conn,
    signals_by_cid: Mapping[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    """Computes Long/Short Regional Bank signals combining official FDIC Call Reports + AI Desk Gate.

    Used strictly by the 11th Model Portfolio (`bank_alpha_ls`):
      - 60% FDIC Call Report Score (P/TBV vs ROTCE, NIM level & QoQ bps, CET1, Uninsured Dep %,
        CRE/Tier 1 vs 300% regulatory watch line, NPL/NCO velocity & Reserve Coverage)
      - 40% Bud Fox AI Specialist Consensus (incl. `bank_credit_nim` + `bear_critic`)
      - Requires directional alignment between FDIC telemetry and AI desks (no value-trap longs or fortress shorts).
    """
    from bfc.ingest.fdic_banks import score_bank_call_report

    rows = conn.execute(
        """
        WITH ranked AS (
            SELECT b.*,
                   c.market_cap_usd::float8 AS market_cap_usd,
                   ROW_NUMBER() OVER (PARTITION BY b.company_id ORDER BY b.report_date DESC) AS rn
            FROM bank_call_report_quarterly b
            JOIN companies c ON c.id = b.company_id
            WHERE c.is_active = TRUE
        )
        SELECT * FROM ranked WHERE rn <= 2
        ORDER BY company_id, rn ASC
        """
    ).fetchall()

    by_cid: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        by_cid.setdefault(int(r["company_id"]), []).append(dict(r))

    out: dict[int, dict[str, Any]] = {}
    for cid, qlist in by_cid.items():
        base = signals_by_cid.get(cid)
        if not base or not base.get("has_bear_critic"):
            continue
        ai_sc = float(base.get("consensus_score") or 0.0)
        q0 = qlist[0]
        q1 = qlist[1] if len(qlist) > 1 else None
        mcap = float(q0.get("market_cap_usd") or 0) or None

        bscore = score_bank_call_report(q0, q1, market_cap_usd=mcap)
        fdic_sc = float(bscore["bank_score"])

        # Directional confirmation: FDIC telemetry and AI desks cannot strongly disagree
        if fdic_sc > 0.05 and ai_sc < -0.10:
            continue
        if fdic_sc < -0.05 and ai_sc > 0.10:
            continue

        composite = round(max(-0.96, min(0.96, 0.60 * fdic_sc + 0.40 * ai_sc)), 4)
        if abs(composite) < 0.35:
            continue

        row = dict(base)
        row["consensus_score"] = composite
        # Ensure strong FDIC+AI directional candidates clear the portfolio's min_directional_pct smoothly
        if composite > 0:
            row["spec_bull"] = max(int(base.get("spec_bull") or 0), int(round(max(1, int(base.get("spec_desks") or 5)) * 0.55)))
        else:
            row["spec_bear"] = max(int(base.get("spec_bear") or 0), int(round(max(1, int(base.get("spec_desks") or 5)) * 0.55)))
        row["smart_money_note"] = f"FDIC {bscore['report_date']}: {bscore['bank_note']} · AI {ai_sc:+.2f}"
        out[cid] = row
    return out


def _compute_momentum_control_signals(conn) -> dict[int, dict[str, Any]]:
    """Computes a $0 naive 20D/60D price-momentum control signal across liquid equities.

    Used strictly by the `baseline_momentum` control portfolio so the 14-desk LLM consensus
    books have a live, apples-to-apples null hypothesis to beat under identical risk & exit rules.
    """
    import math as _math

    rows = conn.execute(
        """
        WITH daily AS (
            SELECT company_id, ts::date AS d, last(close, ts)::float8 AS close, MAX(ts) AS bar_ts
            FROM market_bars_1m
            WHERE ts >= now() - INTERVAL '120 days'
            GROUP BY 1, 2
        ),
        ranked AS (
            SELECT company_id, d, close, bar_ts,
                   ROW_NUMBER() OVER (PARTITION BY company_id ORDER BY d DESC) AS rn,
                   AVG(close) OVER (PARTITION BY company_id ORDER BY d ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS sma50
            FROM daily
        ),
        piv AS (
            SELECT company_id,
                   MAX(close) FILTER (WHERE rn = 1) AS px0,
                   MAX(bar_ts) FILTER (WHERE rn = 1) AS ts0,
                   MAX(sma50) FILTER (WHERE rn = 1) AS sma50,
                   MAX(close) FILTER (WHERE rn = 21) AS px20,
                   MAX(close) FILTER (WHERE rn = 61) AS px60
            FROM ranked
            WHERE rn IN (1, 21, 61)
            GROUP BY company_id
        ),
        packs AS (
            SELECT company_id, ARRAY_AGG(DISTINCT pack_code) AS pack_codes
            FROM universe_pack_members
            GROUP BY company_id
        )
        SELECT c.id AS company_id, c.ticker, c.name, c.sector,
               COALESCE(p.pack_codes, ARRAY[]::text[]) AS pack_codes,
               piv.px0, piv.ts0, piv.sma50, piv.px20, piv.px60
        FROM piv
        JOIN companies c ON c.id = piv.company_id
        LEFT JOIN packs p ON p.company_id = c.id
        WHERE c.is_active AND NOT c.is_etf
          AND COALESCE(c.adv_usd_20d, 0) >= 25000000
          AND piv.px0 > 5.0 AND piv.px20 > 0 AND piv.px60 > 0 AND piv.sma50 > 0
        """
    ).fetchall()

    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        px0 = float(r["px0"])
        r20 = (px0 / float(r["px20"])) - 1.0
        r60 = (px0 / float(r["px60"])) - 1.0
        trend = (px0 / float(r["sma50"])) - 1.0
        score = round(_math.tanh((r20 * 2.5) + (r60 * 1.5) + (trend * 3.0)), 4)
        out[int(r["company_id"])] = {
            "company_id": int(r["company_id"]),
            "ticker": r["ticker"],
            "name": r["name"],
            "sector": r["sector"],
            "pack_codes": r["pack_codes"],
            "latest_close": px0,
            "latest_close_ts": r["ts0"],
            "desks_reporting": 1,
            "bullish_desks": 1 if score > 0 else 0,
            "bearish_desks": 1 if score < 0 else 0,
            "has_bear_critic": True,
            "all_liquidity_ok": True,
            "consensus_score": score,
        }
    return out


def rebalance_all_model_portfolios(db: Database, *, portfolio_code: str | None = None) -> dict[str, Any]:
    """Marks open positions, processes auto-exits, enters best new ideas, and logs NAV history."""
    now = datetime.now(timezone.utc)
    totals = {"portfolios_processed": 0, "positions_opened": 0, "positions_closed": 0, "details": []}
    ibkr_mirror_queue: list[dict[str, Any]] = []
    alpaca_exit_queue: list[dict[str, Any]] = []

    with db.connection() as conn:
        if portfolio_code:
            portfolios = conn.execute(
                "SELECT * FROM model_portfolios WHERE code = %s AND is_active = true",
                (portfolio_code,),
            ).fetchall()
        else:
            portfolios = conn.execute(
                "SELECT * FROM model_portfolios WHERE is_active = true ORDER BY id ASC"
            ).fetchall()

        if not portfolios:
            return totals

        signals_by_cid = _compute_global_consensus_signals(conn)
        has_momentum_ctrl = any(p["code"] == "baseline_momentum" for p in portfolios)
        momentum_by_cid = _compute_momentum_control_signals(conn) if has_momentum_ctrl else {}
        has_smart_money = any(p["code"] == "smart_money_insiders" for p in portfolios)
        smart_money_by_cid = _compute_smart_money_signals(conn, signals_by_cid) if has_smart_money else {}
        has_bank_alpha = any(p["code"] == "bank_alpha_ls" for p in portfolios)
        bank_alpha_by_cid = _compute_bank_alpha_signals(conn, signals_by_cid) if has_bank_alpha else {}
        has_meta_shadow = any(p["code"] == "meta_adaptive_shadow" for p in portfolios)
        meta_signals_by_cid: dict[int, dict[str, Any]] = {}
        if has_meta_shadow:
            try:
                from bfc.ops.meta_weighter import get_active_regime_weights

                active_meta = get_active_regime_weights(db)
                meta_weights = active_meta.get("weights_map") or {}
                meta_signals_by_cid = _compute_global_consensus_signals(conn, desk_weights_override=meta_weights)
            except Exception as exc:  # noqa: BLE001
                log.warning("Meta-adaptive shadow weights fallback to global consensus: %s", exc)
                meta_signals_by_cid = signals_by_cid

        # Latest close for every company needed (all open positions + SPY)
        spy_row = conn.execute(
            """
            SELECT b.close::float8 AS close
            FROM market_bars_1m b
            JOIN companies c ON c.id = b.company_id
            WHERE c.ticker = 'SPY'
            ORDER BY b.ts DESC LIMIT 1
            """
        ).fetchone()
        spy_close = float(spy_row["close"]) if spy_row else None

        # Preload latest closes + timestamps for all companies that have open model positions
        open_cids_rows = conn.execute(
            "SELECT DISTINCT company_id FROM model_portfolio_positions WHERE status = 'open'"
        ).fetchall()
        open_cids = [int(r["company_id"]) for r in open_cids_rows]
        latest_px: dict[int, float] = {}
        latest_px_ts: dict[int, datetime] = {}
        if open_cids:
            for r in conn.execute(
                """
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS close, ts
                FROM market_bars_1m
                WHERE company_id = ANY(%s)
                ORDER BY company_id, ts DESC
                """,
                (open_cids,),
            ).fetchall():
                latest_px[int(r["company_id"])] = float(r["close"])
                if r["ts"] is not None:
                    latest_px_ts[int(r["company_id"])] = r["ts"]

        # Rank signals globally by absolute conviction
        ranked_signals = sorted(
            signals_by_cid.values(),
            key=lambda s: (abs(float(s["consensus_score"])), int(s["desks_reporting"])),
            reverse=True,
        )

        for pf in portfolios:
            pid = int(pf["id"])
            starting_cap = float(pf["starting_capital_usd"])
            stop_pct = float(pf["stop_loss_pct"])
            tp_pct = float(pf["take_profit_pct"])
            max_hold = int(pf["max_hold_days"])
            max_pos = int(pf["max_positions"])
            pos_size_pct = float(pf["position_size_pct"])

            # 1. Mark-to-market & evaluate automatic exits on all open positions
            open_positions = conn.execute(
                "SELECT * FROM model_portfolio_positions WHERE portfolio_id = %s AND status = 'open' ORDER BY opened_at ASC",
                (pid,),
            ).fetchall()

            closed_here = 0
            open_after_exits: list[dict[str, Any]] = []
            for pos in open_positions:
                cid = int(pos["company_id"])
                entry_px = float(pos["entry_px"])
                prev_mark = float(pos["mark_px"] or entry_px)
                alloc = float(pos["allocated_usd"])
                sk = str(pos["structure_kind"] or "equity_long")
                spec = pos["structure_spec"] if isinstance(pos["structure_spec"], dict) else {}

                fresh_bar = latest_px.get(cid)
                bar_ts = latest_px_ts.get(cid)
                bar_age_days = ((now - bar_ts).total_seconds() / 86400.0) if bar_ts else 999.0
                mark_source = "bar_close"
                is_stale_mark = False
                spread_val: float | None = None
                min_dte: int | None = None
                spread_max_ret_pct: float | None = None

                if sk in OPTION_STRUCTURES:
                    spread_val, min_dte, mark_source = _lookup_spread_mark(conn, cid, spec, structure_kind=sk)
                    mark = float(fresh_bar) if fresh_bar else prev_mark
                    if spread_val is None:
                        is_stale_mark = True
                        # Preserve last recorded unrealized P&L rather than fabricating synthetic returns
                        ret_pct = float(pos.get("unrealized_pct") or 0.0)
                        pnl_usd = float(pos.get("unrealized_usd") or 0.0)
                        r_mult = float(pos.get("r_multiple") or 0.0)
                    else:
                        if sk == "iron_condor" and spec.get("net_credit") and spec.get("max_risk_per_share"):
                            spread_max_ret_pct = (float(spec["net_credit"]) / max(0.01, float(spec["max_risk_per_share"]))) * 100.0
                        elif spec.get("net_debit") and spec.get("width"):
                            d_val = float(spec["net_debit"])
                            w_val = float(spec["width"])
                            spread_max_ret_pct = ((max(0.01, w_val - d_val)) / max(0.01, d_val)) * 100.0
                        ret_pct, pnl_usd, r_mult = compute_position_pnl(
                            entry_px=entry_px,
                            mark_px=mark,
                            direction=pos["direction"],
                            structure_kind=sk,
                            structure_spec=spec,
                            allocated_usd=alloc,
                            stop_loss_pct=stop_pct,
                            spread_mark_value=spread_val,
                        )
                else:
                    if fresh_bar is None or bar_age_days > 7.0:
                        is_stale_mark = True
                        mark_source = "stale_bar"
                        mark = prev_mark
                        ret_pct = float(pos.get("unrealized_pct") or 0.0)
                        pnl_usd = float(pos.get("unrealized_usd") or 0.0)
                        r_mult = float(pos.get("r_multiple") or 0.0)
                    else:
                        mark = float(fresh_bar)
                        ret_pct, pnl_usd, r_mult = compute_position_pnl(
                            entry_px=entry_px,
                            mark_px=mark,
                            direction=pos["direction"],
                            structure_kind=sk,
                            structure_spec=spec,
                            allocated_usd=alloc,
                            stop_loss_pct=stop_pct,
                        )

                opened_at = pos["opened_at"]
                days_held = (now - opened_at).total_seconds() / 86400.0 if opened_at else 0.0
                active_sig_map = (
                    momentum_by_cid
                    if pf["code"] == "baseline_momentum"
                    else (meta_signals_by_cid if pf["code"] == "meta_adaptive_shadow" else signals_by_cid)
                )
                cur_sig = active_sig_map.get(cid)
                cur_score = float(cur_sig["consensus_score"]) if cur_sig else None

                exit_reason = evaluate_exit_trigger(
                    entry_px=entry_px,
                    mark_px=mark,
                    direction=pos["direction"],
                    stop_loss_pct=stop_pct,
                    take_profit_pct=tp_pct,
                    days_held=days_held,
                    max_hold_days=max_hold,
                    auto_exit_on_reversal=bool(pf["auto_exit_on_reversal"]),
                    current_consensus_score=cur_score,
                    structure_kind=sk,
                    spread_ret_pct=ret_pct if (sk in OPTION_STRUCTURES and spread_val is not None) else None,
                    spread_max_ret_pct=spread_max_ret_pct,
                    min_leg_dte=min_dte,
                )
                if exit_reason and not is_stale_mark:
                    conn.execute(
                        """
                        UPDATE model_portfolio_positions
                        SET status = 'closed', exit_px = %s, mark_px = %s,
                            mark_source = %s, stale_mark = FALSE,
                            realized_pct = %s, realized_usd = %s,
                            unrealized_pct = 0, unrealized_usd = 0,
                            r_multiple = %s, exit_reason = %s,
                            closed_at = now(), updated_at = now()
                        WHERE id = %s
                        """,
                        (mark, mark, mark_source, ret_pct, pnl_usd, r_mult, exit_reason, pos["id"]),
                    )
                    if pf.get("mirror_to_ibkr"):
                        alpaca_exit_queue.append(
                            {
                                "company_id": cid,
                                "ticker": str(pos["ticker"]),
                                "sector": str(pos.get("sector") or ""),
                                "structure_kind": sk,
                                "legs": spec.get("legs") or [],
                                "model_code": pf["code"],
                                "exit_reason": exit_reason,
                            }
                        )
                    closed_here += 1
                else:
                    conn.execute(
                        """
                        UPDATE model_portfolio_positions
                        SET mark_px = %s, mark_source = %s, stale_mark = %s,
                            unrealized_pct = %s, unrealized_usd = %s,
                            r_multiple = %s, updated_at = now()
                        WHERE id = %s
                        """,
                        (mark, mark_source, is_stale_mark, ret_pct, pnl_usd, r_mult, pos["id"]),
                    )
                    item = dict(pos)
                    item["mark_px"] = mark
                    item["unrealized_usd"] = pnl_usd
                    open_after_exits.append(item)

            # 2. Compute current realized P&L + available cash
            realized_row = conn.execute(
                """
                SELECT COALESCE(SUM(realized_usd), 0)::float8 AS total_realized,
                       COUNT(*) AS closed_cnt,
                       COUNT(*) FILTER (WHERE realized_usd > 0) AS closed_wins
                FROM model_portfolio_positions
                WHERE portfolio_id = %s AND status = 'closed'
                """,
                (pid,),
            ).fetchone()
            total_realized = float(realized_row["total_realized"] or 0.0) if realized_row else 0.0
            closed_cnt = int(realized_row["closed_cnt"] or 0) if realized_row else 0
            closed_wins = int(realized_row["closed_wins"] or 0) if realized_row else 0

            deployed_usd = sum(float(p["allocated_usd"]) for p in open_after_exits)
            unrealized_usd = sum(float(p["unrealized_usd"]) for p in open_after_exits)
            nav_usd = starting_cap + total_realized + unrealized_usd
            cash_usd = max(0.0, starting_cap + total_realized - deployed_usd)

            # Companies already open or cooled down (closed within last 7 days)
            blocked_cids = {int(p["company_id"]) for p in open_after_exits}
            for r in conn.execute(
                """
                SELECT DISTINCT company_id FROM model_portfolio_positions
                WHERE portfolio_id = %s AND status = 'closed'
                  AND closed_at >= now() - INTERVAL '7 days'
                """,
                (pid,),
            ).fetchall():
                blocked_cids.add(int(r["company_id"]))

            # 3. Auto-enter best qualifying ideas up to max_positions (with sector & correlation guardrails)
            opened_here = 0
            slots = max(0, max_pos - len(open_after_exits))
            allowed_packs = set(pf["universe_packs"] or [])
            allowed_sectors = set(pf["sector_filter"] or [])
            single_sector_mandate = len(allowed_sectors) == 1
            working_positions = [dict(p) for p in open_after_exits]
            # Load pair correlations & 60D SPY betas after mandate filtering (covers all eligible candidates)
            source_ranked = (
                sorted(momentum_by_cid.values(), key=lambda s: abs(float(s["consensus_score"])), reverse=True)
                if pf["code"] == "baseline_momentum"
                else (
                    sorted(smart_money_by_cid.values(), key=lambda s: float(s["consensus_score"]), reverse=True)
                    if pf["code"] == "smart_money_insiders"
                    else (
                        sorted(bank_alpha_by_cid.values(), key=lambda s: abs(float(s["consensus_score"])), reverse=True)
                        if pf["code"] == "bank_alpha_ls"
                        else (
                            sorted(
                                meta_signals_by_cid.values(),
                                key=lambda s: (abs(float(s["consensus_score"])), int(s["desks_reporting"])),
                                reverse=True,
                            )
                            if pf["code"] == "meta_adaptive_shadow"
                            else ranked_signals
                        )
                    )
                )
            )
            eligible_for_pf = [
                s for s in source_ranked
                if (not allowed_packs or bool(allowed_packs & set(s["pack_codes"] or [])))
                and (not allowed_sectors or s["sector"] in allowed_sectors)
            ]
            all_relevant_cids = [int(p["company_id"]) for p in working_positions] + [
                int(s["company_id"]) for s in eligible_for_pf[:80]
            ]
            pair_corrs = _load_pair_correlations(conn, all_relevant_cids) if slots > 0 else {}
            betas_by_cid = _load_betas_vs_spy(conn, all_relevant_cids) if slots > 0 else {}
            max_net_beta = 1.50 if pf["direction_mode"] == "long_only" else 1.25

            # Load latest Anti-Capitulation macro guardrail + per-ticker Short-Squeeze Gate
            cap_guard = {"triggered": False, "extra_short_threshold": 0.0, "short_size_multiplier": 1.0}
            squeeze_by_cid: dict[int, dict[str, Any]] = {}
            try:
                from bfc.ops.credit_context import (
                    evaluate_anti_capitulation_guardrail,
                    load_ticker_short_squeeze_map,
                )

                mr_row = conn.execute(
                    """
                    SELECT capitulation_index, spread_phase
                    FROM macro_regime_daily
                    ORDER BY obs_date DESC
                    LIMIT 1
                    """
                ).fetchone()
                if mr_row:
                    cap_guard = evaluate_anti_capitulation_guardrail(
                        capitulation_index=float(mr_row.get("capitulation_index") or 0.0),
                        spread_phase=str(mr_row.get("spread_phase") or "calm"),
                    )
                if slots > 0 and all_relevant_cids:
                    squeeze_by_cid = load_ticker_short_squeeze_map(conn, all_relevant_cids)
            except Exception as exc:  # noqa: BLE001
                log.warning("Anti-capitulation / short-squeeze guardrail load failed (continuing with default): %s", exc)

            if slots > 0 and cash_usd >= 500.0 and str(pf.get("instrument_mode") or "") == "vol_options":
                # Multi-sleeve Volatility Regime Alpha entry engine (VRP Iron Condors + Cheap-Vol Verticals + Backwardation Calendars)
                from bfc.ops.options_scanner import scan_options_opportunities

                sleeve_caps = {
                    "iron_condor": max(1, int(round(max_pos * 0.35))),
                    "call_spread": max(1, int(round(max_pos * 0.25))),
                    "put_spread": max(1, int(round(max_pos * 0.20))),
                    "calendar_spread": max(1, int(round(max_pos * 0.20))),
                }
                open_by_sk: dict[str, int] = {}
                for wp in working_positions:
                    sk_w = str(wp.get("structure_kind") or "")
                    open_by_sk[sk_w] = open_by_sk.get(sk_w, 0) + 1

                sleeve_queries = [
                    ("iron_condor", {"strategy": "iron_condor", "min_rr": 0.0, "direction": "any", "vol_filter": "rich", "avoid_catalyst": True, "limit": 15}),
                    ("call_spread", {"strategy": "call_spread", "min_rr": 1.6, "direction": "aligned", "vol_filter": "cheap", "avoid_catalyst": False, "limit": 15}),
                    ("put_spread", {"strategy": "put_spread", "min_rr": 1.6, "direction": "aligned", "vol_filter": "cheap", "avoid_catalyst": False, "limit": 15}),
                    ("calendar_spread", {"strategy": "calendar_spread", "min_rr": 0.0, "direction": "any", "vol_filter": "smart", "avoid_catalyst": False, "limit": 10}),
                ]
                # Map ticker -> company_id for quick lookup
                tkr_to_cid = {
                    str(r["ticker"]).upper(): int(r["id"])
                    for r in conn.execute("SELECT id, ticker FROM companies WHERE is_active").fetchall()
                }
                for sleeve_sk, q_kwargs in sleeve_queries:
                    if slots <= 0 or cash_usd < 500.0:
                        break
                    need = max(0, sleeve_caps[sleeve_sk] - open_by_sk.get(sleeve_sk, 0))
                    if need <= 0:
                        continue
                    try:
                        scan_res = scan_options_opportunities(db, **q_kwargs)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Vol sleeve scan %s skipped: %s", sleeve_sk, exc)
                        continue
                    for opp in scan_res.get("opportunities") or []:
                        if slots <= 0 or need <= 0 or cash_usd < 500.0:
                            break
                        sym_o = str(opp["ticker"]).upper()
                        cid = tkr_to_cid.get(sym_o)
                        if not cid or cid in blocked_cids:
                            continue
                        legs = opp.get("legs") or []
                        if len(legs) not in (2, 4):
                            continue
                        if sleeve_sk in ("call_spread", "put_spread") and float(opp.get("spread_slip_pct") or 0.0) > 15.0:
                            continue
                        entry_px = float(opp["spot_px"])
                        # Size each vol trade strictly by max risk (~3.5% NAV cap per position)
                        per_ct_risk = float(opp.get("max_risk_usd") or 0.0)
                        if per_ct_risk < 50.0:
                            continue
                        max_trade_risk = min(cash_usd, nav_usd * (min(pos_size_pct, 5.0) / 100.0))
                        if per_ct_risk > max_trade_risk * 1.25:
                            continue
                        qty = max(1.0, float(int(max_trade_risk // per_ct_risk) or 1))
                        alloc_actual = round(min(cash_usd, qty * per_ct_risk), 2)
                        if alloc_actual < 250.0:
                            continue

                        sec_o = str(opp.get("sector") or "Unknown")
                        # 35% sector cap check
                        sec_alloc = sum(float(p["allocated_usd"]) for p in working_positions if str(p.get("sector") or "") == sec_o)
                        if (sec_alloc + alloc_actual) / max(1.0, nav_usd) > 0.35:
                            continue

                        direction = "bearish" if sleeve_sk == "put_spread" else "bullish"
                        spec_obj: dict[str, Any] = {
                            "legs": legs,
                            "vol_sleeve": sleeve_sk,
                            "edge_score": opp.get("edge_score"),
                            "iv30_pct": opp.get("iv30_pct"),
                            "hv30_pct": opp.get("hv30_pct"),
                            "vrp_pts": opp.get("vrp_pts"),
                            "iv_rank_52w": opp.get("iv_rank_52w"),
                            "breakeven": opp.get("breakeven"),
                            "target_rr": opp.get("rr"),
                        }
                        if sleeve_sk == "iron_condor":
                            spec_obj["net_credit"] = round(abs(float(opp["net_debit_or_credit"])), 2)
                            spec_obj["max_risk_per_share"] = round(per_ct_risk / 100.0, 2)
                        elif sleeve_sk in ("call_spread", "put_spread"):
                            spec_obj["net_debit"] = round(float(opp["net_debit_or_credit"]), 2)
                            spec_obj["width"] = round(abs(float(legs[1]["strike"]) - float(legs[0]["strike"])), 2)
                        else:
                            spec_obj["net_debit"] = round(float(opp["net_debit_or_credit"]), 2)

                        con_sc = float(opp["consensus_score"]) if opp.get("consensus_score") is not None else 0.0
                        vrp_s = f"VRP {opp['vrp_pts']:+.0f} pts" if opp.get("vrp_pts") is not None else "Vol-Regime"
                        ivr_s = f"IVR {opp['iv_rank_52w']:.0f}%" if opp.get("iv_rank_52w") is not None else ""
                        aligned_txt = f"{sleeve_sk.replace('_', ' ').title()} · {vrp_s}" + (f" · {ivr_s}" if ivr_s else "")
                        rationale = f"Auto-entered by {pf['name']}: {opp['structure']} ({opp['expiry']}) — {opp['why']} [Edge {opp['edge_score']}/100]."

                        conn.execute(
                            """
                            INSERT INTO model_portfolio_positions (
                                portfolio_id, company_id, ticker, sector, direction,
                                structure_kind, structure_spec, entry_consensus_score,
                                entry_alignment, entry_rationale, allocated_usd,
                                shares_or_contracts, entry_px, mark_px, stop_px, target_px
                            )
                            VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                            """,
                            (
                                pid,
                                cid,
                                sym_o,
                                sec_o,
                                direction,
                                sleeve_sk,
                                json.dumps(spec_obj),
                                con_sc,
                                aligned_txt,
                                rationale,
                                alloc_actual,
                                qty,
                                entry_px,
                                entry_px,
                                None,
                                None,
                            ),
                        )
                        cash_usd -= alloc_actual
                        deployed_usd += alloc_actual
                        blocked_cids.add(cid)
                        working_positions.append(
                            {
                                "company_id": cid,
                                "ticker": sym_o,
                                "sector": sec_o,
                                "direction": direction,
                                "structure_kind": sleeve_sk,
                                "allocated_usd": alloc_actual,
                            }
                        )
                        open_by_sk[sleeve_sk] = open_by_sk.get(sleeve_sk, 0) + 1
                        opened_here += 1
                        slots -= 1
                        need -= 1
            elif slots > 0 and cash_usd >= 500.0:
                for sig in eligible_for_pf:
                    if slots <= 0 or cash_usd < 500.0:
                        break
                    cid = int(sig["company_id"])
                    if cid in blocked_cids:
                        continue
                    px = sig.get("latest_close")
                    if not px or float(px) <= 0:
                        continue
                    px_ts = sig.get("latest_close_ts")
                    if px_ts is not None and ((now - px_ts).total_seconds() / 86400.0) > 7.0:
                        continue

                    score = float(sig["consensus_score"])
                    desks_n = int(sig["desks_reporting"])
                    bull_n = int(sig["bullish_desks"])
                    bear_n = int(sig["bearish_desks"])

                    if desks_n < int(pf["min_desks_reporting"]):
                        continue
                    direction = "bullish" if score >= 0 else "bearish"
                    sq_gate = squeeze_by_cid.get(cid) if direction == "bearish" else None
                    if direction == "bearish" and sq_gate and sq_gate.get("block_short"):
                        log.info(
                            "Model %s blocked bearish entry on %s via short-squeeze gate (%s)",
                            pf["code"],
                            sig.get("ticker"),
                            sq_gate.get("summary"),
                        )
                        continue
                    eff_min_abs = float(pf["min_abs_score"]) + (
                        float(cap_guard["extra_short_threshold"])
                        + (float(sq_gate.get("extra_short_threshold") or 0.0) if sq_gate else 0.0)
                        if direction == "bearish"
                        else 0.0
                    )
                    if abs(score) < eff_min_abs:
                        continue
                    if pf["require_bear_critic"] and not sig["has_bear_critic"]:
                        continue
                    if pf["require_liquidity_ok"] and not sig["all_liquidity_ok"]:
                        continue

                    if pf["direction_mode"] == "long_only" and direction != "bullish":
                        continue
                    if pf["direction_mode"] == "short_only" and direction != "bearish":
                        continue

                    ok_side, _side_reason = check_long_short_side_cap(
                        direction_mode=str(pf["direction_mode"]),
                        candidate_direction=direction,
                        open_positions=working_positions,
                        max_positions=max_pos,
                        max_side_pct=0.60,
                    )
                    if not ok_side:
                        continue

                    # Evaluate specialist alignment (excluding mandatory contrarian bear_critic when present)
                    spec_n = int(sig.get("spec_desks") or desks_n)
                    spec_dir_n = int((sig.get("spec_bull") if direction == "bullish" else sig.get("spec_bear")) or 0)
                    if "spec_desks" not in sig:
                        spec_dir_n = bull_n if direction == "bullish" else bear_n
                    dir_ratio = spec_dir_n / max(1, spec_n)
                    if dir_ratio < float(pf["min_directional_pct"]):
                        continue

                    entry_px = float(px)
                    struct_kind, struct_spec = _select_structure_for_model(
                        conn,
                        company_id=cid,
                        direction=direction,
                        instrument_mode=pf["instrument_mode"],
                    )
                    if sig.get("smart_money_note"):
                        struct_spec = {**(struct_spec or {}), "smart_money_note": sig["smart_money_note"]}

                    # Risk-budget sizing: equalizes NAV loss risk across equities, biotech & debit spreads
                    size_mult = (
                        float(cap_guard["short_size_multiplier"])
                        * (float(sq_gate.get("short_size_multiplier") or 1.0) if sq_gate else 1.0)
                        if direction == "bearish"
                        else 1.0
                    )
                    target_alloc = compute_risk_budget_allocation(
                        nav_usd=nav_usd,
                        cash_usd=cash_usd,
                        capital_cap_pct=pos_size_pct,
                        stop_loss_pct=stop_pct,
                        structure_kind=struct_kind,
                        sector=str(sig.get("sector") or ""),
                        size_multiplier=size_mult,
                    )
                    if target_alloc < 250.0:
                        continue

                    # Enforce portfolio-level net SPY beta cap
                    cand_beta = float(betas_by_cid.get(cid, 1.0))
                    cand_sign = 1.0 if direction == "bullish" else -1.0
                    cur_net_beta_usd = sum(
                        float(p["allocated_usd"])
                        * float(betas_by_cid.get(int(p["company_id"]), 1.0))
                        * (1.0 if p["direction"] == "bullish" else -1.0)
                        for p in working_positions
                    )
                    projected_net_beta = abs(cur_net_beta_usd + cand_sign * target_alloc * cand_beta) / max(1.0, nav_usd)
                    if projected_net_beta > max_net_beta:
                        continue

                    # Enforce portfolio-level sector cap (35%) & high-correlation cluster guardrail
                    allowed_ok, _guard_reason = check_entry_guardrails(
                        working_positions,
                        candidate_cid=cid,
                        candidate_sector=str(sig.get("sector") or "Unknown"),
                        candidate_direction=direction,
                        candidate_alloc_usd=target_alloc,
                        nav_usd=nav_usd,
                        pair_corrs=pair_corrs,
                        single_sector_mandate=single_sector_mandate,
                    )
                    if not allowed_ok:
                        continue

                    if struct_kind in ("call_spread", "put_spread") and struct_spec.get("net_debit"):
                        cost_per_contract = float(struct_spec["net_debit"]) * 100.0
                        if cost_per_contract > target_alloc * 1.35:
                            # Single contract exceeds risk budget -> skip rather than oversizing
                            continue
                        qty = max(1.0, float(int(target_alloc // max(10.0, cost_per_contract)) or 1))
                        alloc_actual = round(min(cash_usd, qty * cost_per_contract), 2)
                    else:
                        qty = round(target_alloc / entry_px, 4)
                        alloc_actual = target_alloc

                    stop_px = round(
                        entry_px * (1.0 - stop_pct / 100.0) if direction == "bullish" else entry_px * (1.0 + stop_pct / 100.0),
                        2,
                    )
                    target_px = round(
                        entry_px * (1.0 + tp_pct / 100.0) if direction == "bullish" else entry_px * (1.0 - tp_pct / 100.0),
                        2,
                    )
                    aligned_txt = (
                        f"{bull_n}/{desks_n} bullish" if direction == "bullish" else f"{bear_n}/{desks_n} bearish"
                    )
                    sm_prefix = f"{sig['smart_money_note']} · " if sig.get("smart_money_note") else ""
                    rationale = (
                        f"Auto-entered by {pf['name']}: {sm_prefix}{aligned_txt} (score {score:+.3f}), "
                        f"stop {stop_pct:.0f}% (${stop_px:.2f}), target {tp_pct:.0f}% (${target_px:.2f}), max {max_hold}D."
                    )

                    conn.execute(
                        """
                        INSERT INTO model_portfolio_positions (
                            portfolio_id, company_id, ticker, sector, direction,
                            structure_kind, structure_spec, entry_consensus_score,
                            entry_alignment, entry_rationale, allocated_usd,
                            shares_or_contracts, entry_px, mark_px, stop_px, target_px
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        """,
                        (
                            pid,
                            cid,
                            sig["ticker"],
                            sig["sector"],
                            direction,
                            struct_kind,
                            json.dumps(struct_spec),
                            score,
                            aligned_txt,
                            rationale,
                            alloc_actual,
                            qty,
                            entry_px,
                            entry_px,
                            stop_px,
                            target_px,
                        ),
                    )
                    cash_usd -= alloc_actual
                    deployed_usd += alloc_actual
                    blocked_cids.add(cid)
                    working_positions.append(
                        {
                            "company_id": cid,
                            "ticker": sig["ticker"],
                            "sector": sig["sector"],
                            "direction": direction,
                            "allocated_usd": alloc_actual,
                        }
                    )
                    if pf.get("mirror_to_ibkr"):
                        ibkr_mirror_queue.append(
                            {
                                "company_id": cid,
                                "ticker": sig["ticker"],
                                "sector": str(sig.get("sector") or ""),
                                "structure_kind": struct_kind,
                                "direction": direction,
                                "notional_usd": alloc_actual,
                                "spot_px": entry_px,
                                "stop_px": stop_px,
                                "target_px": target_px,
                                "net_debit": struct_spec.get("net_debit"),
                                "legs": struct_spec.get("legs") or [],
                                "model_code": pf["code"],
                            }
                        )
                    opened_here += 1
                    slots -= 1

            # 4. Record daily NAV snapshot vs SPY benchmark
            total_open_now = len(open_after_exits) + opened_here
            total_ret_pct = round(((nav_usd / starting_cap) - 1.0) * 100.0, 3)

            first_spy_row = conn.execute(
                """
                SELECT spy_close::float8 AS spy_close
                FROM model_portfolio_nav_history
                WHERE portfolio_id = %s AND spy_close IS NOT NULL
                ORDER BY snap_date ASC LIMIT 1
                """,
                (pid,),
            ).fetchone()
            base_spy = float(first_spy_row["spy_close"]) if first_spy_row else spy_close
            spy_ret_pct = round(((spy_close / base_spy) - 1.0) * 100.0, 3) if (spy_close and base_spy and base_spy > 0) else 0.0

            open_wins = sum(1 for p in open_after_exits if float(p.get("unrealized_usd") or 0) > 0)
            total_trades_for_wr = closed_cnt + len(open_after_exits)
            win_rate = round(100.0 * (closed_wins + open_wins) / total_trades_for_wr, 1) if total_trades_for_wr > 0 else None

            conn.execute(
                """
                INSERT INTO model_portfolio_nav_history (
                    portfolio_id, snap_date, nav_usd, cash_usd, deployed_usd,
                    total_return_pct, spy_close, spy_return_pct,
                    open_positions, closed_trades, win_rate_pct
                )
                VALUES (%s, CURRENT_DATE, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (portfolio_id, snap_date) DO UPDATE
                SET nav_usd = EXCLUDED.nav_usd,
                    cash_usd = EXCLUDED.cash_usd,
                    deployed_usd = EXCLUDED.deployed_usd,
                    total_return_pct = EXCLUDED.total_return_pct,
                    spy_close = EXCLUDED.spy_close,
                    spy_return_pct = EXCLUDED.spy_return_pct,
                    open_positions = EXCLUDED.open_positions,
                    closed_trades = EXCLUDED.closed_trades,
                    win_rate_pct = EXCLUDED.win_rate_pct
                """,
                (
                    pid,
                    round(nav_usd, 2),
                    round(cash_usd, 2),
                    round(deployed_usd, 2),
                    total_ret_pct,
                    spy_close,
                    spy_ret_pct,
                    total_open_now,
                    closed_cnt,
                    win_rate,
                ),
            )

            totals["portfolios_processed"] += 1
            totals["positions_opened"] += opened_here
            totals["positions_closed"] += closed_here
            totals["details"].append(
                {
                    "code": pf["code"],
                    "opened": opened_here,
                    "closed": closed_here,
                    "open_positions": total_open_now,
                    "nav_usd": round(nav_usd, 2),
                    "return_pct": total_ret_pct,
                }
            )

        conn.commit()

    # Optional Paper Broker mirroring (Entries + Exits across Multi-Account Alpaca Paper; IBKR quarantined unless IBKR_ENABLED=true)
    if ibkr_mirror_queue or alpaca_exit_queue:
        try:
            from bfc.config import load_settings
            from bfc.ops.alpaca import AlpacaAccountRouter, list_all_alpaca_user_handles
            from bfc.ops.ibkr import get_broker_settings

            cfg = load_settings()
            bcfg = get_broker_settings(db, cfg)
            user_routers = [
                (uh, AlpacaAccountRouter.for_user(cfg, db, user_handle=uh))
                for uh in list_all_alpaca_user_handles(db)
            ]
            ibkr_bridge = None
            if cfg.ibkr_enabled:
                from bfc.ops.ibkr import IBKRBridge
                ibkr_bridge = IBKRBridge(cfg)
            if bcfg["auto_mirror_enabled"] and not bcfg["kill_switch"]:
                # Mirror model exits first so buying power frees up before new entries
                for ex in alpaca_exit_queue:
                    is_crypto = ex.get("sector") == "Crypto"
                    for _uh, alp_router in user_routers:
                        alp = alp_router.bridge_for_model(ex["model_code"], fallback_default=False)
                        if alp and alp.is_configured:
                            alp.close_position_or_spread(
                                ticker=ex["ticker"],
                                structure_kind=ex["structure_kind"],
                                legs=ex["legs"],
                                is_crypto=is_crypto,
                                db=db,
                                company_id=ex["company_id"],
                                source_id=ex["model_code"],
                                exit_reason=ex["exit_reason"],
                                created_by="auto_model",
                            )
                for mo in ibkr_mirror_queue:
                    is_crypto = mo.get("sector") == "Crypto"
                    targets_alp: list[tuple[Any, float]] = []
                    for _uh, alp_router in user_routers:
                        master_alp = alp_router.bridge_for_all_models()
                        alp = alp_router.bridge_for_model(mo["model_code"], fallback_default=False)
                        if alp and alp.is_configured:
                            targets_alp.append((alp, float(mo["notional_usd"])))
                        if master_alp and master_alp.is_configured and (alp is None or master_alp.slot_label != alp.slot_label):
                            targets_alp.append((master_alp, min(float(mo["notional_usd"]), 3500.0)))

                    for tgt_alp, tgt_notional in targets_alp:
                        if mo["structure_kind"] in ("call_spread", "put_spread") and len(mo["legs"]) == 2:
                            tgt_alp.submit_multi_leg_option_spread(
                                ticker=mo["ticker"],
                                structure_kind=mo["structure_kind"],
                                legs=mo["legs"],
                                notional_usd=tgt_notional,
                                net_debit=mo.get("net_debit"),
                                db=db,
                                company_id=mo["company_id"],
                                source_type="model_portfolio",
                                source_id=mo["model_code"],
                                code_or_handle=mo["model_code"],
                                created_by="auto_model",
                            )
                        else:
                            tgt_alp.submit_paper_equity_order(
                                ticker=mo["ticker"],
                                side="buy" if mo["direction"] == "bullish" else "sell",
                                notional_usd=tgt_notional,
                                spot_px=mo["spot_px"],
                                stop_px=mo["stop_px"],
                                target_px=mo["target_px"],
                                is_crypto=is_crypto,
                                db=db,
                                company_id=mo["company_id"],
                                source_type="model_portfolio",
                                source_id=mo["model_code"],
                                code_or_handle=mo["model_code"],
                                created_by="auto_model",
                            )
                    if ibkr_bridge and ibkr_bridge.is_enabled and not is_crypto:
                        ibkr_bridge.submit_order(
                            db,
                            company_id=mo["company_id"],
                            ticker=mo["ticker"],
                            structure_kind=mo["structure_kind"],
                            direction=mo["direction"],
                            notional_usd=mo["notional_usd"],
                            spot_px=mo["spot_px"],
                            stop_px=mo["stop_px"],
                            target_px=mo["target_px"],
                            legs=mo["legs"],
                            source_type="model_portfolio",
                            source_id=mo["model_code"],
                            code_or_handle=mo["model_code"],
                            created_by="auto_model",
                            live_confirmed=False,
                        )
        except Exception as exc:  # noqa: BLE001
            log.warning("Paper broker mirror pass skipped: %s", exc)

    log.info("Model portfolios rebalanced: %s", totals)
    return totals


def sync_open_model_positions_to_alpaca(
    db: Database,
    settings,
    portfolio_code: str,
    *,
    actor: str = "bud",
) -> dict[str, Any]:
    """Idempotently mirrors currently open positions of `portfolio_code` into its bound Alpaca Paper account."""
    from bfc.ops.alpaca import AlpacaAccountRouter

    router = AlpacaAccountRouter.for_user(settings, db, user_handle=actor)
    alp = router.bridge_for_model(portfolio_code, fallback_default=True)
    if not alp or not alp.is_configured:
        raise ValueError(f"No Alpaca Paper account is connected for @{actor}.")

    summary = alp.get_account_summary()
    import re as _re

    def _root_sym(raw: str | None) -> str:
        s = str(raw or "").upper().strip()
        m = _re.match(r"^([A-Z]+)\d{6}[CP]\d{8}$", s)
        return m.group(1) if m else s

    existing_syms = {_root_sym(p.get("symbol")) for p in summary.get("positions", []) if p.get("symbol")}
    existing_syms |= {
        _root_sym(o.get("symbol"))
        for o in summary.get("orders", [])
        if o.get("symbol") and o.get("status") in ("new", "accepted", "pending_new", "partially_filled", "held")
    }

    with db.connection() as conn:
        pf = conn.execute("SELECT id, code, name FROM model_portfolios WHERE code = %s", (portfolio_code,)).fetchone()
        if not pf:
            raise ValueError(f"Model portfolio '{portfolio_code}' not found")
        positions = conn.execute(
            """
            SELECT p.id, p.company_id, p.ticker, p.sector, p.direction, p.structure_kind,
                   p.structure_spec, p.allocated_usd::float8 AS allocated_usd,
                   COALESCE(p.mark_px, p.entry_px)::float8 AS px,
                   p.stop_px::float8 AS stop_px, p.target_px::float8 AS target_px
            FROM model_portfolio_positions p
            WHERE p.portfolio_id = %s AND p.status = 'open'
            ORDER BY p.allocated_usd DESC
            """,
            (pf["id"],),
        ).fetchall()

    submitted = 0
    skipped = 0
    rejected = 0
    details: list[dict[str, Any]] = []

    for pos in positions:
        tkr = str(pos["ticker"]).upper()
        is_crypto = str(pos["sector"] or "") == "Crypto"
        check_sym = f"{tkr}USD" if is_crypto else tkr
        spec = pos["structure_spec"] if isinstance(pos["structure_spec"], dict) else {}
        legs = spec.get("legs") or []

        if check_sym in existing_syms or tkr in existing_syms:
            skipped += 1
            details.append({"ticker": tkr, "result": "skipped_already_held"})
            continue

        if pos["structure_kind"] in ("call_spread", "put_spread") and len(legs) == 2:
            res = alp.submit_multi_leg_option_spread(
                ticker=tkr,
                structure_kind=pos["structure_kind"],
                legs=legs,
                notional_usd=float(pos["allocated_usd"]),
                net_debit=spec.get("net_debit"),
                db=db,
                company_id=int(pos["company_id"]),
                source_type="model_portfolio",
                source_id=pf["code"],
                code_or_handle=pf["code"],
                created_by=actor,
            )
        else:
            res = alp.submit_paper_equity_order(
                ticker=tkr,
                side="buy" if pos["direction"] == "bullish" else "sell",
                notional_usd=float(pos["allocated_usd"]),
                spot_px=float(pos["px"]),
                stop_px=float(pos["stop_px"]) if pos["stop_px"] else None,
                target_px=float(pos["target_px"]) if pos["target_px"] else None,
                is_crypto=is_crypto,
                db=db,
                company_id=int(pos["company_id"]),
                source_type="model_portfolio",
                source_id=pf["code"],
                code_or_handle=pf["code"],
                created_by=actor,
            )
        if res.get("submitted"):
            submitted += 1
            existing_syms.add(tkr)
            details.append({"ticker": tkr, "result": "submitted", "status": res.get("status")})
        else:
            rejected += 1
            details.append({"ticker": tkr, "result": res.get("status", "rejected"), "reason": res.get("error") or res.get("reason")})

    return {
        "portfolio_code": pf["code"],
        "portfolio_name": pf["name"],
        "alpaca_slot": alp.slot_label,
        "alpaca_account": summary.get("account_number"),
        "submitted": submitted,
        "skipped": skipped,
        "rejected": rejected,
        "details": details,
    }


def sync_all_models_to_master_alpaca(
    db: Database,
    settings,
    *,
    actor: str = "bud",
    per_symbol_usd: float = 3500.0,
) -> dict[str, Any]:
    """Deduplicates all open positions across all active Model Portfolios and mirrors into Account #3 (all_models)."""
    import re as _re
    from bfc.ops.alpaca import AlpacaAccountRouter

    alp = AlpacaAccountRouter.for_user(settings, db, user_handle=actor).bridge_for_all_models()
    if not alp or not alp.is_configured:
        raise ValueError(f"No Alpaca Paper account is bound to `all_models` for @{actor}.")

    summary = alp.get_account_summary()

    def _root_sym(raw: str | None) -> str:
        s = str(raw or "").upper().strip()
        m = _re.match(r"^([A-Z]+)\d{6}[CP]\d{8}$", s)
        return m.group(1) if m else s

    existing_syms = {_root_sym(p.get("symbol")) for p in summary.get("positions", []) if p.get("symbol")}
    existing_syms |= {
        _root_sym(o.get("symbol"))
        for o in summary.get("orders", [])
        if o.get("symbol") and o.get("status") in ("new", "accepted", "pending_new", "partially_filled", "held")
    }

    with db.connection() as conn:
        # One representative row per unique ticker across all active models (option spreads preferred, highest |score| first)
        positions = conn.execute(
            """
            SELECT DISTINCT ON (p.company_id)
                   p.company_id, p.ticker, p.sector, p.direction, p.structure_kind,
                   p.structure_spec, COALESCE(p.mark_px, p.entry_px)::float8 AS px,
                   p.stop_px::float8 AS stop_px, p.target_px::float8 AS target_px,
                   mp.code AS model_code
            FROM model_portfolio_positions p
            JOIN model_portfolios mp ON mp.id = p.portfolio_id
            WHERE mp.is_active = true AND p.status = 'open'
            ORDER BY p.company_id,
                     (p.structure_kind IN ('call_spread','put_spread')) DESC,
                     ABS(p.entry_consensus_score) DESC
            """
        ).fetchall()

    submitted = 0
    skipped = 0
    rejected = 0
    details: list[dict[str, Any]] = []

    for pos in positions:
        tkr = str(pos["ticker"]).upper()
        is_crypto = str(pos["sector"] or "") == "Crypto"
        if is_crypto and pos["direction"] != "bullish":
            skipped += 1
            details.append({"ticker": tkr, "result": "skipped_crypto_short_local_only"})
            continue
        if tkr in existing_syms or f"{tkr}USD" in existing_syms:
            skipped += 1
            details.append({"ticker": tkr, "result": "skipped_already_held"})
            continue

        spec = pos["structure_spec"] if isinstance(pos["structure_spec"], dict) else {}
        legs = spec.get("legs") or []
        if pos["structure_kind"] in ("call_spread", "put_spread") and len(legs) == 2:
            res = alp.submit_multi_leg_option_spread(
                ticker=tkr,
                structure_kind=pos["structure_kind"],
                legs=legs,
                notional_usd=per_symbol_usd,
                net_debit=spec.get("net_debit"),
                db=db,
                company_id=int(pos["company_id"]),
                source_type="model_portfolio",
                source_id=f"all_{pos['model_code']}",
                code_or_handle=pos["model_code"],
                created_by=actor,
            )
        else:
            res = alp.submit_paper_equity_order(
                ticker=tkr,
                side="buy" if pos["direction"] == "bullish" else "sell",
                notional_usd=per_symbol_usd,
                spot_px=float(pos["px"]),
                stop_px=float(pos["stop_px"]) if pos["stop_px"] else None,
                target_px=float(pos["target_px"]) if pos["target_px"] else None,
                is_crypto=is_crypto,
                db=db,
                company_id=int(pos["company_id"]),
                source_type="model_portfolio",
                source_id=f"all_{pos['model_code']}",
                code_or_handle=pos["model_code"],
                created_by=actor,
            )
        if res.get("submitted"):
            submitted += 1
            existing_syms.add(tkr)
            details.append({"ticker": tkr, "result": "submitted", "model": pos["model_code"], "status": res.get("status")})
        else:
            rejected += 1
            details.append({"ticker": tkr, "result": res.get("status", "rejected"), "reason": res.get("error") or res.get("reason")})

    return {
        "alpaca_slot": alp.slot_label,
        "alpaca_account": summary.get("account_number"),
        "unique_symbols": len(positions),
        "per_symbol_usd": per_symbol_usd,
        "submitted": submitted,
        "skipped": skipped,
        "rejected": rejected,
        "details": details,
    }


def fetch_model_portfolios_overview(db: Database) -> dict[str, Any]:
    """Returns all model portfolios with live NAV, P&L, alpha vs SPY, and comparison curves."""
    with db.connection() as conn:
        portfolios = conn.execute("SELECT * FROM model_portfolios ORDER BY id ASC").fetchall()
        pos_agg_rows = conn.execute(
            """
            SELECT
                portfolio_id,
                COUNT(*) FILTER (WHERE status = 'open') AS open_positions,
                COUNT(*) FILTER (WHERE status = 'closed') AS closed_trades,
                COALESCE(SUM(allocated_usd) FILTER (WHERE status = 'open'), 0)::float8 AS deployed_usd,
                COALESCE(SUM(unrealized_usd) FILTER (WHERE status = 'open'), 0)::float8 AS unrealized_usd,
                COALESCE(SUM(realized_usd) FILTER (WHERE status = 'closed'), 0)::float8 AS realized_usd,
                COALESCE(SUM(r_multiple), 0)::float8 AS total_r,
                COUNT(*) FILTER (
                    WHERE (status = 'closed' AND realized_usd > 0)
                       OR (status = 'open' AND unrealized_usd > 0)
                ) AS winning_trades,
                COUNT(*) FILTER (
                    WHERE (status = 'closed' AND realized_usd <> 0)
                       OR (status = 'open' AND unrealized_usd <> 0)
                ) AS non_flat_trades,
                COUNT(*) FILTER (WHERE status = 'open' AND direction = 'bullish') AS open_longs,
                COUNT(*) FILTER (WHERE status = 'open' AND direction = 'bearish') AS open_shorts
            FROM model_portfolio_positions
            GROUP BY portfolio_id
            """
        ).fetchall()
        agg_by_pid = {int(r["portfolio_id"]): dict(r) for r in pos_agg_rows}

        nav_rows = conn.execute(
            """
            SELECT portfolio_id, snap_date::text AS snap_date,
                   nav_usd::float8 AS nav_usd,
                   total_return_pct::float8 AS total_return_pct,
                   spy_return_pct::float8 AS spy_return_pct
            FROM model_portfolio_nav_history
            ORDER BY snap_date ASC, portfolio_id ASC
            """
        ).fetchall()

    nav_by_pid: dict[int, list[dict[str, Any]]] = {}
    for nr in nav_rows:
        nav_by_pid.setdefault(int(nr["portfolio_id"]), []).append(dict(nr))

    items: list[dict[str, Any]] = []
    for pf in portfolios:
        pid = int(pf["id"])
        agg = agg_by_pid.get(pid, {})
        start_cap = float(pf["starting_capital_usd"])
        deployed = float(agg.get("deployed_usd") or 0.0)
        unreal = float(agg.get("unrealized_usd") or 0.0)
        real = float(agg.get("realized_usd") or 0.0)
        nav = round(start_cap + real + unreal, 2)
        cash = round(max(0.0, start_cap + real - deployed), 2)
        pnl_usd = round(real + unreal, 2)
        ret_pct = round(((nav / start_cap) - 1.0) * 100.0, 2)
        curve = nav_by_pid.get(pid, [])
        spy_ret = float(curve[-1]["spy_return_pct"]) if curve else 0.0
        non_flat = int(agg.get("non_flat_trades") or 0)
        wins = int(agg.get("winning_trades") or 0)
        wr = round(100.0 * wins / non_flat, 1) if non_flat > 0 else None

        items.append(
            {
                "id": pid,
                "code": pf["code"],
                "name": pf["name"],
                "tagline": pf["tagline"],
                "style_badge": pf["style_badge"],
                "is_active": bool(pf["is_active"]),
                "mirror_to_ibkr": bool(pf.get("mirror_to_ibkr", False)),
                "rules": {
                    "min_abs_score": float(pf["min_abs_score"]),
                    "min_desks_reporting": int(pf["min_desks_reporting"]),
                    "min_directional_pct": float(pf["min_directional_pct"]),
                    "direction_mode": pf["direction_mode"],
                    "instrument_mode": pf["instrument_mode"],
                    "universe_packs": pf["universe_packs"],
                    "sector_filter": pf["sector_filter"],
                    "max_positions": int(pf["max_positions"]),
                    "position_size_pct": float(pf["position_size_pct"]),
                    "stop_loss_pct": float(pf["stop_loss_pct"]),
                    "take_profit_pct": float(pf["take_profit_pct"]),
                    "max_hold_days": int(pf["max_hold_days"]),
                    "auto_exit_on_reversal": bool(pf["auto_exit_on_reversal"]),
                },
                "metrics": {
                    "starting_capital_usd": start_cap,
                    "nav_usd": nav,
                    "cash_usd": cash,
                    "deployed_usd": round(deployed, 2),
                    "deployed_pct": round(100.0 * deployed / max(1.0, nav), 1),
                    "pnl_usd": pnl_usd,
                    "total_return_pct": ret_pct,
                    "spy_return_pct": spy_ret,
                    "alpha_vs_spy_pct": round(ret_pct - spy_ret, 2),
                    "total_r": round(float(agg.get("total_r") or 0.0), 2),
                    "open_positions": int(agg.get("open_positions") or 0),
                    "open_longs": int(agg.get("open_longs") or 0),
                    "open_shorts": int(agg.get("open_shorts") or 0),
                    "closed_trades": int(agg.get("closed_trades") or 0),
                    "win_rate_pct": wr,
                },
                "nav_history": curve,
            }
        )

    return {"portfolios": items}


def fetch_model_portfolio_detail(db: Database, code: str) -> dict[str, Any] | None:
    """Returns full rules, summary, and open/closed positions for one model portfolio."""
    overview = fetch_model_portfolios_overview(db)
    pf = next((p for p in overview["portfolios"] if p["code"] == code), None)
    if not pf:
        return None
    with db.connection() as conn:
        positions = conn.execute(
            """
            SELECT p.id, p.company_id, p.ticker,
                   COALESCE(c.name, p.ticker) AS company_name,
                   p.sector, p.direction, p.structure_kind, p.structure_spec,
                   p.entry_consensus_score::float8 AS entry_consensus_score,
                   p.entry_alignment, p.entry_rationale,
                   p.allocated_usd::float8 AS allocated_usd,
                   p.shares_or_contracts::float8 AS shares_or_contracts,
                   p.entry_px::float8 AS entry_px,
                   p.mark_px::float8 AS mark_px,
                   p.exit_px::float8 AS exit_px,
                   p.stop_px::float8 AS stop_px,
                   p.target_px::float8 AS target_px,
                   p.unrealized_pct::float8 AS unrealized_pct,
                   p.unrealized_usd::float8 AS unrealized_usd,
                   p.realized_pct::float8 AS realized_pct,
                   p.realized_usd::float8 AS realized_usd,
                   p.r_multiple::float8 AS r_multiple,
                   p.status, p.exit_reason, p.opened_at, p.closed_at
            FROM model_portfolio_positions p
            LEFT JOIN companies c ON c.id = p.company_id
            WHERE p.portfolio_id = %s
            ORDER BY (p.status = 'open') DESC, ABS(p.entry_consensus_score) DESC, p.opened_at DESC
            LIMIT 200
            """,
            (pf["id"],),
        ).fetchall()
    return {"portfolio": pf, "positions": [dict(r) for r in positions]}


def create_custom_model_portfolio(db: Database, payload: dict[str, Any]) -> dict[str, Any]:
    """Creates a new user-defined automated model paper portfolio and returns it."""
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("Portfolio name is required")
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:36] or "custom_model"
    code = str(payload.get("code") or slug).strip().lower()
    packs = payload.get("universe_packs") or None
    if isinstance(packs, list) and not packs:
        packs = None
    sectors = payload.get("sector_filter") or None
    if isinstance(sectors, list) and not sectors:
        sectors = None

    with db.connection() as conn:
        row = conn.execute(
            """
            INSERT INTO model_portfolios (
                code, name, tagline, style_badge, starting_capital_usd,
                min_abs_score, min_desks_reporting, min_directional_pct,
                direction_mode, instrument_mode, universe_packs, sector_filter,
                require_bear_critic, require_liquidity_ok,
                max_positions, position_size_pct, stop_loss_pct, take_profit_pct,
                max_hold_days, auto_exit_on_reversal
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id, code, name
            """,
            (
                code,
                name,
                str(payload.get("tagline") or "Custom automated paper strategy."),
                str(payload.get("style_badge") or "Custom Model"),
                float(payload.get("starting_capital_usd") or 100000.0),
                float(payload.get("min_abs_score") or 0.50),
                int(payload.get("min_desks_reporting") or 10),
                float(payload.get("min_directional_pct") or 0.58),
                str(payload.get("direction_mode") or "long_short"),
                str(payload.get("instrument_mode") or "equity"),
                packs,
                sectors,
                bool(payload.get("require_bear_critic", True)),
                bool(payload.get("require_liquidity_ok", True)),
                int(payload.get("max_positions") or 15),
                float(payload.get("position_size_pct") or 6.5),
                float(payload.get("stop_loss_pct") or 8.0),
                float(payload.get("take_profit_pct") or 20.0),
                int(payload.get("max_hold_days") or 45),
                bool(payload.get("auto_exit_on_reversal", True)),
            ),
        ).fetchone()
        conn.commit()
    assert row is not None
    return dict(row)


def close_model_position_manual(db: Database, pos_id: int) -> dict[str, Any] | None:
    """Manually closes an open model portfolio position at latest TimescaleDB close."""
    with db.connection() as conn:
        pos = conn.execute(
            """
            SELECT p.*, mp.stop_loss_pct::float8 AS stop_loss_pct
            FROM model_portfolio_positions p
            JOIN model_portfolios mp ON mp.id = p.portfolio_id
            WHERE p.id = %s AND p.status = 'open'
            """,
            (pos_id,),
        ).fetchone()
        if not pos:
            return None
        px_row = conn.execute(
            "SELECT close::float8 AS close FROM market_bars_1m WHERE company_id = %s ORDER BY ts DESC LIMIT 1",
            (pos["company_id"],),
        ).fetchone()
        mark = float(px_row["close"]) if px_row else float(pos["mark_px"] or pos["entry_px"])
        ret_pct, pnl_usd, r_mult = compute_position_pnl(
            entry_px=float(pos["entry_px"]),
            mark_px=mark,
            direction=pos["direction"],
            structure_kind=pos["structure_kind"],
            structure_spec=pos["structure_spec"],
            allocated_usd=float(pos["allocated_usd"]),
            stop_loss_pct=float(pos["stop_loss_pct"]),
        )
        updated = conn.execute(
            """
            UPDATE model_portfolio_positions
            SET status = 'closed', exit_px = %s, mark_px = %s,
                realized_pct = %s, realized_usd = %s,
                unrealized_pct = 0, unrealized_usd = 0,
                r_multiple = %s, exit_reason = 'manual',
                closed_at = now(), updated_at = now()
            WHERE id = %s
            RETURNING id, ticker, exit_px::float8 AS exit_px, realized_pct::float8 AS realized_pct,
                      realized_usd::float8 AS realized_usd, r_multiple::float8 AS r_multiple
            """,
            (mark, mark, ret_pct, pnl_usd, r_mult, pos_id),
        ).fetchone()
        conn.commit()
    return dict(updated) if updated else None
