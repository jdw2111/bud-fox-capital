"""Institutional Options Strategy Opportunity Finder & R:R Edge Scanner ($0 LLM).

Scans the live optionable universe (`options_chain_snapshots` + `options_surface_daily`
+ `market_bars_1m` + `v_user_consensus_signals` + `corporate_events`) to surface
high-R:R, liquid, vol-regime-aligned trades across 8 thoughtful playbooks:
  1. `call_spread`     — Best R:R Bull Call Spreads (BE inside Implied Move + Cheap/Fair Vol + Bullish Desks)
  2. `put_spread`      — Best R:R Bear Put Spreads (Downside Asymmetry + Bearish Desks)
  3. `iron_condor`     — Rich-Vol Iron Condors (Positive VRP + High IVR + Catalyst Guard)
  4. `cheap_convexity` — Cheap Vol Long Calls / Puts / Straddles (IV30 << HV30 + Low IVR)
  5. `leaps_call`      — Best Low-Carry, High-Leverage 120D–540D LEAPS Stock Replacements (~0.80Δ)
  6. `pmcc_diagonal`   — Upside-Protected PMCC Diagonals (LEAPS + 30–45D Monthly Short-Call Yield)
  7. `gamma_flow`      — Gamma Squeeze Watch & Fresh Institutional Sweeps (Call Wall + Vol/OI Surge)
  8. `calendar_spread` — Backwardation / Event-Kink Long Calendar Spreads (Front IV >> Back IV)
"""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from bfc.db import Database
from bfc.ops.options_vol_history import bs_greeks, compute_rolling_hv

log = logging.getLogger("bfc.ops.options_scanner")

_SCAN_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_SCAN_TTL_SEC = 180.0

VALID_STRATEGIES = (
    "call_spread",
    "put_spread",
    "iron_condor",
    "cheap_convexity",
    "leaps_call",
    "pmcc_diagonal",
    "gamma_flow",
    "calendar_spread",
)


def _mid(c: dict[str, Any]) -> float:
    b = float(c.get("bid") or 0.0)
    a = float(c.get("ask") or 0.0)
    lp = float(c.get("last_price") or 0.0)
    if b > 0 and a > 0:
        return round((b + a) / 2.0, 2)
    return round(max(b, a, lp, 0.0), 2)


def _spread_pct(c: dict[str, Any]) -> float:
    b = float(c.get("bid") or 0.0)
    a = float(c.get("ask") or 0.0)
    if b > 0 and a > 0 and a >= b:
        return round(((a - b) / ((a + b) / 2.0)) * 100.0, 1)
    return 50.0


def _leg_delta(c: dict[str, Any], spot: float, dte: int, rf_rate: float) -> float:
    if c.get("delta") is not None:
        return float(c["delta"])
    iv = float(c.get("iv") or 0.0)
    right = str(c.get("option_right") or "C").upper()
    g = bs_greeks(spot, float(c["strike"]), max(dte, 1) / 365.0, rf_rate, iv if 0.03 <= iv <= 4.0 else 0.38, right)
    return float(g["delta"])


def _leg_greeks(c: dict[str, Any], spot: float, dte: int, rf_rate: float) -> dict[str, float]:
    iv = float(c.get("iv") or 0.0)
    right = str(c.get("option_right") or "C").upper()
    g = bs_greeks(spot, float(c["strike"]), max(dte, 1) / 365.0, rf_rate, iv if 0.03 <= iv <= 4.0 else 0.38, right)
    return {
        "delta": float(c["delta"]) if c.get("delta") is not None else g["delta"],
        "gamma": float(c["gamma"]) if c.get("gamma") is not None else g["gamma"],
        "theta": float(c["theta"]) if c.get("theta") is not None else g["theta_per_day"],
        "vega": float(c["vega"]) if c.get("vega") is not None else g["vega_per_1pct"],
    }


def _atm_implied_move_pct(calls: list[dict[str, Any]], puts: list[dict[str, Any]], spot: float, dte: int) -> float | None:
    if not spot or spot <= 0:
        return None
    ac = min(calls, key=lambda x: abs(x["strike"] - spot)) if calls else None
    ap = min(puts, key=lambda x: abs(x["strike"] - spot)) if puts else None
    if ac and ap and abs(ac["strike"] - spot) / spot <= 0.10:
        m = _mid(ac) + _mid(ap)
        if m > 0:
            return round((m / spot) * 100.0, 1)
    ivs = [float(x["iv"]) for x in (ac, ap) if x and x.get("iv") and 0.03 < float(x["iv"]) < 4.0]
    if ivs:
        return round((sum(ivs) / len(ivs)) * math.sqrt(max(dte, 1) / 365.0) * 100.0, 1)
    return None


def score_vertical_spread_candidate(
    *,
    rr: float,
    be_move_pct: float,
    implied_move_pct: float | None,
    vrp_pts: float | None,
    iv_rank: float | None,
    consensus_score: float | None,
    is_bullish: bool,
    min_oi: int,
    max_spread_pct: float,
    catalyst_before_exp: bool,
) -> tuple[float, list[str]]:
    """Computes a thoughtful 0-100 institutional edge score & concise reasons for a vertical debit spread."""
    score = 35.0
    reasons: list[str] = []

    # 1. Reward:Risk asymmetry (sweet spot 1.5x–4.5x; ultra-high 8x+ lottery spreads penalized unless BE is realistic)
    rr_pts = min(24.0, max(0.0, (min(rr, 4.5) - 0.8) * 6.8))
    score += rr_pts
    if rr >= 2.0:
        reasons.append(f"{rr:.1f}x R:R")

    # 2. Breakeven vs. Implied Move (the single most important sanity check on any debit trade!)
    if implied_move_pct and implied_move_pct > 0:
        be_ratio = abs(be_move_pct) / implied_move_pct
        if be_ratio <= 0.45:
            score += 18.0
            reasons.append(f"BE inside {be_ratio:.2f}x implied move")
        elif be_ratio <= 0.70:
            score += 11.0
            reasons.append(f"BE inside {be_ratio:.2f}x implied move")
        elif be_ratio <= 1.0:
            score += 4.0
        else:
            score -= min(18.0, (be_ratio - 1.0) * 18.0)

    # 3. Volatility cheapness (prefer buying spreads when IV isn't stretched above realized HV)
    if vrp_pts is not None:
        if vrp_pts <= -3.0:
            score += 10.0
            reasons.append(f"cheap vol ({vrp_pts:+.0f} pts VRP)")
        elif vrp_pts <= 4.0:
            score += 5.0
        elif vrp_pts >= 12.0:
            score -= 6.0
    if iv_rank is not None and iv_rank <= 30.0:
        score += 5.0

    # 4. Bud Fox Desk Consensus alignment
    if consensus_score is not None:
        aligned = consensus_score if is_bullish else -consensus_score
        if aligned >= 0.55:
            score += 14.0
            reasons.append(f"strong desk conviction ({consensus_score:+.2f})")
        elif aligned >= 0.25:
            score += 8.0
            reasons.append(f"aligned desks ({consensus_score:+.2f})")
        elif aligned <= -0.25:
            score -= 12.0

    # 5. Liquidity & execution quality
    if min_oi >= 500:
        score += 6.0
    elif min_oi >= 100:
        score += 3.0
    elif min_oi < 20:
        score -= 8.0
    if max_spread_pct <= 8.0:
        score += 5.0
        reasons.append("tight bid/ask")
    elif max_spread_pct >= 22.0:
        score -= 8.0

    if catalyst_before_exp:
        reasons.append("catalyst before expiry")

    return round(max(0.0, min(100.0, score)), 1), reasons


def scan_options_opportunities(
    db: Database,
    *,
    strategy: str = "call_spread",
    user_handle: str = "bud",
    min_rr: float = 1.5,
    direction: str = "aligned",     # aligned | bullish | bearish | any
    vol_filter: str = "smart",      # smart | cheap | rich | any
    sector: str = "",
    avoid_catalyst: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    """Scans the optionable universe for best R:R and regime-aligned options opportunities."""
    strat = strategy.strip().lower()
    if strat not in VALID_STRATEGIES:
        strat = "call_spread"
    min_rr = max(0.0, min(float(min_rr), 15.0))
    limit = max(5, min(int(limit), 50))
    sec_clean = (sector or "").strip()

    cache_key = (strat, user_handle, round(min_rr, 2), direction, vol_filter, sec_clean, bool(avoid_catalyst), limit)
    now_m = time.monotonic()
    hit = _SCAN_CACHE.get(cache_key)
    if hit and (now_m - hit[0]) < _SCAN_TTL_SEC:
        return hit[1]

    today_d = date.today()
    t0 = time.monotonic()

    with db.connection() as conn:
        rf_row = conn.execute(
            "SELECT COALESCE(fed_funds, 4.5)::float8 AS rf FROM macro_regime_daily ORDER BY obs_date DESC LIMIT 1"
        ).fetchone()
        rf_rate = (float(rf_row["rf"]) / 100.0) if rf_row else 0.045

        u_row = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        uid = u_row["id"] if u_row else None

        # Determine DTE filter & candidate ordering optimized for the chosen strategy
        needs_leaps = strat in ("leaps_call", "pmcc_diagonal")
        needs_quarterly = strat in ("calendar_spread",)
        min_req_dte = 120 if needs_leaps else (75 if needs_quarterly else 14)

        order_clause = "COALESCE(c.adv_usd_20d, 0) DESC"
        if strat == "call_spread" or strat in ("leaps_call", "pmcc_diagonal"):
            order_clause = "COALESCE(cs.consensus_score, 0) DESC, COALESCE(c.adv_usd_20d, 0) DESC"
        elif strat == "put_spread":
            order_clause = "COALESCE(cs.consensus_score, 0) ASC, COALESCE(c.adv_usd_20d, 0) DESC"
        elif strat == "iron_condor":
            order_clause = "COALESCE(osurf.iv_rank_252d, 50) DESC, COALESCE(osurf.iv30, 0) DESC, COALESCE(c.adv_usd_20d, 0) DESC"
        elif strat == "cheap_convexity":
            order_clause = "COALESCE(osurf.iv_rank_252d, 50) ASC, ABS(COALESCE(cs.consensus_score, 0)) DESC, COALESCE(c.adv_usd_20d, 0) DESC"
        elif strat == "calendar_spread":
            order_clause = "COALESCE(osurf.term_slope, -9) DESC, COALESCE(c.adv_usd_20d, 0) DESC"
        elif strat == "gamma_flow":
            order_clause = "COALESCE(osurf.total_call_vol, 0) DESC, COALESCE(c.adv_usd_20d, 0) DESC"

        sec_sql = "AND c.sector = %s" if sec_clean else ""
        params: list[Any] = [min_req_dte]
        if uid is not None:
            params.append(uid)
        if sec_clean:
            params.append(sec_clean)
        params.append(125)

        cs_join = (
            "LEFT JOIN v_user_consensus_signals cs ON cs.user_id = %s AND cs.company_id = c.id"
            if uid is not None
            else "LEFT JOIN (SELECT NULL::bigint AS company_id, NULL::float8 AS consensus_score, 0 AS bullish_desks, 0 AS bearish_desks, 0 AS desks_reporting) cs ON FALSE"
        )

        cand_rows = conn.execute(
            f"""
            WITH opt_cids AS (
                SELECT company_id,
                       MAX(ts) AS max_ts,
                       MAX(expiry_date - CURRENT_DATE) AS max_dte
                FROM options_chain_snapshots
                WHERE ts >= now() - INTERVAL '7 days'
                  AND expiry_date >= CURRENT_DATE + 7
                GROUP BY company_id
                HAVING MAX(expiry_date - CURRENT_DATE) >= %s
            ),
            latest_px AS (
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS spot_px
                FROM market_bars_1m
                WHERE ts >= now() - INTERVAL '14 days'
                ORDER BY company_id, ts DESC
            ),
            latest_surf AS (
                SELECT DISTINCT ON (company_id)
                       company_id,
                       iv30::float8 AS iv30,
                       iv60::float8 AS iv60,
                       term_slope::float8 AS term_slope,
                       iv_rank_252d::float8 AS iv_rank_252d,
                       total_call_vol,
                       total_put_vol
                FROM options_surface_daily
                ORDER BY company_id, trade_date DESC
            )
            SELECT c.id, c.ticker, c.name, c.sector, c.adv_usd_20d::float8 AS adv_usd,
                   lp.spot_px, oc.max_ts, oc.max_dte,
                   cs.consensus_score::float8 AS consensus_score,
                   COALESCE(cs.bullish_desks, 0) AS bullish_desks,
                   COALESCE(cs.bearish_desks, 0) AS bearish_desks,
                   COALESCE(cs.desks_reporting, 0) AS desks_reporting,
                   osurf.iv30, osurf.iv60, osurf.term_slope, osurf.iv_rank_252d
            FROM opt_cids oc
            JOIN companies c ON c.id = oc.company_id
            JOIN latest_px lp ON lp.company_id = c.id
            LEFT JOIN latest_surf osurf ON osurf.company_id = c.id
            {cs_join}
            WHERE c.is_active
              AND NOT c.is_etf
              AND COALESCE(c.sector, '') <> 'Crypto'
              AND lp.spot_px >= 5.0
              {sec_sql}
            ORDER BY {order_clause}
            LIMIT %s
            """,
            tuple(params),
        ).fetchall()

        if not cand_rows:
            return {
                "strategy": strat,
                "scanned_tickers": 0,
                "rf_rate_pct": round(rf_rate * 100.0, 2),
                "sectors": [],
                "opportunities": [],
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        cids = [int(r["id"]) for r in cand_rows]
        cand_map = {int(r["id"]): dict(r) for r in cand_rows}

        # Pull sectors list for dropdown
        sec_rows = conn.execute(
            """
            SELECT DISTINCT c.sector
            FROM companies c
            WHERE c.is_active AND NOT c.is_etf AND COALESCE(c.sector, '') NOT IN ('', 'Crypto', 'Unknown')
            ORDER BY 1
            """
        ).fetchall()
        sectors_all = [str(r["sector"]) for r in sec_rows]

        # Pull upcoming catalysts within 95 days for Catalyst Guard
        ev_rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id) company_id, event_type, event_date, title
            FROM corporate_events
            WHERE company_id = ANY(%s)
              AND event_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 95
              AND event_type IN ('earnings', 'clinical_readout', 'fda_pdufa', 'fda_adcomm')
            ORDER BY company_id, event_date ASC
            """,
            (cids,),
        ).fetchall()
        next_ev_by_cid = {int(r["company_id"]): dict(r) for r in ev_rows}

        # Pull trailing 55 calendar days of closes for exact HV30 on all candidates
        px_hist = conn.execute(
            """
            SELECT company_id, ts::date AS d, last(close, ts)::float8 AS close
            FROM market_bars_1m
            WHERE company_id = ANY(%s)
              AND ts >= now() - INTERVAL '65 days'
            GROUP BY 1, 2
            ORDER BY 1 ASC, 2 ASC
            """,
            (cids,),
        ).fetchall()
        closes_by_cid: dict[int, list[float]] = defaultdict(list)
        for pr in px_hist:
            if pr["close"] and float(pr["close"]) > 0:
                closes_by_cid[int(pr["company_id"])].append(float(pr["close"]))
        hv30_by_cid: dict[int, float | None] = {}
        for cid_k, cls_list in closes_by_cid.items():
            hv_arr = compute_rolling_hv(cls_list, 20 if len(cls_list) < 32 else 30)
            hv30_by_cid[cid_k] = hv_arr[-1] if hv_arr else None

        # Pull latest liquid contracts for these candidates in ONE query
        dte_hi = 580 if (needs_leaps or needs_quarterly) else 80
        chain_rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id, expiry_date, option_right, strike)
                   company_id, expiry_date, option_right,
                   strike::float8 AS strike,
                   bid::float8 AS bid, ask::float8 AS ask, last_price::float8 AS last_price,
                   iv::float8 AS iv, delta::float8 AS delta, gamma::float8 AS gamma,
                   theta::float8 AS theta, vega::float8 AS vega,
                   COALESCE(open_interest, 0) AS oi, COALESCE(volume, 0) AS volume
            FROM options_chain_snapshots
            WHERE company_id = ANY(%s)
              AND ts >= now() - INTERVAL '7 days'
              AND expiry_date BETWEEN CURRENT_DATE + 7 AND CURRENT_DATE + (%s || ' days')::interval
              AND COALESCE(ask, last_price, 0) > 0.05
            ORDER BY company_id ASC, expiry_date ASC, option_right ASC, strike ASC, ts DESC
            """,
            (cids, str(dte_hi)),
        ).fetchall()

    # Group contracts by company -> expiry -> right
    chains_by_cid: dict[int, dict[date, dict[str, list[dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(lambda: {"C": [], "P": []})
    )
    for r in chain_rows:
        cid_k = int(r["company_id"])
        spot = float(cand_map[cid_k]["spot_px"])
        k = float(r["strike"])
        dte = (r["expiry_date"] - today_d).days
        lo_m, hi_m = (0.45, 1.55) if dte >= 90 else (0.72, 1.28)
        if k < spot * lo_m or k > spot * hi_m:
            continue
        right = "C" if str(r["option_right"]).upper().startswith("C") else "P"
        chains_by_cid[cid_k][r["expiry_date"]][right].append(dict(r))

    opportunities: list[dict[str, Any]] = []

    for cid_k in cids:
        meta = cand_map[cid_k]
        spot = float(meta["spot_px"])
        con_score = float(meta["consensus_score"]) if meta["consensus_score"] is not None else None
        iv30_pct = round(float(meta["iv30"]) * 100.0, 1) if (meta["iv30"] and 0.02 < float(meta["iv30"]) < 4.5) else None
        hv30_pct = hv30_by_cid.get(cid_k)
        iv_rank = round(float(meta["iv_rank_252d"]), 1) if meta["iv_rank_252d"] is not None else None
        vrp_pts = round(iv30_pct - hv30_pct, 1) if (iv30_pct is not None and hv30_pct is not None) else None
        next_ev = next_ev_by_cid.get(cid_k)

        # Direction filter check
        if direction == "bullish" and (con_score is None or con_score < 0.15):
            continue
        if direction == "bearish" and (con_score is None or con_score > -0.15):
            continue
        if direction == "aligned":
            if strat in ("call_spread", "leaps_call", "pmcc_diagonal") and con_score is not None and con_score < 0.0:
                continue
            if strat == "put_spread" and con_score is not None and con_score > 0.0:
                continue

        # Vol filter check
        if vol_filter == "cheap" and not ((vrp_pts is not None and vrp_pts <= 1.0) or (iv_rank is not None and iv_rank <= 35.0)):
            continue
        if vol_filter == "rich":
            if vrp_pts is not None and vrp_pts < 2.0:
                continue
            if vrp_pts is None and (iv_rank is None or iv_rank < 60.0):
                continue

        exp_map = chains_by_cid.get(cid_k)
        if not exp_map:
            continue

        def _cat_before(exp_d: date) -> tuple[bool, str | None]:
            if not next_ev:
                return False, None
            ed = next_ev["event_date"]
            if today_d <= ed <= exp_d:
                days_to = (ed - today_d).days
                lbl = f"{str(next_ev['event_type']).replace('_', ' ').title()} in {days_to}d ({ed.isoformat()})"
                return True, lbl
            return False, None

        def _liquid(c: dict[str, Any], max_sp: float = 28.0) -> bool:
            m = _mid(c)
            if m <= 0.10:
                return False
            sp = _spread_pct(c)
            return sp <= max_sp and (int(c.get("oi") or 0) >= 10 or int(c.get("volume") or 0) >= 5)

        best_opp: dict[str, Any] | None = None

        # ---------------- 1 & 2. BULL CALL SPREAD / BEAR PUT SPREAD ----------------
        if strat in ("call_spread", "put_spread"):
            is_bull = strat == "call_spread"
            rk = "C" if is_bull else "P"
            swing_exps = sorted(
                [(abs((e - today_d).days - 35), e) for e in exp_map if 18 <= (e - today_d).days <= 68]
            )[:2]
            for _, exp_d in swing_exps:
                dte = (exp_d - today_d).days
                cat_flag, cat_lbl = _cat_before(exp_d)
                if avoid_catalyst and cat_flag:
                    continue
                pool = [c for c in exp_map[exp_d][rk] if _liquid(c)]
                if len(pool) < 2:
                    continue
                imp_mv = _atm_implied_move_pct(exp_map[exp_d]["C"], exp_map[exp_d]["P"], spot, dte)
                # Anchor long leg near ATM
                long_c = min(pool, key=lambda x: abs(x["strike"] - spot))
                if abs(long_c["strike"] - spot) / spot > 0.06:
                    continue
                lm = _mid(long_c)
                for pct_w in (0.05, 0.08, 0.12):
                    tgt_k = spot * (1.0 + pct_w) if is_bull else spot * (1.0 - pct_w)
                    otm_pool = [c for c in pool if (c["strike"] > long_c["strike"] if is_bull else c["strike"] < long_c["strike"])]
                    if not otm_pool:
                        continue
                    short_c = min(otm_pool, key=lambda x: abs(x["strike"] - tgt_k))
                    width = abs(short_c["strike"] - long_c["strike"])
                    sm = _mid(short_c)
                    debit = round(lm - sm, 2)
                    if debit <= 0.15 or debit >= width * 0.85:
                        continue
                    max_gain = round(width - debit, 2)
                    rr = round(max_gain / debit, 2)
                    if rr < min_rr or rr > 12.0:
                        continue
                    be = round(long_c["strike"] + debit, 2) if is_bull else round(long_c["strike"] - debit, 2)
                    be_mv = round(((be / spot) - 1.0) * 100.0, 1)
                    min_oi = min(int(long_c["oi"]), int(short_c["oi"]))
                    max_sp = max(_spread_pct(long_c), _spread_pct(short_c))
                    sc, reasons = score_vertical_spread_candidate(
                        rr=rr, be_move_pct=be_mv, implied_move_pct=imp_mv,
                        vrp_pts=vrp_pts, iv_rank=iv_rank, consensus_score=con_score,
                        is_bullish=is_bull, min_oi=min_oi, max_spread_pct=max_sp,
                        catalyst_before_exp=cat_flag,
                    )
                    if best_opp is None or sc > best_opp["edge_score"]:
                        best_opp = {
                            "edge_score": sc,
                            "structure": "Bull Call Spread" if is_bull else "Bear Put Spread",
                            "expiry": exp_d.isoformat(),
                            "dte": dte,
                            "net_debit_or_credit": debit,
                            "is_credit": False,
                            "max_risk_usd": round(debit * 100.0, 0),
                            "max_gain_usd": round(max_gain * 100.0, 0),
                            "rr": rr,
                            "breakeven": be,
                            "be_move_pct": be_mv,
                            "implied_move_pct": imp_mv,
                            "be_vs_imp": round(abs(be_mv) / imp_mv, 2) if (imp_mv and imp_mv > 0) else None,
                            "min_oi": min_oi,
                            "spread_slip_pct": max_sp,
                            "catalyst_warning": cat_lbl,
                            "why": " · ".join(reasons[:3]) or f"{rr:.1f}x defined-risk vertical",
                            "legs": [
                                {"side": "BUY", "right": rk, "expiry": exp_d.isoformat(), "strike": long_c["strike"], "mid": lm, "iv": round(float(long_c["iv"]) * 100, 1) if long_c.get("iv") else None},
                                {"side": "SELL", "right": rk, "expiry": exp_d.isoformat(), "strike": short_c["strike"], "mid": sm, "iv": round(float(short_c["iv"]) * 100, 1) if short_c.get("iv") else None},
                            ],
                        }

        # ---------------- 3. RICH-VOL IRON CONDOR ----------------
        elif strat == "iron_condor":
            if vol_filter == "smart" and vrp_pts is not None and vrp_pts < 0.0 and (iv_rank is None or iv_rank < 45.0):
                continue
            swing_exps = sorted([(abs((e - today_d).days - 35), e) for e in exp_map if 18 <= (e - today_d).days <= 62])[:2]
            for _, exp_d in swing_exps:
                dte = (exp_d - today_d).days
                cat_flag, cat_lbl = _cat_before(exp_d)
                if avoid_catalyst and cat_flag:
                    continue
                calls = [c for c in exp_map[exp_d]["C"] if _liquid(c)]
                puts = [c for c in exp_map[exp_d]["P"] if _liquid(c)]
                if len(calls) < 2 or len(puts) < 2:
                    continue
                imp_mv = _atm_implied_move_pct(calls, puts, spot, dte)
                wing_off = max(0.06, min(0.14, ((imp_mv or 8.0) / 100.0) * 0.95))
                sp = min([c for c in puts if c["strike"] < spot * 0.98] or puts, key=lambda x: abs(x["strike"] - spot * (1.0 - wing_off)))
                lp_pool = [c for c in puts if c["strike"] < sp["strike"]]
                sc_leg = min([c for c in calls if c["strike"] > spot * 1.02] or calls, key=lambda x: abs(x["strike"] - spot * (1.0 + wing_off)))
                lc_pool = [c for c in calls if c["strike"] > sc_leg["strike"]]
                if not lp_pool or not lc_pool:
                    continue
                lp = min(lp_pool, key=lambda x: abs(x["strike"] - sp["strike"] * 0.94))
                lc = min(lc_pool, key=lambda x: abs(x["strike"] - sc_leg["strike"] * 1.06))
                credit = round((_mid(sp) - _mid(lp)) + (_mid(sc_leg) - _mid(lc)), 2)
                max_w = max(sp["strike"] - lp["strike"], lc["strike"] - sc_leg["strike"])
                max_risk = round(max_w - credit, 2)
                if credit <= 0.20 or max_risk <= 0.25:
                    continue
                rr = round(credit / max_risk, 2)
                ror_pct = round((credit / max_risk) * 100.0, 1)
                if ror_pct < 12.0 or ror_pct > 180.0:
                    continue
                min_oi = min(int(sp["oi"]), int(lp["oi"]), int(sc_leg["oi"]), int(lc["oi"]))
                max_sp = max(_spread_pct(sp), _spread_pct(lp), _spread_pct(sc_leg), _spread_pct(lc))
                edge = 40.0 + min(22.0, ror_pct * 0.45)
                reasons = [f"{ror_pct:.0f}% Return on Risk"]
                if vrp_pts is not None and vrp_pts >= 4.0:
                    edge += min(18.0, vrp_pts * 1.2)
                    reasons.append(f"+{vrp_pts:.0f} pts rich VRP")
                if iv_rank is not None and iv_rank >= 60.0:
                    edge += 10.0
                    reasons.append(f"IVR {iv_rank:.0f}%")
                if con_score is not None and abs(con_score) <= 0.35:
                    edge += 8.0
                    reasons.append("neutral desks")
                if cat_flag:
                    edge -= 18.0
                    reasons.append("⚠ catalyst before exp")
                if min_oi >= 100:
                    edge += 5.0
                if best_opp is None or edge > best_opp["edge_score"]:
                    best_opp = {
                        "edge_score": round(max(0.0, min(100.0, edge)), 1),
                        "structure": f"Iron Condor ({sp['strike']:g}P / {sc_leg['strike']:g}C)",
                        "expiry": exp_d.isoformat(),
                        "dte": dte,
                        "net_debit_or_credit": -credit,
                        "is_credit": True,
                        "max_risk_usd": round(max_risk * 100.0, 0),
                        "max_gain_usd": round(credit * 100.0, 0),
                        "rr": rr,
                        "breakeven": round(sp["strike"] - credit, 2),
                        "be_move_pct": round(((sc_leg["strike"] + credit) / spot - 1.0) * 100.0, 1),
                        "implied_move_pct": imp_mv,
                        "be_vs_imp": round((((sc_leg["strike"] - spot) / spot) * 100.0) / imp_mv, 2) if (imp_mv and imp_mv > 0) else None,
                        "min_oi": min_oi,
                        "spread_slip_pct": max_sp,
                        "catalyst_warning": cat_lbl,
                        "why": " · ".join(reasons[:3]),
                        "legs": [
                            {"side": "BUY", "right": "P", "expiry": exp_d.isoformat(), "strike": lp["strike"], "mid": _mid(lp)},
                            {"side": "SELL", "right": "P", "expiry": exp_d.isoformat(), "strike": sp["strike"], "mid": _mid(sp)},
                            {"side": "SELL", "right": "C", "expiry": exp_d.isoformat(), "strike": sc_leg["strike"], "mid": _mid(sc_leg)},
                            {"side": "BUY", "right": "C", "expiry": exp_d.isoformat(), "strike": lc["strike"], "mid": _mid(lc)},
                        ],
                    }

        # ---------------- 4. CHEAP CONVEXITY (LONG CALL / PUT / STRADDLE) ----------------
        elif strat == "cheap_convexity":
            if vol_filter == "smart" and not ((vrp_pts is not None and vrp_pts <= 1.0) or (iv_rank is not None and iv_rank <= 38.0)):
                continue
            swing_exps = sorted([(abs((e - today_d).days - 40), e) for e in exp_map if 22 <= (e - today_d).days <= 72])[:1]
            for _, exp_d in swing_exps:
                dte = (exp_d - today_d).days
                cat_flag, cat_lbl = _cat_before(exp_d)
                if avoid_catalyst and cat_flag:
                    continue
                calls = [c for c in exp_map[exp_d]["C"] if _liquid(c)]
                puts = [c for c in exp_map[exp_d]["P"] if _liquid(c)]
                imp_mv = _atm_implied_move_pct(calls, puts, spot, dte)
                if con_score is not None and con_score >= 0.25 and calls:
                    c0 = min(calls, key=lambda x: abs(x["strike"] - spot))
                    m0 = _mid(c0)
                    be = round(c0["strike"] + m0, 2)
                    be_mv = round(((be / spot) - 1.0) * 100.0, 1)
                    st_lbl = "Long Call (Cheap Vol)"
                    legs = [{"side": "BUY", "right": "C", "expiry": exp_d.isoformat(), "strike": c0["strike"], "mid": m0}]
                    oi_m, sp_m = int(c0["oi"]), _spread_pct(c0)
                elif con_score is not None and con_score <= -0.25 and puts:
                    p0 = min(puts, key=lambda x: abs(x["strike"] - spot))
                    m0 = _mid(p0)
                    be = round(p0["strike"] - m0, 2)
                    be_mv = round(((be / spot) - 1.0) * 100.0, 1)
                    st_lbl = "Long Put (Cheap Vol)"
                    legs = [{"side": "BUY", "right": "P", "expiry": exp_d.isoformat(), "strike": p0["strike"], "mid": m0}]
                    oi_m, sp_m = int(p0["oi"]), _spread_pct(p0)
                elif calls and puts:
                    c0 = min(calls, key=lambda x: abs(x["strike"] - spot))
                    p0 = min(puts, key=lambda x: abs(x["strike"] - spot))
                    m0 = round(_mid(c0) + _mid(p0), 2)
                    be = round(c0["strike"] + m0, 2)
                    be_mv = round((m0 / spot) * 100.0, 1)
                    st_lbl = "Long Straddle (Cheap Vol)"
                    legs = [
                        {"side": "BUY", "right": "C", "expiry": exp_d.isoformat(), "strike": c0["strike"], "mid": _mid(c0)},
                        {"side": "BUY", "right": "P", "expiry": exp_d.isoformat(), "strike": p0["strike"], "mid": _mid(p0)},
                    ]
                    oi_m, sp_m = min(int(c0["oi"]), int(p0["oi"])), max(_spread_pct(c0), _spread_pct(p0))
                else:
                    continue
                edge = 45.0
                reasons = []
                if vrp_pts is not None and vrp_pts < 0:
                    edge += min(25.0, abs(vrp_pts) * 1.8)
                    reasons.append(f"IV {vrp_pts:+.0f} pts below HV30")
                if iv_rank is not None and iv_rank <= 30.0:
                    edge += (30.0 - iv_rank) * 0.5
                    reasons.append(f"52W IVR {iv_rank:.0f}%")
                if con_score is not None and abs(con_score) >= 0.45:
                    edge += 12.0
                    reasons.append(f"desks {con_score:+.2f}")
                if sp_m <= 10.0:
                    edge += 6.0
                best_opp = {
                    "edge_score": round(max(0.0, min(100.0, edge)), 1),
                    "structure": st_lbl,
                    "expiry": exp_d.isoformat(),
                    "dte": dte,
                    "net_debit_or_credit": m0,
                    "is_credit": False,
                    "max_risk_usd": round(m0 * 100.0, 0),
                    "max_gain_usd": None,
                    "rr": None,
                    "breakeven": be,
                    "be_move_pct": be_mv,
                    "implied_move_pct": imp_mv,
                    "be_vs_imp": round(abs(be_mv) / imp_mv, 2) if (imp_mv and imp_mv > 0) else None,
                    "min_oi": oi_m,
                    "spread_slip_pct": sp_m,
                    "catalyst_warning": cat_lbl,
                    "why": " · ".join(reasons[:3]) or "Underpriced convexity vs realized swings",
                    "legs": legs,
                }

        # ---------------- 5. LEAPS STOCK REPLACEMENT (~0.80Δ, LOWEST ANNUAL CARRY) ----------------
        elif strat == "leaps_call":
            leaps_exps = sorted([(abs((e - today_d).days - 340), e) for e in exp_map if (e - today_d).days >= 120])[:2]
            for _, exp_d in leaps_exps:
                dte = (exp_d - today_d).days
                calls = [c for c in exp_map[exp_d]["C"] if _liquid(c, max_sp=30.0)]
                scored_itm = []
                for c in calls:
                    d = _leg_delta(c, spot, dte, rf_rate)
                    if 0.70 <= d <= 0.90:
                        scored_itm.append((abs(d - 0.80), d, c))
                if not scored_itm:
                    continue
                scored_itm.sort(key=lambda x: x[0])
                _, delta_v, lc = scored_itm[0]
                lm = _mid(lc)
                k = float(lc["strike"])
                intr = max(0.0, spot - k)
                extr = max(0.0, lm - intr)
                ann_carry = round((extr / max(k, 1.0)) / (dte / 365.0) * 100.0, 1)
                lev = round(spot / lm, 2) if lm > 0 else 1.0
                if ann_carry > 35.0:
                    continue
                be = round(k + lm, 2)
                be_mv = round(((be / spot) - 1.0) * 100.0, 1)
                imp_mv = _atm_implied_move_pct(exp_map[exp_d]["C"], exp_map[exp_d]["P"], spot, dte)
                edge = 50.0 + max(0.0, (18.0 - ann_carry) * 1.6) + min(15.0, (lev - 1.5) * 5.0)
                reasons = [f"{lev:.1f}x leverage", f"{ann_carry:.1f}%/yr carry"]
                if con_score is not None and con_score >= 0.45:
                    edge += 15.0
                    reasons.append(f"bullish desks ({con_score:+.2f})")
                elif con_score is not None and con_score >= 0.2:
                    edge += 8.0
                if int(lc["oi"]) >= 200:
                    edge += 5.0
                if best_opp is None or edge > best_opp["edge_score"]:
                    best_opp = {
                        "edge_score": round(max(0.0, min(100.0, edge)), 1),
                        "structure": f"LEAPS Call ${k:g}C ({delta_v:.2f}Δ)",
                        "expiry": exp_d.isoformat(),
                        "dte": dte,
                        "net_debit_or_credit": lm,
                        "is_credit": False,
                        "max_risk_usd": round(lm * 100.0, 0),
                        "max_gain_usd": None,
                        "rr": lev,  # Display leverage in R:R slot with clear tag
                        "rr_label": f"{lev:.1f}x Lev",
                        "annual_carry_pct": ann_carry,
                        "breakeven": be,
                        "be_move_pct": be_mv,
                        "implied_move_pct": imp_mv,
                        "be_vs_imp": round(abs(be_mv) / imp_mv, 2) if (imp_mv and imp_mv > 0) else None,
                        "min_oi": int(lc["oi"]),
                        "spread_slip_pct": _spread_pct(lc),
                        "catalyst_warning": None,
                        "why": " · ".join(reasons[:3]),
                        "legs": [{"side": "BUY", "right": "C", "expiry": exp_d.isoformat(), "strike": k, "mid": lm}],
                    }

        # ---------------- 6. PMCC DIAGONAL (LEAPS + MONTHLY INCOME) ----------------
        elif strat == "pmcc_diagonal":
            leaps_exps = sorted([(abs((e - today_d).days - 320), e) for e in exp_map if (e - today_d).days >= 120])[:1]
            short_exps = sorted([(abs((e - today_d).days - 35), e) for e in exp_map if 20 <= (e - today_d).days <= 55])[:1]
            if not leaps_exps or not short_exps:
                continue
            long_exp = leaps_exps[0][1]
            short_exp = short_exps[0][1]
            ldte, sdte = (long_exp - today_d).days, (short_exp - today_d).days
            cat_flag, cat_lbl = _cat_before(short_exp)
            if avoid_catalyst and cat_flag:
                continue
            l_cands = []
            for c in exp_map[long_exp]["C"]:
                if not _liquid(c, max_sp=30.0):
                    continue
                d = _leg_delta(c, spot, ldte, rf_rate)
                if 0.72 <= d <= 0.88:
                    l_cands.append((abs(d - 0.80), d, c))
            s_cands = []
            for c in exp_map[short_exp]["C"]:
                if not _liquid(c, max_sp=30.0) or c["strike"] <= spot:
                    continue
                d = _leg_delta(c, spot, sdte, rf_rate)
                if 0.22 <= d <= 0.38:
                    s_cands.append((abs(d - 0.30), d, c))
            if not l_cands or not s_cands:
                continue
            l_cands.sort(key=lambda x: x[0])
            s_cands.sort(key=lambda x: x[0])
            _, ld_v, lc = l_cands[0]
            _, sd_v, sc_leg = s_cands[0]
            lm, sm = _mid(lc), _mid(sc_leg)
            net_db = round(lm - sm, 2)
            if net_db <= 1.0:
                continue
            mo_yield = round((sm / net_db) * (30.0 / sdte) * 100.0, 1)
            upside_ok = (float(lc["strike"]) + net_db) < float(sc_leg["strike"])
            edge = 42.0 + min(26.0, mo_yield * 2.8) + (14.0 if upside_ok else -10.0)
            reasons = [f"{mo_yield:.1f}%/mo short-call yield", "upside protected" if upside_ok else "tight upside cap"]
            if con_score is not None and con_score >= 0.40:
                edge += 12.0
                reasons.append(f"bullish desks ({con_score:+.2f})")
            best_opp = {
                "edge_score": round(max(0.0, min(100.0, edge)), 1),
                "structure": f"PMCC ${lc['strike']:g}C / ${sc_leg['strike']:g}C",
                "expiry": f"{short_exp.isoformat()} / {long_exp.isoformat()}",
                "dte": ldte,
                "net_debit_or_credit": net_db,
                "is_credit": False,
                "max_risk_usd": round(net_db * 100.0, 0),
                "max_gain_usd": round(max(0.0, (sc_leg["strike"] - lc["strike"] - net_db)) * 100.0, 0) if upside_ok else None,
                "rr": mo_yield,
                "rr_label": f"{mo_yield:.1f}%/mo",
                "breakeven": round(lc["strike"] + net_db, 2),
                "be_move_pct": round((((lc["strike"] + net_db) / spot) - 1.0) * 100.0, 1),
                "implied_move_pct": _atm_implied_move_pct(exp_map[short_exp]["C"], exp_map[short_exp]["P"], spot, sdte),
                "be_vs_imp": None,
                "min_oi": min(int(lc["oi"]), int(sc_leg["oi"])),
                "spread_slip_pct": max(_spread_pct(lc), _spread_pct(sc_leg)),
                "catalyst_warning": cat_lbl,
                "why": " · ".join(reasons[:3]),
                "legs": [
                    {"side": "BUY", "right": "C", "expiry": long_exp.isoformat(), "strike": lc["strike"], "mid": lm},
                    {"side": "SELL", "right": "C", "expiry": short_exp.isoformat(), "strike": sc_leg["strike"], "mid": sm},
                ],
            }

        # ---------------- 7. GAMMA SQUEEZE & UNUSUAL SWEEP FLOW ----------------
        elif strat == "gamma_flow":
            tot_c_vol, tot_p_vol = 0, 0
            best_sweep: dict[str, Any] | None = None
            call_gex: dict[float, float] = defaultdict(float)
            for exp_d, sides in exp_map.items():
                dte = (exp_d - today_d).days
                for rk in ("C", "P"):
                    for c in sides[rk]:
                        v = int(c.get("volume") or 0)
                        oi = int(c.get("oi") or 0)
                        m = _mid(c)
                        if rk == "C":
                            tot_c_vol += v
                            if dte <= 60 and c["strike"] >= spot * 0.99:
                                g = _leg_greeks(c, spot, dte, rf_rate)
                                call_gex[c["strike"]] += oi * abs(g["gamma"]) * 100.0 * spot * spot * 0.01
                        else:
                            tot_p_vol += v
                        prem = v * m * 100.0
                        voi = v / max(1, oi)
                        if rk == "C" and dte <= 60 and spot * 0.98 <= c["strike"] <= spot * 1.18 and v >= 150 and prem >= 25000:
                            sw_score = prem * (1.6 if voi >= 1.2 else 1.0)
                            if best_sweep is None or sw_score > best_sweep["_sc"]:
                                best_sweep = {
                                    "expiry": exp_d.isoformat(), "dte": dte, "strike": c["strike"],
                                    "mid": m, "vol": v, "oi": oi, "voi": round(voi, 2), "prem": prem, "_sc": sw_score,
                                }
            if not best_sweep or not call_gex:
                continue
            cw_k = max(call_gex.items(), key=lambda x: x[1])[0]
            cw_dist = round(((cw_k / spot) - 1.0) * 100.0, 1)
            cp_ratio = round(tot_c_vol / max(1, tot_p_vol), 2)
            edge = 35.0
            reasons = []
            if 0.0 <= cw_dist <= 8.0:
                edge += 22.0
                reasons.append(f"Call Wall ${cw_k:g} (+{cw_dist:.1f}%)")
            if cp_ratio >= 1.8:
                edge += min(20.0, cp_ratio * 6.0)
                reasons.append(f"{cp_ratio:.1f}x C/P vol")
            if best_sweep["voi"] >= 1.2:
                edge += 18.0
                reasons.append(f"sweep {best_sweep['voi']:.1f}x Vol/OI (${best_sweep['prem']/1e3:.0f}k)")
            else:
                reasons.append(f"heavy ${best_sweep['strike']:g}C flow (${best_sweep['prem']/1e3:.0f}k)")
            best_opp = {
                "edge_score": round(max(0.0, min(100.0, edge)), 1),
                "structure": f"Flow Call ${best_sweep['strike']:g}C (Wall ${cw_k:g})",
                "expiry": best_sweep["expiry"],
                "dte": best_sweep["dte"],
                "net_debit_or_credit": best_sweep["mid"],
                "is_credit": False,
                "max_risk_usd": round(best_sweep["mid"] * 100.0, 0),
                "max_gain_usd": None,
                "rr": cp_ratio,
                "rr_label": f"{cp_ratio:.1f}x C/P",
                "breakeven": round(best_sweep["strike"] + best_sweep["mid"], 2),
                "be_move_pct": round((((best_sweep["strike"] + best_sweep["mid"]) / spot) - 1.0) * 100.0, 1),
                "implied_move_pct": None,
                "be_vs_imp": None,
                "min_oi": best_sweep["oi"],
                "spread_slip_pct": 0.0,
                "catalyst_warning": None,
                "why": " · ".join(reasons[:3]),
                "legs": [{"side": "BUY", "right": "C", "expiry": best_sweep["expiry"], "strike": best_sweep["strike"], "mid": best_sweep["mid"]}],
            }

        # ---------------- 8. BACKWARDATION / EVENT CALENDAR SPREAD ----------------
        elif strat == "calendar_spread":
            front_exps = sorted([(abs((e - today_d).days - 28), e) for e in exp_map if 12 <= (e - today_d).days <= 45])[:1]
            back_exps = sorted([(abs((e - today_d).days - 110), e) for e in exp_map if 75 <= (e - today_d).days <= 240])[:1]
            if not front_exps or not back_exps:
                continue
            f_exp, b_exp = front_exps[0][1], back_exps[0][1]
            f_calls = [c for c in exp_map[f_exp]["C"] if _liquid(c, max_sp=30.0) and c.get("iv")]
            b_calls = [c for c in exp_map[b_exp]["C"] if _liquid(c, max_sp=30.0) and c.get("iv")]
            if not f_calls or not b_calls:
                continue
            fc = min(f_calls, key=lambda x: abs(x["strike"] - spot))
            bc = min(b_calls, key=lambda x: abs(x["strike"] - fc["strike"]))
            if abs(bc["strike"] - fc["strike"]) / spot > 0.03:
                continue
            f_iv = float(fc["iv"]) * 100.0
            b_iv = float(bc["iv"]) * 100.0
            iv_edge = round(f_iv - b_iv, 1)
            if vol_filter == "smart" and iv_edge < 0.5:
                continue
            net_db = round(_mid(bc) - _mid(fc), 2)
            if net_db <= 0.15:
                continue
            cat_flag, cat_lbl = _cat_before(f_exp)
            edge = 42.0 + min(38.0, max(-10.0, iv_edge * 3.8)) + (10.0 if cat_flag else 0.0)
            reasons = [f"Front IV {f_iv:.0f}% vs Back {b_iv:.0f}% ({iv_edge:+.1f} pts)"]
            if cat_flag:
                reasons.append("front event kink")
            best_opp = {
                "edge_score": round(max(0.0, min(100.0, edge)), 1),
                "structure": f"Calendar ${fc['strike']:g}C ({(f_exp-today_d).days}D/{(b_exp-today_d).days}D)",
                "expiry": f"{f_exp.isoformat()} / {b_exp.isoformat()}",
                "dte": (f_exp - today_d).days,
                "net_debit_or_credit": net_db,
                "is_credit": False,
                "max_risk_usd": round(net_db * 100.0, 0),
                "max_gain_usd": None,
                "rr": iv_edge,
                "rr_label": f"{iv_edge:+.1f} IV pts",
                "breakeven": fc["strike"],
                "be_move_pct": round(((fc["strike"] / spot) - 1.0) * 100.0, 1),
                "implied_move_pct": _atm_implied_move_pct(exp_map[f_exp]["C"], exp_map[f_exp]["P"], spot, (f_exp - today_d).days),
                "be_vs_imp": None,
                "min_oi": min(int(fc["oi"]), int(bc["oi"])),
                "spread_slip_pct": max(_spread_pct(fc), _spread_pct(bc)),
                "catalyst_warning": cat_lbl,
                "why": " · ".join(reasons[:3]),
                "legs": [
                    {"side": "SELL", "right": "C", "expiry": f_exp.isoformat(), "strike": fc["strike"], "mid": _mid(fc)},
                    {"side": "BUY", "right": "C", "expiry": b_exp.isoformat(), "strike": bc["strike"], "mid": _mid(bc)},
                ],
            }

        if best_opp is not None:
            opportunities.append(
                {
                    "ticker": meta["ticker"],
                    "name": meta["name"],
                    "sector": meta["sector"],
                    "spot_px": round(spot, 2),
                    "consensus_score": round(con_score, 3) if con_score is not None else None,
                    "bullish_desks": int(meta["bullish_desks"]),
                    "bearish_desks": int(meta["bearish_desks"]),
                    "iv30_pct": iv30_pct,
                    "hv30_pct": hv30_pct,
                    "vrp_pts": vrp_pts,
                    "iv_rank_52w": iv_rank,
                    **best_opp,
                }
            )

    opportunities.sort(key=lambda x: (x["edge_score"], x.get("rr") or 0.0), reverse=True)
    result = {
        "strategy": strat,
        "scanned_tickers": len(cids),
        "matches_found": len(opportunities),
        "rf_rate_pct": round(rf_rate * 100.0, 2),
        "sectors": sectors_all,
        "opportunities": opportunities[:limit],
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    _SCAN_CACHE[cache_key] = (now_m, result)
    return result
