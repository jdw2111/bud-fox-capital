"""Illustrative Thematic Baskets Explorer (Current-Constituent Research Sandbox).

NOTE: Basket constituents reflect current 2026 theme leaders projected backward for
exploratory visual context only (subject to hindsight selection bias). Never use
historical thematic sandbox curves to tune live consensus desk weights.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from datetime import date
from typing import Any

from bfc.db import Database
from bfc.ops.regime_analogs import _load_macro_and_spy_map, _lookup_macro_on_or_before


# ---------------------------------------------------------------------------
# 8 Institutional Thematic Baskets (Goldman Marquee / Bloomberg Style)
# ---------------------------------------------------------------------------

THEMATIC_BASKETS: list[dict[str, Any]] = [
    {
        "code": "ai_infra",
        "ticker_tag": "BFCXAI",
        "name": "AI & Hyperscale Compute",
        "tagline": "GPUs, networking, foundry, hyperscalers & data-center thermal/power leaders.",
        "tickers": [
            "NVDA", "AVGO", "TSM", "AMD", "MSFT", "META", "AMZN", "GOOGL", "ANET",
            "MU", "VRT", "SMCI", "MRVL", "ARM", "PLTR", "ORCL", "DELL", "ETN", "VST", "CEG",
        ],
    },
    {
        "code": "power_defense",
        "ticker_tag": "BFCXPWR",
        "name": "Power Grid, Nuclear & Defense",
        "tagline": "Electrification, grid capex, nuclear baseload & next-gen defense primes.",
        "tickers": [
            "CEG", "VST", "GEV", "ETN", "PWR", "NEE", "OKLO", "LMT", "RTX",
            "NOC", "GD", "LHX", "AXON", "CAT", "URI", "HII", "GE", "HUBB",
        ],
    },
    {
        "code": "biotech_glp1",
        "ticker_tag": "BFCXBIO",
        "name": "GLP-1, Oncology & Clinical Biotech",
        "tagline": "Metabolic obesity leaders + high-conviction clinical & commercial biopharma.",
        "tickers": [
            "LLY", "NVO", "VRTX", "REGN", "AMGN", "GILD", "BIIB", "MRNA", "ALNY",
            "ARGX", "IONS", "INSM", "NBIX", "EXEL", "SRPT", "BMRN", "PCVX", "VKTX",
        ],
    },
    {
        "code": "quality_compounders",
        "ticker_tag": "BFCXQLT",
        "name": "Quality Cash-Flow Compounders",
        "tagline": "Wide-moat high-ROIC franchises with pricing power & elite free cash flow.",
        "tickers": [
            "MSFT", "AAPL", "V", "MA", "COST", "SPGI", "MCO", "FICO", "CTAS",
            "INTU", "CPRT", "KLAC", "SNPS", "CDNS", "TDG", "LIN", "SHW", "AJG",
        ],
    },
    {
        "code": "financials_credit",
        "ticker_tag": "BFCXFIN",
        "name": "Capital Markets, Alt Credit & Value",
        "tagline": "Money-center banks, private credit giants, specialty insurers & industrials.",
        "tickers": [
            "JPM", "GS", "MS", "BAC", "WFC", "BLK", "KKR", "APO", "BX",
            "CB", "PGR", "AXP", "C", "SCHW", "DE", "UNP", "PH", "ICE",
        ],
    },
    {
        "code": "cloud_cyber",
        "ticker_tag": "BFCXCYB",
        "name": "Enterprise Cloud & Cybersecurity",
        "tagline": "Zero-trust security, observability, data infrastructure & mission-critical SaaS.",
        "tickers": [
            "CRWD", "PANW", "FTNT", "ZS", "NET", "DDOG", "SNOW", "NOW", "CRM",
            "WDAY", "TEAM", "HUBS", "MDB", "CYBR", "OKTA", "APP", "ADBE", "ORCL",
        ],
    },
    {
        "code": "consumer_experiences",
        "ticker_tag": "BFCXCON",
        "name": "Global Consumer, Travel & Experiences",
        "tagline": "Category-killer retail, streaming, hospitality, cruise & mobility leaders.",
        "tickers": [
            "AMZN", "NFLX", "BKNG", "ABNB", "RCL", "MAR", "HLT", "UBER", "CMG",
            "CAVA", "LULU", "NKE", "SBUX", "WMT", "HD", "TJX", "MCD", "DIS",
        ],
    },
    {
        "code": "crypto_digital",
        "ticker_tag": "BFCXCRY",
        "name": "Crypto & Digital Asset Ecosystem",
        "tagline": "Spot crypto blue-chips, DeFi/L1s, exchanges, miners & digital asset proxies.",
        "tickers": [
            "BTC", "ETH", "SOL", "LINK", "AAVE", "UNI", "SUI", "COIN", "MSTR",
            "HOOD", "MARA", "RIOT", "CLSK", "IBIT",
        ],
    },
]

BASKET_BY_CODE = {b["code"]: b for b in THEMATIC_BASKETS}


# ---------------------------------------------------------------------------
# 6 Autonomous Desk-Weight & Strategy Combinations Tested Per Basket
# ---------------------------------------------------------------------------

STRATEGY_COMBINATIONS: list[dict[str, Any]] = [
    {
        "code": "equal_weight_bh",
        "name": "Equal-Weight Basket (GSX Baseline)",
        "style": "Benchmark",
        "description": "Monthly equal-weight rebalanced across all active theme constituents.",
        "boosted_desks": [],
        "excluded_desks": [],
        "weights": {"mom": 0.0, "qual": 0.0, "lowvol": 0.0, "meanrev": 0.0},
        "top_n": 999,
        "regime_hedge": False,
        "trend_filter": False,
    },
    {
        "code": "balanced_multi_desk",
        "name": "Balanced Multi-Factor Proxy",
        "style": "Illustrative Sandbox",
        "description": "Illustrative factor proxy: Momentum (45%), Fundamental Quality/Margins (35%), Low-Vol (20%). Current 2026 constituents — exploratory only.",
        "boosted_desks": ["fundamentals", "technicals", "earnings_guidance"],
        "excluded_desks": [],
        "weights": {"mom": 0.45, "qual": 0.35, "lowvol": 0.20, "meanrev": 0.0},
        "top_n": 8,
        "regime_hedge": False,
        "trend_filter": False,
    },
    {
        "code": "momentum_tech_only",
        "name": "Price & Trend Proxy (>200D SMA)",
        "style": "Illustrative Trend",
        "description": "Illustrative momentum + 200D SMA trend filter proxy (current 2026 constituents — exploratory only).",
        "boosted_desks": ["technicals"],
        "excluded_desks": ["fundamentals"],
        "weights": {"mom": 0.85, "qual": 0.0, "lowvol": 0.15, "meanrev": 0.0},
        "top_n": 6,
        "regime_hedge": False,
        "trend_filter": True,
    },
    {
        "code": "fundamental_quality_only",
        "name": "Quality Margins & FCF Proxy",
        "style": "Illustrative Quality",
        "description": "Illustrative GAAP quality & low-vol proxy (current 2026 constituents — exploratory only).",
        "boosted_desks": ["fundamentals", "earnings_guidance"],
        "excluded_desks": ["technicals", "sentiment_news"],
        "weights": {"mom": 0.10, "qual": 0.70, "lowvol": 0.20, "meanrev": 0.0},
        "top_n": 7,
        "regime_hedge": False,
        "trend_filter": False,
    },
    {
        "code": "macro_regime_adaptive",
        "name": "Macro-Regime Dial Overlay (20Y FRED)",
        "style": "Illustrative Regime",
        "description": "Applies deterministic FRED macro regime exposure scaling to the theme proxy (current 2026 constituents — exploratory only).",
        "boosted_desks": ["fundamentals"],
        "excluded_desks": [],
        "weights": {"mom": 0.40, "qual": 0.35, "lowvol": 0.25, "meanrev": 0.0},
        "top_n": 8,
        "regime_hedge": True,
        "trend_filter": False,
    },
    {
        "code": "concentrated_top5_sniper",
        "name": "Concentrated Top-5 Trend Proxy",
        "style": "Illustrative Top-5",
        "description": "Top-5 momentum + quality names above 200D SMA (current 2026 constituents — exploratory only).",
        "boosted_desks": ["technicals", "fundamentals"],
        "excluded_desks": [],
        "weights": {"mom": 0.55, "qual": 0.35, "lowvol": 0.10, "meanrev": 0.0},
        "top_n": 5,
        "regime_hedge": False,
        "trend_filter": True,
    },
]


# ---------------------------------------------------------------------------
# Pure Performance & Ranking Math (100% Unit-Testable)
# ---------------------------------------------------------------------------


def compute_curve_metrics(monthly_returns: list[float], spy_monthly_returns: list[float] | None = None) -> dict[str, Any]:
    """Computes Total Return, CAGR, Sharpe, Sortino, Max Drawdown, Win Month % & Alpha vs SPY."""
    if not monthly_returns:
        return {
            "months": 0,
            "total_return_pct": 0.0,
            "cagr_pct": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown_pct": 0.0,
            "win_month_pct": 0.0,
            "alpha_vs_spy_pct": None,
        }

    nav = 100.0
    peak = 100.0
    max_dd = 0.0
    for r in monthly_returns:
        nav *= 1.0 + r
        if nav > peak:
            peak = nav
        dd = ((nav / peak) - 1.0) * 100.0
        if dd < max_dd:
            max_dd = dd

    n = len(monthly_returns)
    total_ret = (nav / 100.0 - 1.0) * 100.0
    years = max(1.0 / 12.0, n / 12.0)
    cagr = ((max(0.01, nav) / 100.0) ** (1.0 / years) - 1.0) * 100.0

    mean_m = sum(monthly_returns) / n
    var_m = sum((r - mean_m) ** 2 for r in monthly_returns) / max(1, n - 1)
    std_m = math.sqrt(var_m)
    rf_m = 0.035 / 12.0  # 3.5% annualized risk-free hurdle
    sharpe = ((mean_m - rf_m) / std_m) * math.sqrt(12.0) if std_m > 1e-9 else 0.0

    downside = [min(0.0, r - rf_m) for r in monthly_returns]
    d_std = math.sqrt(sum(d * d for d in downside) / max(1, n))
    sortino = ((mean_m - rf_m) / d_std) * math.sqrt(12.0) if d_std > 1e-9 else 0.0

    win_pct = (sum(1 for r in monthly_returns if r > 0) / n) * 100.0

    alpha_spy = None
    if spy_monthly_returns and len(spy_monthly_returns) == n:
        spy_nav = 100.0
        for sr in spy_monthly_returns:
            spy_nav *= 1.0 + sr
        spy_tot = (spy_nav / 100.0 - 1.0) * 100.0
        alpha_spy = round(total_ret - spy_tot, 2)

    return {
        "months": n,
        "total_return_pct": round(total_ret, 2),
        "cagr_pct": round(cagr, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "win_month_pct": round(win_pct, 1),
        "alpha_vs_spy_pct": alpha_spy,
    }


def _rank_normalize(scores: dict[str, float]) -> dict[str, float]:
    """Maps raw cross-sectional factor values into [0.0, 1.0] percentile ranks."""
    if not scores:
        return {}
    if len(scores) == 1:
        k = next(iter(scores))
        return {k: 0.5}
    ordered = sorted(scores.items(), key=lambda x: x[1])
    denom = float(len(ordered) - 1)
    return {k: idx / denom for idx, (k, _) in enumerate(ordered)}


def simulate_strategy_on_basket(
    strategy: dict[str, Any],
    rebalance_dates: list[date],
    price_maps: dict[str, tuple[list[date], list[float]]],
    qual_maps: dict[str, list[tuple[date, float]]],
    macro_dates: list[date],
    macro_map: dict[date, dict[str, Any]],
    spy_series: tuple[list[date], list[float]] | None,
) -> dict[str, Any]:
    """Runs a strictly point-in-time monthly rebalanced simulation for one desk-weight strategy."""
    if len(rebalance_dates) < 3:
        return {"code": strategy["code"], "metrics": compute_curve_metrics([]), "curve": []}

    def _px_on_or_before(tkr: str, dt: date) -> tuple[int, float] | None:
        tup = price_maps.get(tkr)
        if not tup:
            return None
        ds, cs = tup
        pos = bisect_right(ds, dt) - 1
        if pos < 0:
            return None
        # Reject stale price (>12 calendar days old)
        if (dt - ds[pos]).days > 12:
            return None
        return pos, cs[pos]

    def _qual_on_or_before(tkr: str, dt: date) -> float:
        qlist = qual_maps.get(tkr)
        if not qlist:
            return 0.0
        best = 0.0
        for qd, qscore in qlist:
            if qd <= dt:
                best = qscore
            else:
                break
        return best

    nav = 100.0
    spy_nav = 100.0
    monthly_rets: list[float] = []
    spy_rets: list[float] = []
    curve: list[dict[str, Any]] = [{"date": str(rebalance_dates[0]), "nav": 100.0, "spy": 100.0}]

    w = strategy["weights"]
    top_n = int(strategy["top_n"])
    use_regime = bool(strategy["regime_hedge"])
    use_trend = bool(strategy["trend_filter"])
    tickers = list(price_maps.keys())

    for i in range(len(rebalance_dates) - 1):
        d0 = rebalance_dates[i]
        d1 = rebalance_dates[i + 1]

        # SPY monthly return
        spy_r = 0.0
        if spy_series:
            sds, scs = spy_series
            p0 = bisect_right(sds, d0) - 1
            p1 = bisect_right(sds, d1) - 1
            if p0 >= 0 and p1 >= 0 and scs[p0] > 0:
                spy_r = (scs[p1] / scs[p0]) - 1.0
        spy_rets.append(spy_r)
        spy_nav *= 1.0 + spy_r

        # Current macro regime on d0 (point-in-time!)
        m_ctx = _lookup_macro_on_or_before(d0, macro_dates, macro_map)
        regime = m_ctx.get("regime_label", "risk_on")

        # Gather active constituents with point-in-time factors
        mom_raw: dict[str, float] = {}
        qual_raw: dict[str, float] = {}
        lowvol_raw: dict[str, float] = {}
        meanrev_raw: dict[str, float] = {}
        fwd_map: dict[str, float] = {}
        above_200: dict[str, bool] = {}

        for tkr in tickers:
            r0 = _px_on_or_before(tkr, d0)
            if not r0 or r0[1] <= 0:
                continue
            idx0, px0 = r0
            # Determine membership strictly at formation (d0); if missing at d1, use last observed price up to d1 (never drop retrospectively!)
            r1 = _px_on_or_before(tkr, d1)
            if r1 and r1[1] > 0:
                px1 = r1[1]
            else:
                ds_all, cs_all = price_maps[tkr]
                p_last = bisect_right(ds_all, d1) - 1
                px1 = cs_all[p_last] if p_last >= idx0 else px0
            # Unclipped real economic return (clamped only at -100% limited liability floor)
            fwd_map[tkr] = max(-1.0, (px1 / px0) - 1.0)

            ds, cs = price_maps[tkr]
            # 6M-1M momentum (or available trailing return)
            lb = min(idx0, 126)
            ret_6m = (px0 / cs[idx0 - lb]) - 1.0 if lb >= 20 and cs[idx0 - lb] > 0 else 0.0
            lb_1m = min(idx0, 21)
            ret_1m = (px0 / cs[idx0 - lb_1m]) - 1.0 if lb_1m >= 10 and cs[idx0 - lb_1m] > 0 else 0.0

            # 60D realized volatility
            v_start = max(0, idx0 - 60)
            sub_c = cs[v_start : idx0 + 1]
            if len(sub_c) >= 10:
                drs = [(sub_c[k] / sub_c[k - 1]) - 1.0 for k in range(1, len(sub_c)) if sub_c[k - 1] > 0]
                if drs:
                    md = sum(drs) / len(drs)
                    vol = math.sqrt(sum((x - md) ** 2 for x in drs) / max(1, len(drs) - 1))
                else:
                    vol = 0.02
            else:
                vol = 0.02

            sma_n = min(idx0 + 1, 200)
            sma200 = sum(cs[idx0 + 1 - sma_n : idx0 + 1]) / sma_n if sma_n >= 20 else px0
            above_200[tkr] = px0 >= sma200

            mom_raw[tkr] = ret_6m
            qual_raw[tkr] = _qual_on_or_before(tkr, d0)
            lowvol_raw[tkr] = -vol  # lower vol = higher score
            meanrev_raw[tkr] = -ret_1m  # bigger recent dip = higher mean-reversion score

        if not fwd_map:
            monthly_rets.append(0.0)
            curve.append({"date": str(d1), "nav": round(nav, 2), "spy": round(spy_nav, 2)})
            continue

        # Equal-Weight baseline
        if strategy["code"] == "equal_weight_bh":
            port_r = sum(fwd_map.values()) / len(fwd_map)
        else:
            r_mom = _rank_normalize(mom_raw)
            r_qual = _rank_normalize(qual_raw)
            r_lv = _rank_normalize(lowvol_raw)
            r_mr = _rank_normalize(meanrev_raw)

            wm, wq, wv, wmr = w["mom"], w["qual"], w["lowvol"], w["meanrev"]
            gross_exposure = 1.0

            # Regime-adaptive desk weight tilt!
            if use_regime:
                if regime == "tightening":
                    wm, wq, wv, wmr = 0.25, 0.45, 0.30, 0.0
                    gross_exposure = 0.75
                elif regime == "recession_watch":
                    wm, wq, wv, wmr = 0.20, 0.45, 0.35, 0.0
                    gross_exposure = 0.65
                elif regime == "credit_stress":
                    # Contrarian quality + washed-out dip buying (proven by our 10Y regime study!)
                    wm, wq, wv, wmr = 0.10, 0.35, 0.15, 0.40
                    gross_exposure = 0.85

            scored: list[tuple[float, str]] = []
            for tkr in fwd_map:
                if use_trend and not above_200.get(tkr, True):
                    continue
                sc = (
                    wm * r_mom.get(tkr, 0.5)
                    + wq * r_qual.get(tkr, 0.5)
                    + wv * r_lv.get(tkr, 0.5)
                    + wmr * r_mr.get(tkr, 0.5)
                )
                scored.append((sc, tkr))

            if not scored:
                # Trend filter moved 100% to T-bills (~3.5%/yr)
                port_r = 0.035 / 12.0
            else:
                scored.sort(key=lambda x: x[0], reverse=True)
                chosen = [t for _, t in scored[: min(top_n, len(scored))]]
                eq_r = sum(fwd_map[t] for t in chosen) / len(chosen)
                # Blend risky exposure + cash earning 3.5% T-bill yield
                cash_r = 0.035 / 12.0
                # If trend filter reduced count below target, park unallocated slots in T-bills
                slot_scale = min(1.0, len(chosen) / max(1, min(top_n, len(fwd_map)))) if use_trend else 1.0
                eff_exp = gross_exposure * slot_scale
                port_r = eff_exp * eq_r + (1.0 - eff_exp) * cash_r

        monthly_rets.append(port_r)
        nav *= 1.0 + port_r
        curve.append({"date": str(d1), "nav": round(nav, 2), "spy": round(spy_nav, 2)})

    metrics = compute_curve_metrics(monthly_rets, spy_rets)
    return {
        "code": strategy["code"],
        "name": strategy["name"],
        "style": strategy["style"],
        "description": strategy["description"],
        "boosted_desks": strategy["boosted_desks"],
        "excluded_desks": strategy["excluded_desks"],
        "metrics": metrics,
        "curve": curve,
    }


# ---------------------------------------------------------------------------
# Database Orchestrators (Tournament Tearsheet + 8-Theme Leaderboard)
# ---------------------------------------------------------------------------


def _load_basket_data(
    conn,
    tickers: list[str],
    years: int,
) -> tuple[
    list[dict[str, Any]],
    dict[str, tuple[list[date], list[float]]],
    dict[str, list[tuple[date, float]]],
    tuple[list[date], list[float]] | None,
]:
    comps = conn.execute(
        """
        SELECT c.id, c.ticker, c.name, c.sector, c.market_cap_usd
        FROM companies c
        WHERE c.ticker = ANY(%s) AND c.is_active = TRUE
        """,
        (tickers,),
    ).fetchall()
    cid_to_tkr = {int(c["id"]): str(c["ticker"]) for c in comps}
    cids = list(cid_to_tkr.keys())

    # Include SPY for benchmark
    spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
    all_cids = list(cids)
    spy_cid = int(spy_row["id"]) if spy_row else None
    if spy_cid and spy_cid not in all_cids:
        all_cids.append(spy_cid)

    if not all_cids:
        return [], {}, {}, None

    # Fetch extra 1Y buffer for 200D SMA / 6M momentum warm-up
    bars = conn.execute(
        """
        SELECT company_id, ts::date AS d, close::float8 AS close
        FROM market_bars_1m
        WHERE company_id = ANY(%s)
          AND ts >= now() - (%s || ' years')::interval
          AND close > 0
        ORDER BY company_id, ts ASC
        """,
        (all_cids, int(years) + 1),
    ).fetchall()

    price_maps: dict[str, tuple[list[date], list[float]]] = {}
    spy_series: tuple[list[date], list[float]] | None = None
    temp_d: dict[int, list[date]] = {}
    temp_c: dict[int, list[float]] = {}
    for b in bars:
        cid = int(b["company_id"])
        temp_d.setdefault(cid, []).append(b["d"])
        temp_c.setdefault(cid, []).append(float(b["close"]))

    for cid, tkr in cid_to_tkr.items():
        if cid in temp_d and len(temp_d[cid]) >= 40:
            price_maps[tkr] = (temp_d[cid], temp_c[cid])
    if spy_cid and spy_cid in temp_d:
        spy_series = (temp_d[spy_cid], temp_c[spy_cid])

    # Load point-in-time XBRL quality proxy (`filed_date` + operating margin + FCF margin)
    fins = conn.execute(
        """
        SELECT company_id, COALESCE(filed_date, period_end) AS avail_date,
               revenue_usd::float8 AS rev, operating_income_usd::float8 AS opinc,
               free_cash_flow_usd::float8 AS fcf
        FROM company_financials
        WHERE company_id = ANY(%s) AND revenue_usd > 0
        ORDER BY company_id, COALESCE(filed_date, period_end) ASC
        """,
        (cids,),
    ).fetchall()

    qual_maps: dict[str, list[tuple[date, float]]] = {}
    for f in fins:
        tkr = cid_to_tkr.get(int(f["company_id"]))
        if not tkr or not f["avail_date"]:
            continue
        rev = float(f["rev"])
        op_m = (float(f["opinc"]) / rev) if f["opinc"] is not None else 0.0
        fcf_m = (float(f["fcf"]) / rev) if f["fcf"] is not None else 0.0
        q_score = max(-1.0, min(1.0, 0.6 * op_m + 0.4 * fcf_m))
        qual_maps.setdefault(tkr, []).append((f["avail_date"], q_score))

    return [dict(c) for c in comps], price_maps, qual_maps, spy_series


def _build_monthly_rebalance_dates(
    price_maps: dict[str, tuple[list[date], list[float]]],
    spy_series: tuple[list[date], list[float]] | None,
    years: int,
) -> list[date]:
    ref_dates = spy_series[0] if spy_series else (next(iter(price_maps.values()))[0] if price_maps else [])
    if not ref_dates:
        return []
    end_d = ref_dates[-1]
    start_year = end_d.year - int(years)
    start_d = date(max(2012, start_year), end_d.month, min(28, end_d.day))

    # Pick last trading day of each calendar month inside [start_d, end_d]
    by_ym: dict[tuple[int, int], date] = {}
    for d in ref_dates:
        if d < start_d:
            continue
        by_ym[(d.year, d.month)] = d
    return [by_ym[k] for k in sorted(by_ym.keys())]


def run_thematic_basket_tournament(
    db: Database,
    *,
    basket_code: str,
    years: int = 5,
    user_handle: str = "bud",
) -> dict[str, Any]:
    """Runs all 6 desk-weight strategy combinations on one Goldman-style Thematic Basket."""
    basket = BASKET_BY_CODE.get(basket_code.strip().lower())
    if not basket:
        raise ValueError(f"Unknown thematic basket '{basket_code}'. Valid: {list(BASKET_BY_CODE.keys())}")

    with db.connection() as conn:
        comps, price_maps, qual_maps, spy_series = _load_basket_data(conn, basket["tickers"], years)
        macro_dates, macro_map = _load_macro_and_spy_map(conn)

        # Pull current 25-desk consensus for each constituent
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        con_map: dict[str, dict[str, Any]] = {}
        if u and comps:
            rows = conn.execute(
                """
                SELECT c.ticker, s.consensus_score::float8 AS consensus_score,
                       s.bullish_desks, s.bearish_desks, s.desks_reporting
                FROM v_user_consensus_signals s
                JOIN companies c ON c.id = s.company_id
                WHERE s.user_id = %s AND c.ticker = ANY(%s)
                """,
                (u["id"], [c["ticker"] for c in comps]),
            ).fetchall()
            for r in rows:
                con_map[str(r["ticker"])] = dict(r)

    reb_dates = _build_monthly_rebalance_dates(price_maps, spy_series, years)
    results: list[dict[str, Any]] = []
    for strat in STRATEGY_COMBINATIONS:
        res = simulate_strategy_on_basket(
            strat, reb_dates, price_maps, qual_maps, macro_dates, macro_map, spy_series
        )
        results.append(res)

    baseline = next((r for r in results if r["code"] == "equal_weight_bh"), results[0] if results else None)
    base_tot = baseline["metrics"]["total_return_pct"] if baseline else 0.0
    for r in results:
        r["metrics"]["alpha_vs_basket_pct"] = round(r["metrics"]["total_return_pct"] - base_tot, 2)

    # Crown winner by Sharpe (tie-break on total return)
    ranked = sorted(
        results,
        key=lambda x: (x["metrics"]["sharpe"], x["metrics"]["total_return_pct"]),
        reverse=True,
    )
    winner = ranked[0] if ranked else None

    # Build constituent snapshot table
    constituents: list[dict[str, Any]] = []
    for c in comps:
        tkr = c["ticker"]
        tup = price_maps.get(tkr)
        last_px = round(tup[1][-1], 2) if tup else None
        ret_1y = (
            round(((tup[1][-1] / tup[1][-252]) - 1.0) * 100.0, 1)
            if (tup and len(tup[1]) >= 252 and tup[1][-252] > 0)
            else None
        )
        con = con_map.get(tkr)
        constituents.append(
            {
                "ticker": tkr,
                "name": c["name"],
                "sector": c["sector"],
                "price": last_px,
                "ret_1y_pct": ret_1y,
                "consensus_score": con["consensus_score"] if con else None,
                "bullish_desks": con["bullish_desks"] if con else 0,
                "bearish_desks": con["bearish_desks"] if con else 0,
                "desks_reporting": con["desks_reporting"] if con else 0,
            }
        )
    constituents.sort(key=lambda x: float(x["consensus_score"] if x["consensus_score"] is not None else -9.0), reverse=True)

    # Compute SPY total return over exact same window
    spy_tot_pct = None
    if baseline and baseline["curve"]:
        spy_tot_pct = round(baseline["curve"][-1]["spy"] - 100.0, 2)

    return {
        "basket": {
            "code": basket["code"],
            "ticker_tag": basket["ticker_tag"],
            "name": basket["name"],
            "tagline": basket["tagline"],
            "active_constituents": len(price_maps),
        },
        "years": years,
        "date_range": {"start": str(reb_dates[0]), "end": str(reb_dates[-1])} if reb_dates else {},
        "spy_total_return_pct": spy_tot_pct,
        "winner_code": winner["code"] if winner else None,
        "winner_name": winner["name"] if winner else None,
        "baseline_curve": baseline["curve"] if baseline else [],
        "winner_curve": winner["curve"] if winner else [],
        "strategies": ranked,
        "constituents": constituents,
    }


def run_all_themes_leaderboard(
    db: Database,
    *,
    years: int = 5,
    user_handle: str = "bud",
) -> dict[str, Any]:
    """Runs the 6-strategy tournament across all 8 Goldman-style Thematic Baskets."""
    cards: list[dict[str, Any]] = []
    spy_ret = None
    for b in THEMATIC_BASKETS:
        t = run_thematic_basket_tournament(db, basket_code=b["code"], years=years, user_handle=user_handle)
        if spy_ret is None:
            spy_ret = t.get("spy_total_return_pct")
        baseline = next((s for s in t["strategies"] if s["code"] == "equal_weight_bh"), None)
        winner = t["strategies"][0] if t["strategies"] else None
        bulls = sum(1 for c in t["constituents"] if (c["consensus_score"] or 0) > 0.15)
        bears = sum(1 for c in t["constituents"] if (c["consensus_score"] or 0) < -0.15)
        cards.append(
            {
                "code": b["code"],
                "ticker_tag": b["ticker_tag"],
                "name": b["name"],
                "tagline": b["tagline"],
                "constituents_count": t["basket"]["active_constituents"],
                "live_bulls": bulls,
                "live_bears": bears,
                "baseline_return_pct": baseline["metrics"]["total_return_pct"] if baseline else None,
                "baseline_sharpe": baseline["metrics"]["sharpe"] if baseline else None,
                "winner_code": winner["code"] if winner else None,
                "winner_name": winner["name"] if winner else None,
                "winner_style": winner["style"] if winner else None,
                "winner_return_pct": winner["metrics"]["total_return_pct"] if winner else None,
                "winner_cagr_pct": winner["metrics"]["cagr_pct"] if winner else None,
                "winner_sharpe": winner["metrics"]["sharpe"] if winner else None,
                "winner_max_dd_pct": winner["metrics"]["max_drawdown_pct"] if winner else None,
                "alpha_vs_spy_pct": winner["metrics"]["alpha_vs_spy_pct"] if winner else None,
                "alpha_vs_basket_pct": winner["metrics"]["alpha_vs_basket_pct"] if winner else None,
            }
        )
    cards.sort(key=lambda x: float(x["winner_sharpe"] or -99), reverse=True)
    return {
        "years": years,
        "spy_total_return_pct": spy_ret,
        "themes": cards,
    }
