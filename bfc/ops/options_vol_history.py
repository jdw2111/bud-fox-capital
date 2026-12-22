"""Historical Volatility (HV) & Historical Implied Volatility (IV) analytics for Options TradeLab.

1. Exact Black-Scholes pricing & hybrid Newton/bisection implied-volatility inversion
   using Python stdlib math only (`math.erf`), zero extra dependencies.
2. `backfill_historical_iv_from_bars`: inverts daily near-ATM option closes from
   `options_bars_1d` against same-day `market_bars_1m` spot + FRED risk-free rates
   to populate historical `iv30`, `iv60`, `term_slope`, and true 252-day `iv_rank_252d`
   in `options_surface_daily` (without overwriting live OPRA/Massive snapshots).
3. `get_ticker_vol_profile`: returns synchronized daily HV10/HV20/HV30/HV60/HV252 +
   Historical IV30 series, 52W IV Rank / IV Percentile / HV Percentile, Volatility Risk
   Premium (IV30 - HV30), live Term Structure curve, 25D skew, and strategy cue for
   the Options Strategy Workbench (TradeLab).
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ops.options_vol_history")

_SQRT_2 = math.sqrt(2.0)
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_SQRT_252 = math.sqrt(252.0)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def bs_price(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    right: str,
) -> float:
    """European Black-Scholes option price for call ('C') or put ('P')."""
    if spot <= 0 or strike <= 0 or t_years <= 0 or sigma <= 0:
        return 0.0
    sqrt_t = math.sqrt(t_years)
    vol_t = sigma * sqrt_t
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / vol_t
    d2 = d1 - vol_t
    disc = math.exp(-rate * t_years)
    if right.upper().startswith("C"):
        return spot * _norm_cdf(d1) - strike * disc * _norm_cdf(d2)
    return strike * disc * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def bs_greeks(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    sigma: float,
    right: str,
) -> dict[str, float]:
    """Exact European Black-Scholes price & Greeks (delta, gamma, theta/day, vega per +1% IV, rho per +1% rate)."""
    is_call = right.upper().startswith("C")
    if spot <= 0 or strike <= 0:
        return {"price": 0.0, "delta": 0.0, "gamma": 0.0, "theta_per_day": 0.0, "vega_per_1pct": 0.0, "rho_per_1pct": 0.0}
    if t_years <= 1e-6 or sigma <= 1e-6:
        intr = max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
        delta = (1.0 if spot > strike else 0.0) if is_call else (-1.0 if spot < strike else 0.0)
        return {
            "price": round(intr, 4),
            "delta": round(delta, 4),
            "gamma": 0.0,
            "theta_per_day": 0.0,
            "vega_per_1pct": 0.0,
            "rho_per_1pct": 0.0,
        }
    sqrt_t = math.sqrt(t_years)
    vol_t = sigma * sqrt_t
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / vol_t
    d2 = d1 - vol_t
    disc = math.exp(-rate * t_years)
    pdf_d1 = _norm_pdf(d1)

    if is_call:
        nd1 = _norm_cdf(d1)
        nd2 = _norm_cdf(d2)
        price = spot * nd1 - strike * disc * nd2
        delta = nd1
        theta_yr = -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) - rate * strike * disc * nd2
        rho_yr = strike * t_years * disc * nd2
    else:
        n_md1 = _norm_cdf(-d1)
        n_md2 = _norm_cdf(-d2)
        price = strike * disc * n_md2 - spot * n_md1
        delta = _norm_cdf(d1) - 1.0
        theta_yr = -(spot * pdf_d1 * sigma) / (2.0 * sqrt_t) + rate * strike * disc * n_md2
        rho_yr = -strike * t_years * disc * n_md2

    gamma = pdf_d1 / (spot * vol_t)
    vega_1pct = (spot * pdf_d1 * sqrt_t) / 100.0
    return {
        "price": round(max(0.0, price), 4),
        "delta": round(delta, 4),
        "gamma": round(gamma, 6),
        "theta_per_day": round(theta_yr / 365.0, 4),
        "vega_per_1pct": round(vega_1pct, 4),
        "rho_per_1pct": round(rho_yr / 100.0, 4),
    }


def solve_bs_implied_vol(
    price: float,
    spot: float,
    strike: float,
    t_years: float,
    rate: float = 0.045,
    right: str = "C",
    *,
    lo: float = 0.02,
    hi: float = 4.00,
    tol: float = 1e-5,
) -> float | None:
    """Inverts Black-Scholes for annualized implied volatility using safeguarded Newton + bisection."""
    if spot <= 0 or strike <= 0 or t_years < (1.0 / 365.0) or price <= 0:
        return None

    is_call = right.upper().startswith("C")
    disc_k = strike * math.exp(-rate * t_years)
    intrinsic = max(0.0, spot - disc_k) if is_call else max(0.0, disc_k - spot)
    upper = spot if is_call else disc_k

    # Must have positive time value and stay strictly below no-arbitrage upper bound
    if price <= intrinsic + 1e-4 or price >= upper - 1e-4:
        return None

    p_lo = bs_price(spot, strike, t_years, rate, lo, right)
    p_hi = bs_price(spot, strike, t_years, rate, hi, right)
    if price < p_lo or price > p_hi:
        return None

    a, b = lo, hi
    # Initial guess via Brenner-Subrahmanyam approximation clamped into [a, b]
    sigma = min(max(math.sqrt(2.0 * math.pi / t_years) * (price / spot), 0.15), 1.50)
    sqrt_t = math.sqrt(t_years)

    for _ in range(30):
        px = bs_price(spot, strike, t_years, rate, sigma, right)
        diff = px - price
        if abs(diff) < tol:
            return round(sigma, 5)
        if diff > 0:
            b = min(b, sigma)
        else:
            a = max(a, sigma)

        # Vega for Newton step
        vol_t = sigma * sqrt_t
        d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t_years) / vol_t
        vega = spot * _norm_pdf(d1) * sqrt_t
        if vega > 1e-6:
            cand = sigma - diff / vega
            if a < cand < b:
                sigma = cand
                continue
        sigma = 0.5 * (a + b)
        if (b - a) < tol:
            return round(sigma, 5)

    return round(0.5 * (a + b), 5)


def compute_rolling_hv(closes: list[float], window: int) -> list[float | None]:
    """Computes annualized close-to-close log-return Historical Volatility (%) for each index."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= window or window < 2:
        return out

    log_rets: list[float | None] = [None] * n
    for i in range(1, n):
        if closes[i] > 0 and closes[i - 1] > 0:
            log_rets[i] = math.log(closes[i] / closes[i - 1])

    for i in range(window, n):
        win = [r for r in log_rets[i - window + 1 : i + 1] if r is not None]
        if len(win) < max(5, int(window * 0.8)):
            continue
        mean = sum(win) / len(win)
        var = sum((r - mean) ** 2 for r in win) / (len(win) - 1)
        out[i] = round(math.sqrt(max(0.0, var)) * _SQRT_252 * 100.0, 2)
    return out


def compute_rank_and_percentile(current: float | None, history: list[float]) -> tuple[float | None, float | None]:
    """Returns (52W Rank 0..100, 52W Percentile 0..100) for `current` within `history`."""
    if current is None or len(history) < 5:
        return None, None
    lo, hi = min(history), max(history)
    rank = round(max(0.0, min(100.0, ((current - lo) / (hi - lo)) * 100.0)), 1) if hi > lo else 50.0
    below = sum(1 for x in history if x <= current)
    pctile = round((below / len(history)) * 100.0, 1)
    return rank, pctile


def _weighted_atm_iv(obs: list[tuple[float, int, float]]) -> float | None:
    """Distance-weighted ATM IV from list of (iv, dte, moneyness_dist) targeting ~30D ATM."""
    if not obs:
        return None
    # Trim extreme outliers if >= 4 observations
    ivs = sorted(o[0] for o in obs)
    if len(ivs) >= 4:
        med = ivs[len(ivs) // 2]
        obs = [o for o in obs if 0.45 * med <= o[0] <= 1.85 * med] or obs
    num = 0.0
    den = 0.0
    for iv, dte, mdist in obs:
        w_m = 1.0 / (0.015 + mdist)
        w_t = 1.0 / (10.0 + abs(dte - 30.0))
        w = w_m * w_t
        num += iv * w
        den += w
    return round(num / den, 4) if den > 0 else None


def backfill_historical_iv_from_bars(
    db: Database,
    *,
    days: int = 750,
    min_rank_points: int = 10,
) -> dict[str, int]:
    """Inverts Black-Scholes IV from `options_bars_1d` and populates `options_surface_daily` + `iv_rank_252d`."""
    cutoff = date.today() - timedelta(days=int(days))

    with db.connection() as conn:
        # Load daily risk-free rate from macro_regime_daily (fed_funds %)
        rf_rows = conn.execute(
            """
            SELECT obs_date, COALESCE(fed_funds, 4.5)::float8 AS rf_pct
            FROM macro_regime_daily
            WHERE obs_date >= %s
            ORDER BY obs_date ASC
            """,
            (cutoff - timedelta(days=30),),
        ).fetchall()
        rf_by_date: dict[date, float] = {r["obs_date"]: float(r["rf_pct"]) / 100.0 for r in rf_rows}
        default_rf = (float(rf_rows[-1]["rf_pct"]) / 100.0) if rf_rows else 0.045

        # Distinct companies present in options_bars_1d
        cids = [
            int(r["company_id"])
            for r in conn.execute(
                "SELECT DISTINCT company_id FROM options_bars_1d WHERE bar_date >= %s ORDER BY company_id",
                (cutoff,),
            ).fetchall()
        ]

    companies_processed = 0
    surface_rows_upserted = 0
    rank_rows_updated = 0

    for cid in cids:
        with db.connection() as conn:
            # Underlying daily closes for this company
            px_rows = conn.execute(
                """
                SELECT ts::date AS d, last(close, ts)::float8 AS close
                FROM market_bars_1m
                WHERE company_id = %s AND ts::date >= %s
                GROUP BY 1
                """,
                (cid, cutoff),
            ).fetchall()
            spot_by_date: dict[date, float] = {
                r["d"]: float(r["close"]) for r in px_rows if r["close"] and float(r["close"]) > 0
            }
            if not spot_by_date:
                continue

            ob_rows = conn.execute(
                """
                SELECT bar_date, expiry_date, strike::float8 AS strike,
                       option_right, COALESCE(vwap, close)::float8 AS px,
                       COALESCE(volume, 0) AS volume
                FROM options_bars_1d
                WHERE company_id = %s
                  AND bar_date >= %s
                  AND (expiry_date - bar_date) BETWEEN 7 AND 95
                  AND COALESCE(vwap, close) > 0.05
                """,
                (cid, cutoff),
            ).fetchall()

        if not ob_rows:
            continue

        by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
        for r in ob_rows:
            by_day[r["bar_date"]].append(r)

        upsert_batch: list[tuple[Any, ...]] = []
        for bdate, contracts in sorted(by_day.items()):
            spot = spot_by_date.get(bdate)
            if not spot or spot <= 0:
                continue
            rate = rf_by_date.get(bdate, default_rf)

            iv30_obs: list[tuple[float, int, float]] = []
            iv60_obs: list[tuple[float, int, float]] = []
            iv_fallback: list[tuple[float, int, float]] = []
            c_vol = 0
            p_vol = 0

            for c in contracts:
                right = str(c["option_right"] or "C").upper()
                vol = int(c["volume"] or 0)
                if right.startswith("C"):
                    c_vol += vol
                else:
                    p_vol += vol

                k = float(c["strike"])
                mdist = abs(k - spot) / spot
                if mdist > 0.12:
                    continue
                dte = int((c["expiry_date"] - bdate).days)
                if dte < 7 or dte > 95:
                    continue
                iv = solve_bs_implied_vol(float(c["px"]), spot, k, dte / 365.0, rate, right)
                if iv is None or iv < 0.04 or iv > 3.50:
                    continue
                iv_fallback.append((iv, dte, mdist))
                if 14 <= dte <= 55:
                    iv30_obs.append((iv, dte, mdist))
                if 45 <= dte <= 95:
                    iv60_obs.append((iv, dte, mdist))

            iv30 = _weighted_atm_iv(iv30_obs) or _weighted_atm_iv(iv_fallback)
            if iv30 is None:
                continue
            iv60 = _weighted_atm_iv(iv60_obs)
            slope = round(iv30 - iv60, 4) if (iv30 is not None and iv60 is not None) else None
            pcr = round(p_vol / c_vol, 4) if c_vol > 0 else None
            upsert_batch.append((cid, bdate, round(spot, 4), iv30, iv60, slope, c_vol, p_vol, pcr))

        if upsert_batch:
            with db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO options_surface_daily (
                            company_id, trade_date, spot_price, iv30, iv60, term_slope,
                            total_call_vol, total_put_vol, put_call_vol_ratio, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                        ON CONFLICT (company_id, trade_date) DO UPDATE
                        SET spot_price = COALESCE(options_surface_daily.spot_price, EXCLUDED.spot_price),
                            iv30 = COALESCE(options_surface_daily.iv30, EXCLUDED.iv30),
                            iv60 = COALESCE(options_surface_daily.iv60, EXCLUDED.iv60),
                            term_slope = COALESCE(options_surface_daily.term_slope, EXCLUDED.term_slope),
                            total_call_vol = CASE
                                WHEN COALESCE(options_surface_daily.total_call_vol, 0) > 0
                                THEN options_surface_daily.total_call_vol
                                ELSE EXCLUDED.total_call_vol
                            END,
                            total_put_vol = CASE
                                WHEN COALESCE(options_surface_daily.total_put_vol, 0) > 0
                                THEN options_surface_daily.total_put_vol
                                ELSE EXCLUDED.total_put_vol
                            END,
                            put_call_vol_ratio = COALESCE(options_surface_daily.put_call_vol_ratio, EXCLUDED.put_call_vol_ratio)
                        """,
                        upsert_batch,
                    )
                conn.commit()
            surface_rows_upserted += len(upsert_batch)
            companies_processed += 1

    # Recompute trailing 252-day IV Rank across all companies in options_surface_daily
    with db.connection() as conn:
        all_surf = conn.execute(
            """
            SELECT company_id, trade_date, iv30::float8 AS iv30
            FROM options_surface_daily
            WHERE iv30 IS NOT NULL
            ORDER BY company_id ASC, trade_date ASC
            """
        ).fetchall()

    by_co: dict[int, list[tuple[date, float]]] = defaultdict(list)
    for r in all_surf:
        by_co[int(r["company_id"])].append((r["trade_date"], float(r["iv30"])))

    rank_updates: list[tuple[float, int, date]] = []
    for cid, pts in by_co.items():
        if len(pts) < min_rank_points:
            continue
        for i, (td, iv_val) in enumerate(pts):
            # Trailing 1Y calendar window (~366 days)
            win_start = td - timedelta(days=366)
            win_vals = [v for d, v in pts[max(0, i - 260) : i + 1] if d >= win_start]
            if len(win_vals) < min_rank_points:
                continue
            lo, hi = min(win_vals), max(win_vals)
            ivr = round(max(0.0, min(100.0, ((iv_val - lo) / (hi - lo)) * 100.0)), 2) if hi > lo else 50.0
            rank_updates.append((ivr, cid, td))

    if rank_updates:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "UPDATE options_surface_daily SET iv_rank_252d = %s WHERE company_id = %s AND trade_date = %s",
                    rank_updates,
                )
            conn.commit()
        rank_rows_updated = len(rank_updates)

    return {
        "companies_processed": companies_processed,
        "surface_rows_upserted": surface_rows_upserted,
        "iv_rank_rows_updated": rank_rows_updated,
    }


def _classify_vol_regime(
    *,
    iv30_pct: float | None,
    hv30_pct: float | None,
    iv_rank: float | None,
    term_slope_pct: float | None,
) -> tuple[str, str, list[dict[str, str]]]:
    """Returns (regime_badge, plain_english_strategy_cue, recommended_expressions)."""
    if iv30_pct is None or hv30_pct is None or hv30_pct <= 0:
        return (
            "HV_ONLY",
            "Historical realized vol available; capture live options chain for IV/HV spread.",
            [],
        )

    vrp = iv30_pct - hv30_pct
    ratio = iv30_pct / hv30_pct

    if term_slope_pct is not None and term_slope_pct >= 6.0:
        return (
            "BACKWARDATION",
            f"Front IV sits +{term_slope_pct:.1f} pts above back-month (binary/earnings kink) — sell rich front event vol vs cheaper back-month via a Long Calendar Spread, or cap vega risk with a Vertical Spread.",
            [
                {"preset": "calendar_spread", "label": "Long Calendar Spread", "why": "Sell rich front event IV, own cheaper 90–180D IV"},
                {"preset": "call_spread", "label": "Bull Call Spread", "why": "Neutralize front-month IV crush if bullish"},
                {"preset": "iron_condor", "label": "Iron Condor", "why": "Harvest elevated front premium if move stays inside wings"},
            ],
        )
    if (iv_rank is not None and iv_rank >= 70.0) or (vrp >= 8.0 and ratio >= 1.25):
        return (
            "RICH_VOL",
            f"IV30 trades +{vrp:.1f} pts ({ratio:.2f}x) above realized HV30 — premium is rich; favor Iron Condors, PMCC Diagonals (sell rich front calls against LEAPS), or Defined-Risk Collars.",
            [
                {"preset": "iron_condor", "label": "Iron Condor (4-Leg)", "why": "Collect rich premium if stock stays rangebound"},
                {"preset": "pmcc_diagonal", "label": "PMCC Diagonal", "why": "Sell expensive 30–45D OTM calls against deep-ITM LEAPS"},
                {"preset": "collar", "label": "Protective Collar", "why": "Finance downside put protection with rich OTM call premium"},
            ],
        )
    if (iv_rank is not None and iv_rank <= 25.0) or (vrp <= -4.0 and ratio <= 0.90):
        return (
            "CHEAP_VOL",
            f"IV30 trades {vrp:+.1f} pts ({ratio:.2f}x) vs realized HV30 — options are cheap; buy convexity via ATM Vertical Debit Spreads, Long Calls/Puts (breakouts), LEAPS Stock Replacement (multi-quarter), or Long Straddles (big move either way).",
            [
                {"preset": "call_spread", "label": "Bull Call Spread", "why": "Best risk-adjusted directional debit expression"},
                {"preset": "long_call", "label": "Long Call (Uncapped)", "why": "Max upside convexity for breakout / squeeze setups"},
                {"preset": "leaps_call", "label": "LEAPS Call (180D+)", "why": "Lock in cheap long-dated vol with low daily theta"},
                {"preset": "long_straddle", "label": "Long Straddle", "why": "Non-directional convexity if you expect a move > implied move"},
            ],
        )
    return (
        "FAIR_VOL",
        f"IV30 ({iv30_pct:.1f}%) is roughly in line with realized HV30 ({hv30_pct:.1f}%, VRP {vrp:+.1f} pts) — let directional thesis & horizon drive structure (30–60D Vertical Spreads, 6M–1Y LEAPS Spreads, or PMCC Diagonals).",
        [
            {"preset": "call_spread", "label": "Bull Call Spread", "why": "Defined-risk 30–60D bullish swing"},
            {"preset": "leaps_call_spread", "label": "LEAPS Call Spread", "why": "6M–12M directional thesis with minimal theta drag"},
            {"preset": "pmcc_diagonal", "label": "PMCC Diagonal", "why": "Core bullish LEAPS + monthly short-call income"},
        ],
    )


def _contract_mid(c: dict[str, Any]) -> float:
    bid = float(c.get("bid") or 0.0)
    ask = float(c.get("ask") or 0.0)
    last_px = float(c.get("last_px") or 0.0)
    if bid > 0 and ask > 0:
        return round((bid + ask) / 2.0, 4)
    return round(max(ask, bid, last_px, 0.0), 4)


def _contract_greeks(c: dict[str, Any], spot: float, dte: int, rf_rate: float) -> dict[str, float]:
    """Uses snapshot Greeks when present; fills missing delta/gamma/theta/vega from exact BS."""
    iv = float(c.get("iv") or 0.0)
    t_yr = max(dte, 1) / 365.0
    right = str(c.get("option_right") or "C").upper()
    bs = bs_greeks(spot, float(c["strike"]), t_yr, rf_rate, iv if iv > 0.02 else 0.35, right)
    return {
        "delta": float(c["delta"]) if c.get("delta") is not None else bs["delta"],
        "gamma": float(c["gamma"]) if c.get("gamma") is not None else bs["gamma"],
        "theta": float(c["theta"]) if c.get("theta") is not None else bs["theta_per_day"],
        "vega": float(c["vega"]) if c.get("vega") is not None else bs["vega_per_1pct"],
    }


def _build_long_dated_analysis(
    chain_rows: list[dict[str, Any]],
    *,
    spot: float | None,
    hv30: float | None,
    hv60: float | None,
    hv252: float | None,
    rf_rate: float,
    today_d: date,
) -> dict[str, Any]:
    """Builds multi-horizon (30D -> 365D+ LEAPS) volatility, carry, leverage, PMCC & Calendar analytics."""
    if not chain_rows or not spot or spot <= 0:
        return {"horizons": [], "pmcc": None, "calendar": None, "has_leaps": False}

    by_exp: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for c in chain_rows:
        dte = (c["expiry_date"] - today_d).days
        if 1 <= dte <= 760:
            by_exp[c["expiry_date"]].append(c)

    if not by_exp:
        return {"horizons": [], "pmcc": None, "calendar": None, "has_leaps": False}

    # Select up to 6 representative horizon buckets across the curve
    bucket_defs = [
        ("Near (7–24D)", 7, 24, 14),
        ("30D Swing", 25, 48, 35),
        ("60D Swing", 49, 80, 60),
        ("Quarterly (~90D)", 81, 145, 105),
        ("6M Semi-Annual", 146, 250, 185),
        ("1Y+ LEAPS", 251, 760, 365),
    ]
    picked_exps: list[tuple[str, date, int]] = []
    used_exps: set[date] = set()
    for label, lo, hi, target in bucket_defs:
        cands = [
            (abs((exp_d - today_d).days - target), exp_d, (exp_d - today_d).days)
            for exp_d in by_exp
            if lo <= (exp_d - today_d).days <= hi and exp_d not in used_exps
        ]
        if cands:
            cands.sort()
            _, exp_d, dte = cands[0]
            used_exps.add(exp_d)
            picked_exps.append((label, exp_d, dte))

    # Fallback: if buckets missed (e.g. only 1-6 DTE), include nearest expiry
    if not picked_exps:
        first_exp = min(by_exp.keys())
        picked_exps.append(("Front", first_exp, (first_exp - today_d).days))

    horizons: list[dict[str, Any]] = []
    pmcc_short_cand: dict[str, Any] | None = None
    pmcc_long_cand: dict[str, Any] | None = None
    cal_front_cand: dict[str, Any] | None = None
    cal_back_cand: dict[str, Any] | None = None

    for label, exp_d, dte in picked_exps:
        pool = by_exp[exp_d]
        calls = [c for c in pool if str(c["option_right"]).upper().startswith("C") and _contract_mid(c) > 0]
        puts = [c for c in pool if str(c["option_right"]).upper().startswith("P") and _contract_mid(c) > 0]
        if not calls and not puts:
            continue

        c_atm = min(calls, key=lambda x: abs(x["strike"] - spot)) if calls else None
        p_atm = min(puts, key=lambda x: abs(x["strike"] - spot)) if puts else None
        atm_ivs = [
            float(x["iv"])
            for x in (c_atm, p_atm)
            if x and x.get("iv") and 0.03 < float(x["iv"]) < 4.0 and abs(x["strike"] - spot) / spot <= 0.12
        ]
        atm_iv_pct = round((sum(atm_ivs) / len(atm_ivs)) * 100.0, 1) if atm_ivs else None

        straddle_px = None
        straddle_pct = None
        if c_atm and p_atm and abs(c_atm["strike"] - spot) / spot <= 0.12:
            straddle_px = round(_contract_mid(c_atm) + _contract_mid(p_atm), 2)
            straddle_pct = round((straddle_px / spot) * 100.0, 1)

        imp_move_pct = (
            round(atm_iv_pct * math.sqrt(dte / 365.0), 1)
            if atm_iv_pct is not None
            else straddle_pct
        )

        ref_hv = hv252 if (dte >= 140 and hv252 is not None) else (hv60 if (dte >= 55 and hv60 is not None) else hv30)
        ref_hv_label = "HV252" if (dte >= 140 and hv252 is not None) else ("HV60" if (dte >= 55 and hv60 is not None) else "HV30")
        iv_vs_hv = round(atm_iv_pct - ref_hv, 1) if (atm_iv_pct is not None and ref_hv is not None) else None
        vol_value_tag = "FAIR"
        if iv_vs_hv is not None:
            if iv_vs_hv <= -4.0:
                vol_value_tag = "CHEAP"
            elif iv_vs_hv >= 6.0:
                vol_value_tag = "RICH"

        # Deep-ITM (~0.80Δ) Call Stock-Replacement / LEAPS candidate
        leaps_info: dict[str, Any] | None = None
        if calls:
            scored_itm: list[tuple[float, dict[str, Any], dict[str, float], float]] = []
            for c in calls:
                mid = _contract_mid(c)
                if mid <= 0.05:
                    continue
                g = _contract_greeks(c, spot, dte, rf_rate)
                delta = g["delta"]
                if 0.65 <= delta <= 0.92:
                    scored_itm.append((abs(delta - 0.80), c, g, mid))
            if scored_itm:
                scored_itm.sort(key=lambda x: x[0])
                _, lc, lg, lmid = scored_itm[0]
                k = float(lc["strike"])
                intrinsic = max(0.0, spot - k)
                extrinsic = max(0.0, lmid - intrinsic)
                extrinsic_pct = round((extrinsic / spot) * 100.0, 2)
                # Implied annualized financing/carry cost on financed strike capital
                ann_carry_pct = round((extrinsic / max(k, 1.0)) / (max(dte, 1) / 365.0) * 100.0, 2)
                leverage_x = round(spot / lmid, 2) if lmid > 0 else None
                leaps_info = {
                    "strike": round(k, 2),
                    "mid": round(lmid, 2),
                    "delta": round(lg["delta"], 2),
                    "iv_pct": round(float(lc["iv"]) * 100.0, 1) if lc.get("iv") else atm_iv_pct,
                    "intrinsic": round(intrinsic, 2),
                    "extrinsic": round(extrinsic, 2),
                    "extrinsic_pct_spot": extrinsic_pct,
                    "annual_carry_pct": ann_carry_pct,
                    "leverage_x": leverage_x,
                    "theta_day_usd": round(lg["theta"] * 100.0, 2),
                    "oi": int(lc.get("open_interest") or 0),
                }

        # Track PMCC short-leg (~25-50D, ~0.30Δ OTM call) and long-leg (>=120D, ~0.80Δ ITM call)
        if 20 <= dte <= 55 and calls:
            short_cands = []
            for c in calls:
                mid = _contract_mid(c)
                if mid <= 0.05 or float(c["strike"]) <= spot:
                    continue
                g = _contract_greeks(c, spot, dte, rf_rate)
                if 0.20 <= g["delta"] <= 0.40:
                    short_cands.append((abs(g["delta"] - 0.30), c, g, mid))
            if short_cands and pmcc_short_cand is None:
                short_cands.sort(key=lambda x: x[0])
                _, sc, sg, smid = short_cands[0]
                pmcc_short_cand = {
                    "expiry": exp_d.isoformat(),
                    "dte": dte,
                    "strike": round(float(sc["strike"]), 2),
                    "mid": round(smid, 2),
                    "delta": round(sg["delta"], 2),
                }

        if dte >= 120 and leaps_info is not None:
            # Prefer longest valid LEAPS >= 150D if available
            if pmcc_long_cand is None or dte > pmcc_long_cand["dte"]:
                pmcc_long_cand = {
                    "expiry": exp_d.isoformat(),
                    "dte": dte,
                    **leaps_info,
                }

        # Track Calendar Spread front (14-45D) & back (75-220D) ATM calls
        if 14 <= dte <= 45 and c_atm and atm_iv_pct is not None and cal_front_cand is None:
            cal_front_cand = {
                "expiry": exp_d.isoformat(),
                "dte": dte,
                "strike": round(float(c_atm["strike"]), 2),
                "mid": round(_contract_mid(c_atm), 2),
                "iv_pct": atm_iv_pct,
            }
        if 75 <= dte <= 250 and c_atm and atm_iv_pct is not None:
            if cal_back_cand is None or abs(dte - 120) < abs(cal_back_cand["dte"] - 120):
                cal_back_cand = {
                    "expiry": exp_d.isoformat(),
                    "dte": dte,
                    "strike": round(float(c_atm["strike"]), 2),
                    "mid": round(_contract_mid(c_atm), 2),
                    "iv_pct": atm_iv_pct,
                }

        horizons.append(
            {
                "label": label,
                "expiry": exp_d.isoformat(),
                "dte": dte,
                "is_long_dated": dte >= 90,
                "atm_iv_pct": atm_iv_pct,
                "implied_move_pct": imp_move_pct,
                "straddle_pct": straddle_pct,
                "ref_hv_label": ref_hv_label,
                "ref_hv_pct": ref_hv,
                "iv_vs_hv_pts": iv_vs_hv,
                "vol_value_tag": vol_value_tag,
                "leaps": leaps_info,
            }
        )

    pmcc_summary: dict[str, Any] | None = None
    if pmcc_long_cand and pmcc_short_cand and pmcc_long_cand["dte"] > pmcc_short_cand["dte"] + 45:
        net_debit = round(max(0.05, pmcc_long_cand["mid"] - pmcc_short_cand["mid"]), 2)
        monthly_yield = round((pmcc_short_cand["mid"] / net_debit) * (30.0 / max(pmcc_short_cand["dte"], 1)) * 100.0, 1)
        # Upside risk check: does long_strike + net_debit stay below short_strike?
        upside_cushion = round(pmcc_short_cand["strike"] - (pmcc_long_cand["strike"] + net_debit), 2)
        pmcc_summary = {
            "long_expiry": pmcc_long_cand["expiry"],
            "long_dte": pmcc_long_cand["dte"],
            "long_strike": pmcc_long_cand["strike"],
            "long_mid": pmcc_long_cand["mid"],
            "long_delta": pmcc_long_cand["delta"],
            "short_expiry": pmcc_short_cand["expiry"],
            "short_dte": pmcc_short_cand["dte"],
            "short_strike": pmcc_short_cand["strike"],
            "short_mid": pmcc_short_cand["mid"],
            "short_delta": pmcc_short_cand["delta"],
            "net_debit": net_debit,
            "monthly_income_yield_pct": monthly_yield,
            "upside_protected": upside_cushion > 0,
            "upside_cushion": upside_cushion,
            "summary": (
                f"Buy {pmcc_long_cand['expiry']} ${pmcc_long_cand['strike']}C ({pmcc_long_cand['delta']:.2f}Δ) / "
                f"Sell {pmcc_short_cand['expiry']} ${pmcc_short_cand['strike']}C ({pmcc_short_cand['delta']:.2f}Δ) "
                f"for ~${net_debit:.2f} DB (~{monthly_yield:.1f}%/mo short-call yield; "
                + ("upside profit-capped cleanly)." if upside_cushion > 0 else "watch gap-up risk above short strike).")
            ),
        }

    calendar_summary: dict[str, Any] | None = None
    if cal_front_cand and cal_back_cand and cal_back_cand["dte"] > cal_front_cand["dte"] + 30:
        iv_edge = round(cal_front_cand["iv_pct"] - cal_back_cand["iv_pct"], 1)
        # Approximate same-strike ATM debit using back - front mid
        est_debit = round(max(0.05, cal_back_cand["mid"] - cal_front_cand["mid"]), 2)
        favorable = iv_edge >= 1.5
        calendar_summary = {
            "front_expiry": cal_front_cand["expiry"],
            "front_dte": cal_front_cand["dte"],
            "front_iv_pct": cal_front_cand["iv_pct"],
            "back_expiry": cal_back_cand["expiry"],
            "back_dte": cal_back_cand["dte"],
            "back_iv_pct": cal_back_cand["iv_pct"],
            "iv_edge_pts": iv_edge,
            "est_debit": est_debit,
            "favorable": favorable,
            "summary": (
                f"Front {cal_front_cand['dte']}D IV ({cal_front_cand['iv_pct']:.1f}%) vs Back {cal_back_cand['dte']}D IV "
                f"({cal_back_cand['iv_pct']:.1f}%) = {iv_edge:+.1f} pts edge — "
                + ("favorable backwardation for Long Calendar Spread." if favorable else "contango curve; calendars need pinning/vol expansion.")
            ),
        }

    return {
        "has_leaps": any(h["dte"] >= 145 for h in horizons),
        "has_quarterly": any(h["dte"] >= 75 for h in horizons),
        "rf_rate_pct": round(rf_rate * 100.0, 2),
        "horizons": horizons,
        "pmcc": pmcc_summary,
        "calendar": calendar_summary,
    }


def _build_gamma_and_flow_radar(
    chain_rows: list[dict[str, Any]],
    *,
    spot: float | None,
    short_vol_ratio_pct: float | None,
    short_vol_zscore: float | None,
    rf_rate: float,
    today_d: date,
) -> dict[str, Any]:
    """Computes Dealer Gamma Walls (GEX), Gamma Squeeze risk score, and Heavy Volume / Unusual Flow contracts."""
    if not chain_rows or not spot or spot <= 0:
        return {
            "available": False,
            "squeeze_risk": "UNKNOWN",
            "squeeze_score": 0,
            "summary": "Capture a live options chain snapshot to inspect dealer gamma walls & unusual flow.",
            "top_contracts": [],
        }

    call_gex_by_k: dict[float, float] = defaultdict(float)
    put_gex_by_k: dict[float, float] = defaultdict(float)
    call_oi_by_k: dict[float, int] = defaultdict(int)
    put_oi_by_k: dict[float, int] = defaultdict(int)

    total_call_vol = 0
    total_put_vol = 0
    total_call_oi = 0
    total_put_oi = 0
    est_call_prem = 0.0
    est_put_prem = 0.0
    near_otm_call_vol = 0
    near_otm_call_oi = 0

    contract_records: list[dict[str, Any]] = []

    for c in chain_rows:
        dte = (c["expiry_date"] - today_d).days
        if dte < 1 or dte > 760:
            continue
        k = float(c["strike"])
        right = "C" if str(c.get("option_right") or "C").upper().startswith("C") else "P"
        vol = int(c.get("volume") or 0)
        oi = int(c.get("open_interest") or 0)
        mid = _contract_mid(c)
        g = _contract_greeks(c, spot, dte, rf_rate)
        gamma = abs(g["gamma"])
        # Dollar Gamma Exposure per 1% spot move: OI * gamma * 100 * spot^2 * 0.01
        gex_usd = oi * gamma * 100.0 * spot * spot * 0.01
        prem_usd = vol * mid * 100.0

        if right == "C":
            total_call_vol += vol
            total_call_oi += oi
            est_call_prem += prem_usd
            if dte <= 65:
                call_gex_by_k[k] += gex_usd
                call_oi_by_k[k] += oi
            if dte <= 45 and spot * 1.005 <= k <= spot * 1.18:
                near_otm_call_vol += vol
                near_otm_call_oi += oi
        else:
            total_put_vol += vol
            total_put_oi += oi
            est_put_prem += prem_usd
            if dte <= 65:
                put_gex_by_k[k] += gex_usd
                put_oi_by_k[k] += oi

        if vol > 0 or oi >= 250:
            vol_oi = round(vol / max(1, oi), 2) if vol > 0 else 0.0
            moneyness = ((k / spot) - 1.0) * 100.0
            intr = max(0.0, spot - k) if right == "C" else max(0.0, k - spot)
            is_deep_itm_arb = abs(moneyness) >= 35.0 and mid > 0 and (intr / mid) >= 0.85
            tag = "ACTIVE"
            if is_deep_itm_arb and (vol >= 200 or prem_usd >= 250000):
                tag = "DEEP ITM BLOCK"
            elif vol >= 150 and vol_oi >= 1.25 and prem_usd >= 25000:
                tag = "FRESH SWEEP"
            elif dte >= 150 and prem_usd >= 50000:
                tag = "LEAPS BLOCK"
            elif vol >= 1000 or prem_usd >= 250000:
                tag = "HEAVY VOL"
            elif oi >= 2500:
                tag = "OI WALL"

            # Prioritize directional near-money sweeps & LEAPS blocks over pure deep-ITM arb boxes
            dir_mult = 0.12 if is_deep_itm_arb else (1.5 if tag == "FRESH SWEEP" else (1.3 if tag == "LEAPS BLOCK" else 1.0))
            contract_records.append(
                {
                    "expiry": c["expiry_date"].isoformat(),
                    "dte": dte,
                    "right": right,
                    "strike": round(k, 2),
                    "mid": round(mid, 2),
                    "iv_pct": round(float(c["iv"]) * 100.0, 1) if c.get("iv") else None,
                    "delta": round(g["delta"], 2),
                    "volume": vol,
                    "oi": oi,
                    "vol_oi": vol_oi,
                    "est_premium_usd": round(prem_usd, 0),
                    "tag": tag,
                    "moneyness_pct": round(moneyness, 1),
                    "_score": prem_usd * dir_mult + vol * (10.0 if is_deep_itm_arb else 80.0) + oi * 2.0,
                }
            )

    # Identify Call Gamma Wall (>= spot*0.98) and Put Support Wall (<= spot*1.02)
    upside_calls = [(gex, k) for k, gex in call_gex_by_k.items() if k >= spot * 0.98 and gex > 0]
    downside_puts = [(gex, k) for k, gex in put_gex_by_k.items() if k <= spot * 1.02 and gex > 0]
    call_wall_k = max(upside_calls)[1] if upside_calls else None
    call_wall_gex_m = round(max(upside_calls)[0] / 1e6, 2) if upside_calls else 0.0
    call_wall_dist_pct = round(((call_wall_k / spot) - 1.0) * 100.0, 1) if call_wall_k else None

    put_wall_k = max(downside_puts)[1] if downside_puts else None
    put_wall_gex_m = round(max(downside_puts)[0] / 1e6, 2) if downside_puts else 0.0
    put_wall_dist_pct = round(((put_wall_k / spot) - 1.0) * 100.0, 1) if put_wall_k else None

    net_gex_m = round((sum(call_gex_by_k.values()) - sum(put_gex_by_k.values())) / 1e6, 2)
    cp_vol_ratio = round(total_call_vol / max(1, total_put_vol), 2) if (total_call_vol or total_put_vol) else None
    near_otm_vol_oi = round(near_otm_call_vol / max(1, near_otm_call_oi), 2) if near_otm_call_vol > 0 else 0.0

    # Composite Gamma Squeeze Risk Score (0-100)
    sq_score = 0
    reasons: list[str] = []
    if call_wall_k and call_wall_dist_pct is not None:
        if 0.0 <= call_wall_dist_pct <= 7.0 and call_oi_by_k[call_wall_k] >= 1000:
            sq_score += 30
            reasons.append(f"heavy ${call_wall_k:g} Call Wall just +{call_wall_dist_pct:.1f}% above spot ({call_oi_by_k[call_wall_k]:,} OI)")
        elif 0.0 <= call_wall_dist_pct <= 12.0 and call_oi_by_k[call_wall_k] >= 500:
            sq_score += 15
    if cp_vol_ratio is not None:
        if cp_vol_ratio >= 2.2 and total_call_vol >= 2000:
            sq_score += 28
            reasons.append(f"call volume surging {cp_vol_ratio:.1f}x puts ({total_call_vol:,} calls)")
        elif cp_vol_ratio >= 1.5 and total_call_vol >= 500:
            sq_score += 15
    if near_otm_vol_oi >= 0.8 and near_otm_call_vol >= 500:
        sq_score += 24
        reasons.append(f"fresh near-OTM call buying ({near_otm_vol_oi:.2f}x Vol/OI)")
    elif near_otm_vol_oi >= 0.35 and near_otm_call_vol >= 300:
        sq_score += 12
    if short_vol_ratio_pct is not None and short_vol_ratio_pct >= 50.0:
        sq_score += 18 if (short_vol_zscore is not None and short_vol_zscore >= 1.2) else 10
        reasons.append(f"elevated FINRA short-sale flow ({short_vol_ratio_pct:.1f}%)")
    sq_score = min(100, sq_score)

    if sq_score >= 65:
        sq_risk = "HIGH"
        sq_read = (
            "Gamma Squeeze Watch (HIGH): " + "; ".join(reasons) +
            ". A break above the Call Wall can force dealers to chase shares — favor Long Calls or Bull Call Spreads; avoid naked short calls."
        )
    elif sq_score >= 40:
        sq_risk = "ELEVATED"
        sq_read = (
            "Elevated Squeeze / Upside Gamma: " + (", ".join(reasons) if reasons else "call positioning building above spot") +
            ". Watch for acceleration if spot approaches the Call Wall."
        )
    elif net_gex_m < -1.0:
        sq_risk = "VOL_AMP"
        sq_read = (
            f"Negative Net GEX (${net_gex_m:+.1f}M) — heavy put positioning near ${put_wall_k or spot:g} can amplify intraday swings in both directions."
        )
    else:
        sq_risk = "LOW"
        sq_read = (
            f"Balanced / Pinning Dealer Gamma (Net GEX ${net_gex_m:+.1f}M). "
            + (f"Key magnets: Call Wall ${call_wall_k:g} ({call_wall_dist_pct:+.1f}%), Put Wall ${put_wall_k:g} ({put_wall_dist_pct:+.1f}%)." if (call_wall_k and put_wall_k) else "No abnormal dealer squeeze pressure detected.")
        )

    # Flow bias from dollar premium
    tot_prem = est_call_prem + est_put_prem
    flow_bias = "BALANCED"
    if tot_prem >= 25000:
        call_share = est_call_prem / tot_prem
        if call_share >= 0.62:
            flow_bias = "BULLISH FLOW"
        elif call_share <= 0.38:
            flow_bias = "BEARISH FLOW"

    contract_records.sort(key=lambda x: x["_score"], reverse=True)
    top_contracts = [{k: v for k, v in rec.items() if k != "_score"} for rec in contract_records[:8]]

    return {
        "available": True,
        "squeeze_risk": sq_risk,
        "squeeze_score": sq_score,
        "summary": sq_read,
        "net_gex_m": net_gex_m,
        "call_wall_strike": call_wall_k,
        "call_wall_dist_pct": call_wall_dist_pct,
        "call_wall_gex_m": call_wall_gex_m,
        "call_wall_oi": call_oi_by_k.get(call_wall_k, 0) if call_wall_k else 0,
        "put_wall_strike": put_wall_k,
        "put_wall_dist_pct": put_wall_dist_pct,
        "put_wall_gex_m": put_wall_gex_m,
        "put_wall_oi": put_oi_by_k.get(put_wall_k, 0) if put_wall_k else 0,
        "total_call_vol": total_call_vol,
        "total_put_vol": total_put_vol,
        "call_put_vol_ratio": cp_vol_ratio,
        "total_call_oi": total_call_oi,
        "total_put_oi": total_put_oi,
        "est_call_premium_usd": round(est_call_prem, 0),
        "est_put_premium_usd": round(est_put_prem, 0),
        "flow_bias": flow_bias,
        "finra_short_vol_pct": round(short_vol_ratio_pct, 1) if short_vol_ratio_pct is not None else None,
        "finra_short_zscore": round(short_vol_zscore, 2) if short_vol_zscore is not None else None,
        "top_contracts": top_contracts,
    }


def get_ticker_vol_profile(db: Database, ticker: str, *, days: int = 365) -> dict[str, Any] | None:
    """Builds the full Historical HV + Historical IV + Term Structure profile for Options TradeLab."""
    sym = ticker.strip().upper()
    days = max(60, min(int(days), 1260))

    with db.connection() as conn:
        comp = conn.execute(
            "SELECT id, ticker, name, sector FROM companies WHERE ticker = %s",
            (sym,),
        ).fetchone()
        if not comp:
            return None
        cid = int(comp["id"])

        # Fetch daily bars with 270-day warmup so HV252 is ready across the full requested window
        bar_rows = conn.execute(
            """
            SELECT ts::date AS d, last(close, ts)::float8 AS close
            FROM market_bars_1m
            WHERE company_id = %s
              AND ts >= now() - (%s || ' days')::interval
            GROUP BY 1
            ORDER BY 1 ASC
            """,
            (cid, str(int(days * 1.55) + 400)),
        ).fetchall()

        surf_rows = conn.execute(
            """
            SELECT trade_date,
                   iv30::float8 AS iv30,
                   iv60::float8 AS iv60,
                   term_slope::float8 AS term_slope,
                   skew_25d::float8 AS skew_25d,
                   iv_rank_252d::float8 AS iv_rank_252d,
                   put_call_vol_ratio::float8 AS pcr
            FROM options_surface_daily
            WHERE company_id = %s
              AND trade_date >= current_date - (%s || ' days')::interval
            ORDER BY trade_date ASC
            """,
            (cid, str(max(days + 60, 420))),
        ).fetchall()

        # Latest live chain snapshot across near-term OPRA + cached long-dated LEAPS (last 48h deduped)
        latest_snap = conn.execute(
            """
            SELECT MAX(ts) AS ts FROM options_chain_snapshots WHERE company_id = %s
            """,
            (cid,),
        ).fetchone()
        chain_rows: list[dict[str, Any]] = []
        if latest_snap and latest_snap["ts"]:
            chain_rows = conn.execute(
                """
                SELECT DISTINCT ON (expiry_date, option_right, strike)
                       expiry_date, strike::float8 AS strike, option_right,
                       iv::float8 AS iv, delta::float8 AS delta,
                       gamma::float8 AS gamma, theta::float8 AS theta, vega::float8 AS vega,
                       bid::float8 AS bid, ask::float8 AS ask, last_price::float8 AS last_px,
                       COALESCE(volume, 0) AS volume, COALESCE(open_interest, 0) AS open_interest
                FROM options_chain_snapshots
                WHERE company_id = %s
                  AND ts >= %s - INTERVAL '48 hours'
                  AND expiry_date >= CURRENT_DATE
                ORDER BY expiry_date ASC, option_right ASC, strike ASC, ts DESC
                """,
                (cid, latest_snap["ts"]),
            ).fetchall()

        rf_row = conn.execute(
            "SELECT COALESCE(fed_funds, 4.5)::float8 AS rf FROM macro_regime_daily ORDER BY obs_date DESC LIMIT 1"
        ).fetchone()
        rf_rate = (float(rf_row["rf"]) / 100.0) if rf_row else 0.045

        short_row = conn.execute(
            """
            SELECT short_vol_ratio_pct::float8 AS short_vol_ratio_pct,
                   ratio_zscore::float8 AS ratio_zscore
            FROM finra_short_volume_daily
            WHERE company_id = %s
            ORDER BY trade_date DESC
            LIMIT 1
            """,
            (cid,),
        ).fetchone()
        short_vol_pct = float(short_row["short_vol_ratio_pct"]) if (short_row and short_row["short_vol_ratio_pct"] is not None) else None
        short_vol_z = float(short_row["ratio_zscore"]) if (short_row and short_row["ratio_zscore"] is not None) else None

    dates = [r["d"] for r in bar_rows if r["close"] and float(r["close"]) > 0]
    closes = [float(r["close"]) for r in bar_rows if r["close"] and float(r["close"]) > 0]
    spot = closes[-1] if closes else None

    hv10 = compute_rolling_hv(closes, 10)
    hv20 = compute_rolling_hv(closes, 20)
    hv30 = compute_rolling_hv(closes, 30)
    hv60 = compute_rolling_hv(closes, 60)
    hv252 = compute_rolling_hv(closes, 252)

    iv_by_date: dict[date, dict[str, Any]] = {r["trade_date"]: r for r in surf_rows}

    # Build aligned chart series over the requested `days` calendar window
    win_cutoff = (dates[-1] - timedelta(days=days)) if dates else (date.today() - timedelta(days=days))
    series: list[dict[str, Any]] = []
    for i, d in enumerate(dates):
        if d < win_cutoff:
            continue
        sr = iv_by_date.get(d)
        iv30_pct = round(float(sr["iv30"]) * 100.0, 2) if (sr and sr["iv30"] is not None) else None
        iv60_pct = round(float(sr["iv60"]) * 100.0, 2) if (sr and sr["iv60"] is not None) else None
        series.append(
            {
                "date": d.isoformat(),
                "close": round(closes[i], 2),
                "hv20": hv20[i],
                "hv30": hv30[i],
                "hv60": hv60[i],
                "iv30": iv30_pct,
                "iv60": iv60_pct,
            }
        )

    # Live Term Structure from latest chain snapshot (spanning near-term out to 2Y LEAPS)
    term_structure: list[dict[str, Any]] = []
    today_d = date.today()
    if chain_rows and spot:
        by_exp: dict[date, list[dict[str, Any]]] = defaultdict(list)
        for c in chain_rows:
            if c.get("iv") is not None and 0.02 < float(c["iv"]) < 4.5:
                by_exp[c["expiry_date"]].append(c)
        all_terms: list[dict[str, Any]] = []
        for exp_d in sorted(by_exp.keys()):
            dte = (exp_d - today_d).days
            if dte < 1 or dte > 760:
                continue
            pool = by_exp[exp_d]
            calls = [c for c in pool if str(c["option_right"]).upper().startswith("C")]
            puts = [c for c in pool if str(c["option_right"]).upper().startswith("P")]
            c_atm = min(calls, key=lambda x: abs(x["strike"] - spot)) if calls else None
            p_atm = min(puts, key=lambda x: abs(x["strike"] - spot)) if puts else None
            ivs = [float(x["iv"]) for x in (c_atm, p_atm) if x and abs(x["strike"] - spot) / spot <= 0.12]
            if not ivs:
                continue
            atm_iv = sum(ivs) / len(ivs)
            imp_move = round(atm_iv * math.sqrt(dte / 365.0) * 100.0, 2)
            all_terms.append(
                {
                    "expiry": exp_d.isoformat(),
                    "dte": dte,
                    "atm_iv_pct": round(atm_iv * 100.0, 2),
                    "call_iv_pct": round(float(c_atm["iv"]) * 100.0, 2) if c_atm else None,
                    "put_iv_pct": round(float(p_atm["iv"]) * 100.0, 2) if p_atm else None,
                    "implied_move_pct": imp_move,
                }
            )
        if len(all_terms) <= 12:
            term_structure = all_terms
        else:
            # Keep representative points across near-term AND longer-dated LEAPS
            near_t = [t for t in all_terms if t["dte"] <= 75][:6]
            far_t = [t for t in all_terms if t["dte"] > 75][:6]
            term_structure = sorted(near_t + far_t, key=lambda x: x["dte"])

    # Current headline metrics
    cur_hv10 = hv10[-1] if hv10 else None
    cur_hv20 = hv20[-1] if hv20 else None
    cur_hv30 = hv30[-1] if hv30 else None
    cur_hv60 = hv60[-1] if hv60 else None
    cur_hv252 = hv252[-1] if hv252 else None

    latest_surf = surf_rows[-1] if surf_rows else None
    cur_iv30 = round(float(latest_surf["iv30"]) * 100.0, 2) if (latest_surf and latest_surf["iv30"] is not None) else None
    cur_iv60 = round(float(latest_surf["iv60"]) * 100.0, 2) if (latest_surf and latest_surf["iv60"] is not None) else None
    cur_skew = round(float(latest_surf["skew_25d"]) * 100.0, 2) if (latest_surf and latest_surf["skew_25d"] is not None) else None
    cur_pcr = round(float(latest_surf["pcr"]), 2) if (latest_surf and latest_surf["pcr"] is not None) else None

    # Fallback cur_iv30 from live term structure (~30D expiry) if options_surface_daily hasn't synced yet
    if cur_iv30 is None and term_structure:
        near_30 = min(term_structure, key=lambda x: abs(x["dte"] - 30))
        cur_iv30 = near_30["atm_iv_pct"]

    # Term slope (front ~30D minus back ~60-90D)
    term_slope_pct = None
    if cur_iv30 is not None and cur_iv60 is not None:
        term_slope_pct = round(cur_iv30 - cur_iv60, 2)
    elif len(term_structure) >= 2:
        front = min(term_structure, key=lambda x: abs(x["dte"] - 30))
        back = max(term_structure, key=lambda x: x["dte"])
        if back["dte"] > front["dte"] + 14:
            term_slope_pct = round(front["atm_iv_pct"] - back["atm_iv_pct"], 2)

    term_regime = "Flat"
    if term_slope_pct is not None:
        if term_slope_pct >= 2.0:
            term_regime = "Backwardation"
        elif term_slope_pct <= -2.0:
            term_regime = "Contango"

    # 52W HV30 & IV30 ranks/percentiles
    one_yr_ago = (dates[-1] - timedelta(days=366)) if dates else (date.today() - timedelta(days=366))
    hv30_52w = [hv30[i] for i, d in enumerate(dates) if d >= one_yr_ago and hv30[i] is not None]
    iv30_52w = [round(float(r["iv30"]) * 100.0, 2) for r in surf_rows if r["trade_date"] >= one_yr_ago and r["iv30"] is not None]

    hv30_rank, hv30_pctile = compute_rank_and_percentile(cur_hv30, hv30_52w)
    iv_rank, iv_pctile = compute_rank_and_percentile(cur_iv30, iv30_52w)

    vrp_spread = round(cur_iv30 - cur_hv30, 2) if (cur_iv30 is not None and cur_hv30 is not None) else None
    iv_hv_ratio = round(cur_iv30 / cur_hv30, 2) if (cur_iv30 is not None and cur_hv30 and cur_hv30 > 0) else None
    regime, cue, rec_exprs = _classify_vol_regime(
        iv30_pct=cur_iv30,
        hv30_pct=cur_hv30,
        iv_rank=iv_rank,
        term_slope_pct=term_slope_pct,
    )

    long_dated = _build_long_dated_analysis(
        chain_rows,
        spot=spot,
        hv30=cur_hv30,
        hv60=cur_hv60,
        hv252=cur_hv252,
        rf_rate=rf_rate,
        today_d=today_d,
    )
    gamma_flow = _build_gamma_and_flow_radar(
        chain_rows,
        spot=spot,
        short_vol_ratio_pct=short_vol_pct,
        short_vol_zscore=short_vol_z,
        rf_rate=rf_rate,
        today_d=today_d,
    )

    return {
        "ticker": comp["ticker"],
        "name": comp["name"],
        "sector": comp["sector"],
        "days": days,
        "spot_px": round(spot, 2) if spot is not None else None,
        "summary": {
            "iv30_pct": cur_iv30,
            "iv60_pct": cur_iv60,
            "hv10_pct": cur_hv10,
            "hv20_pct": cur_hv20,
            "hv30_pct": cur_hv30,
            "hv60_pct": cur_hv60,
            "hv252_pct": cur_hv252,
            "vrp_spread_pct": vrp_spread,
            "iv_hv_ratio": iv_hv_ratio,
            "iv_rank_52w": iv_rank,
            "iv_pctile_52w": iv_pctile,
            "iv_high_52w": max(iv30_52w) if iv30_52w else None,
            "iv_low_52w": min(iv30_52w) if iv30_52w else None,
            "iv_obs_52w": len(iv30_52w),
            "hv30_rank_52w": hv30_rank,
            "hv30_pctile_52w": hv30_pctile,
            "hv30_high_52w": max(hv30_52w) if hv30_52w else None,
            "hv30_low_52w": min(hv30_52w) if hv30_52w else None,
            "skew_25d_pct": cur_skew,
            "put_call_vol_ratio": cur_pcr,
            "term_slope_pct": term_slope_pct,
            "term_regime": term_regime,
            "vol_regime": regime,
            "strategy_cue": cue,
            "recommended_expressions": rec_exprs,
        },
        "series": series,
        "term_structure": term_structure,
        "long_dated": long_dated,
        "gamma_flow": gamma_flow,
    }
