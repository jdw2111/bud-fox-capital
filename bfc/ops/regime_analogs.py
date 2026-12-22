"""Regime-Conditioned Historical Pattern Analog Matcher & Cross-Regime Backtester.

Solves the classic institutional problem: identical chart patterns produce vastly
different forward returns depending on credit spreads (HY OAS), yield-curve slope,
policy tightening, VIX, and S&P 500 valuation/stretch.

Uses:
  - 15 years of daily OHLCV prices (`market_bars_1m`)
  - 20 years of daily FRED macro & credit regimes (`macro_regime_daily`)
  - SPY 200D relative stretch & 1Y return as an S&P 500 rich/cheap context proxy
"""

from __future__ import annotations

import math
from bisect import bisect_right
from datetime import date
from typing import Any

from bfc.db import Database


# ---------------------------------------------------------------------------
# Pure Mathematical & Statistical Helpers (100% Unit-Testable)
# ---------------------------------------------------------------------------


def normalize_price_window(closes: list[float]) -> list[float]:
    """Converts a price window into cumulative % return path starting at 0.0."""
    if not closes or closes[0] <= 0:
        return []
    base = float(closes[0])
    return [round(((float(c) / base) - 1.0) * 100.0, 4) for c in closes]


def pearson_similarity(a: list[float], b: list[float]) -> float:
    """Pearson correlation in [-1.0, 1.0] between two equal-length trajectories."""
    n = min(len(a), len(b))
    if n < 3:
        return 0.0
    xs = a[:n]
    ys = b[:n]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, num / (dx * dy)))


def trajectory_similarity(path_a: list[float], path_b: list[float]) -> float:
    """Blends trajectory shape (Pearson corr) and magnitude proximity into [0.0, 1.0]."""
    if len(path_a) != len(path_b) or len(path_a) < 5:
        return 0.0
    corr = pearson_similarity(path_a, path_b)
    # Shape score maps [-1, 1] -> [0, 1] (negative correlation penalizes heavily)
    shape_score = max(0.0, corr)
    # Magnitude proximity: compare total return & path RMS difference
    rms_diff = math.sqrt(sum((x - y) ** 2 for x, y in zip(path_a, path_b)) / len(path_a))
    scale = max(6.0, max(abs(x) for x in path_a) + 2.0)
    mag_score = math.exp(-rms_diff / (scale * 1.4))
    return round(max(0.0, min(1.0, 0.65 * shape_score + 0.35 * mag_score)), 4)


def macro_context_similarity(cur: dict[str, float | None], hist: dict[str, float | None]) -> float:
    """Computes [0.0, 1.0] similarity between two macro/credit/market states.

    Features and institutional scale widths:
      - hy_oas_pct (credit spreads): scale 1.50% (150 bps)
      - yield_curve_10y2y: scale 0.90%
      - vix: scale 8.0 pts
      - fed_funds: scale 2.25%
      - spy_vs_200d_pct (market stretch / valuation proxy): scale 9.0%
    """
    specs = (
        ("hy_oas_pct", 1.50, 1.30),
        ("hy_oas_chg_20d", 0.65, 1.25),   # Path velocity: widening shock vs compressing!
        ("hy_oas_off_peak", 0.90, 1.15),  # Peak stress vs post-peak healing!
        ("yield_curve_10y2y", 0.90, 1.10),
        ("vix", 8.0, 1.05),
        ("fed_funds", 2.25, 0.85),
        ("spy_vs_200d_pct", 9.0, 1.20),
    )
    w_sum = 0.0
    dist_sq = 0.0
    for key, scale, weight in specs:
        v1 = cur.get(key)
        v2 = hist.get(key)
        if v1 is None or v2 is None:
            continue
        z = (float(v1) - float(v2)) / scale
        dist_sq += weight * (z * z)
        w_sum += weight
    if w_sum <= 0:
        return 0.5
    rms_z = math.sqrt(dist_sq / w_sum)
    # Smooth Gaussian-like kernel: rms_z=0 -> 1.0, rms_z=1.0 -> 0.61, rms_z=2.0 -> 0.14
    return round(math.exp(-0.5 * rms_z * rms_z), 4)


def classify_spy_stretch_band(spy_vs_200d_pct: float | None) -> str:
    """Buckets S&P 500 relative extension vs 200D SMA into Cheap / Fair / Stretched."""
    if spy_vs_200d_pct is None:
        return "fair_midcycle"
    if spy_vs_200d_pct <= -4.0:
        return "cheap_pullback"
    if spy_vs_200d_pct >= 8.0:
        return "expensive_stretched"
    return "fair_midcycle"


def decluster_candidates(
    candidates: list[dict[str, Any]],
    *,
    score_key: str,
    min_gap_indices: int = 25,
    top_k: int = 15,
) -> list[dict[str, Any]]:
    """Greedy non-overlapping episode selector so adjacent trading days don't double-count."""
    ranked = sorted(candidates, key=lambda x: float(x.get(score_key, 0.0)), reverse=True)
    picked: list[dict[str, Any]] = []
    picked_idxs: list[int] = []
    for c in ranked:
        idx = int(c["_idx"])
        if any(abs(idx - pi) < min_gap_indices for pi in picked_idxs):
            continue
        picked.append(c)
        picked_idxs.append(idx)
        if len(picked) >= top_k:
            break
    return picked


def summarize_forward_outcomes(episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregates win rates, median/mean forward returns (20D/60D/120D) & median drawdown."""
    def _stats(key: str) -> dict[str, float | int | None]:
        vals = sorted(float(e[key]) for e in episodes if e.get(key) is not None)
        if not vals:
            return {"n": 0, "win_rate_pct": None, "median_pct": None, "mean_pct": None, "p25_pct": None, "p75_pct": None}
        n = len(vals)
        wins = sum(1 for v in vals if v > 0)
        med = vals[n // 2] if (n % 2 == 1) else ((vals[n // 2 - 1] + vals[n // 2]) / 2.0)
        return {
            "n": n,
            "win_rate_pct": round((wins / n) * 100.0, 1),
            "median_pct": round(med, 2),
            "mean_pct": round(sum(vals) / n, 2),
            "p25_pct": round(vals[max(0, int(0.25 * (n - 1)))], 2),
            "p75_pct": round(vals[min(n - 1, int(0.75 * (n - 1)))], 2),
        }

    dd_vals = sorted(float(e["max_dd_60d_pct"]) for e in episodes if e.get("max_dd_60d_pct") is not None)
    dd_med = None
    if dd_vals:
        dn = len(dd_vals)
        dd_med = round(dd_vals[dn // 2] if (dn % 2 == 1) else ((dd_vals[dn // 2 - 1] + dd_vals[dn // 2]) / 2.0), 2)
    return {
        "count": len(episodes),
        "fwd_20d": _stats("fwd_20d_pct"),
        "fwd_60d": _stats("fwd_60d_pct"),
        "fwd_120d": _stats("fwd_120d_pct"),
        "median_max_dd_60d_pct": dd_med,
    }


# ---------------------------------------------------------------------------
# Database Loaders & Main Public Engines
# ---------------------------------------------------------------------------


def _load_macro_and_spy_map(conn) -> tuple[list[date], dict[date, dict[str, Any]]]:
    """Loads 20Y daily macro regimes + SPY 200D stretch proxy keyed by date."""
    regimes = conn.execute(
        """
        SELECT obs_date, regime_label, yield_curve_10y2y, hy_oas_pct, vix,
               fed_funds, nfci, dgs10, summary,
               hy_oas_chg_20d, hy_oas_chg_60d, hy_oas_1y_peak,
               hy_oas_off_peak, spread_phase, capitulation_index
        FROM macro_regime_daily
        ORDER BY obs_date ASC
        """
    ).fetchall()

    spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
    spy_stretch: dict[date, float] = {}
    if spy_row:
        spy_bars = conn.execute(
            """
            SELECT ts::date AS d, close::float8 AS close
            FROM market_bars_1m
            WHERE company_id = %s
            ORDER BY ts ASC
            """,
            (spy_row["id"],),
        ).fetchall()
        closes = [float(b["close"]) for b in spy_bars]
        running = 0.0
        for i, b in enumerate(spy_bars):
            running += closes[i]
            if i >= 200:
                running -= closes[i - 200]
                sma200 = running / 200.0
                if sma200 > 0:
                    spy_stretch[b["d"]] = round(((closes[i] / sma200) - 1.0) * 100.0, 2)
            elif i >= 50:
                sma = running / (i + 1)
                if sma > 0:
                    spy_stretch[b["d"]] = round(((closes[i] / sma) - 1.0) * 100.0, 2)

    dates: list[date] = []
    by_date: dict[date, dict[str, Any]] = {}
    last_spy: float | None = None
    for r in regimes:
        d = r["obs_date"]
        if d in spy_stretch:
            last_spy = spy_stretch[d]
        rec = dict(r)
        rec["spy_vs_200d_pct"] = last_spy
        rec["spy_stretch_band"] = classify_spy_stretch_band(last_spy)
        dates.append(d)
        by_date[d] = rec
    return dates, by_date


def _lookup_macro_on_or_before(
    d: date,
    macro_dates: list[date],
    macro_map: dict[date, dict[str, Any]],
) -> dict[str, Any]:
    if not macro_dates:
        return {
            "regime_label": "risk_on",
            "yield_curve_10y2y": None,
            "hy_oas_pct": None,
            "vix": None,
            "fed_funds": None,
            "spy_vs_200d_pct": None,
            "spy_stretch_band": "fair_midcycle",
            "summary": "",
        }
    pos = bisect_right(macro_dates, d) - 1
    if pos < 0:
        return {
            "regime_label": "unknown",
            "yield_curve_10y2y": None,
            "hy_oas_pct": None,
            "vix": None,
            "fed_funds": None,
            "spy_vs_200d_pct": None,
            "spy_stretch_band": "unknown",
            "summary": "",
        }
    return macro_map[macro_dates[pos]]


def find_regime_conditioned_analogs(
    db: Database,
    *,
    ticker: str,
    window_days: int = 60,
    min_chart_sim: float = 0.50,
    top_k: int = 12,
) -> dict[str, Any]:
    """Finds historical chart analogs for `ticker` and compares Raw Chart vs. Macro-Adjusted outcomes."""
    sym = ticker.strip().upper()
    win = max(15, min(120, int(window_days)))

    with db.connection() as conn:
        comp = conn.execute(
            "SELECT id, ticker, name, sector, industry FROM companies WHERE ticker = %s",
            (sym,),
        ).fetchone()
        if not comp:
            raise ValueError(f"Ticker '{sym}' not found in Security Master")

        bars = conn.execute(
            """
            SELECT ts::date AS d, close::float8 AS close, high::float8 AS high, low::float8 AS low
            FROM market_bars_1m
            WHERE company_id = %s AND close > 0
            ORDER BY ts ASC
            """,
            (comp["id"],),
        ).fetchall()
        macro_dates, macro_map = _load_macro_and_spy_map(conn)

    if len(bars) < win + 80:
        raise ValueError(f"Insufficient price history for {sym} ({len(bars)} bars; need >= {win + 80})")

    dates = [b["d"] for b in bars]
    closes = [float(b["close"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    n = len(closes)

    cur_window_raw = closes[n - win : n]
    cur_path = normalize_price_window(cur_window_raw)
    cur_date = dates[-1]
    cur_macro = _lookup_macro_on_or_before(cur_date, macro_dates, macro_map)

    # Current ticker technical context
    sma200_cur = sum(closes[-200:]) / 200.0 if n >= 200 else sum(closes) / n
    cur_ret_20d = round(((closes[-1] / closes[-21]) - 1.0) * 100.0, 2) if n > 21 else None
    cur_ret_60d = round(((closes[-1] / closes[-61]) - 1.0) * 100.0, 2) if n > 61 else None

    # Scan historical windows strictly non-overlapping with the current window (`end_idx <= n - win`)
    # and with at least 60 trading days of completed forward return prior to current window start when available.
    max_end = max(win, n - max(win, 60))
    all_candidates: list[dict[str, Any]] = []
    for end_idx in range(win, max_end):
        w_closes = closes[end_idx - win : end_idx]
        h_path = normalize_price_window(w_closes)
        c_sim = trajectory_similarity(cur_path, h_path)
        if c_sim < min_chart_sim:
            continue

        h_date = dates[end_idx - 1]
        h_macro = _lookup_macro_on_or_before(h_date, macro_dates, macro_map)
        m_sim = macro_context_similarity(cur_macro, h_macro)
        same_reg = h_macro["regime_label"] == cur_macro["regime_label"]
        joint = round(0.55 * c_sim + 0.45 * m_sim + (0.04 if same_reg else 0.0), 4)

        p0 = closes[end_idx - 1]
        fwd20 = round(((closes[end_idx + 19] / p0) - 1.0) * 100.0, 2) if end_idx + 19 < n else None
        fwd60 = round(((closes[end_idx + 59] / p0) - 1.0) * 100.0, 2) if end_idx + 59 < n else None
        fwd120 = round(((closes[end_idx + 119] / p0) - 1.0) * 100.0, 2) if end_idx + 119 < n else None
        dd_end = min(n, end_idx + 60)
        min_fwd_low = min(lows[end_idx:dd_end]) if dd_end > end_idx else p0
        max_dd_60 = round(((min_fwd_low / p0) - 1.0) * 100.0, 2)

        # Forward path (up to 60 trading days) for SVG fan chart overlay
        fwd_path = [
            round(((closes[k] / p0) - 1.0) * 100.0, 2)
            for k in range(end_idx - 1, min(n, end_idx + 60))
        ]

        all_candidates.append(
            {
                "_idx": end_idx,
                "match_date": str(h_date),
                "window_start": str(dates[end_idx - win]),
                "price_at_match": round(p0, 2),
                "chart_similarity": c_sim,
                "macro_similarity": m_sim,
                "joint_score": min(1.0, joint),
                "regime_label": h_macro["regime_label"],
                "spread_phase": h_macro.get("spread_phase", "calm"),
                "hy_oas_chg_20d": h_macro.get("hy_oas_chg_20d"),
                "capitulation_index": h_macro.get("capitulation_index"),
                "spy_stretch_band": h_macro["spy_stretch_band"],
                "hy_oas_pct": h_macro.get("hy_oas_pct"),
                "yield_curve_10y2y": h_macro.get("yield_curve_10y2y"),
                "vix": h_macro.get("vix"),
                "fed_funds": h_macro.get("fed_funds"),
                "spy_vs_200d_pct": h_macro.get("spy_vs_200d_pct"),
                "fwd_20d_pct": fwd20,
                "fwd_60d_pct": fwd60,
                "fwd_120d_pct": fwd120,
                "max_dd_60d_pct": max_dd_60,
                "fwd_path": fwd_path,
            }
        )

    gap = max(20, win // 2)
    raw_chart_episodes = decluster_candidates(all_candidates, score_key="chart_similarity", min_gap_indices=gap, top_k=20)
    apples_episodes = decluster_candidates(all_candidates, score_key="joint_score", min_gap_indices=gap, top_k=top_k)
    same_regime_pool = [c for c in all_candidates if c["regime_label"] == cur_macro["regime_label"]]
    same_regime_episodes = decluster_candidates(same_regime_pool, score_key="chart_similarity", min_gap_indices=gap, top_k=15)

    # Full declustered pool for Regime & S&P Stretch breakdown matrices
    matrix_pool = decluster_candidates(all_candidates, score_key="chart_similarity", min_gap_indices=gap, top_k=80)

    by_regime: dict[str, dict[str, Any]] = {}
    for reg in ("risk_on", "tightening", "recession_watch", "credit_stress"):
        sub = [e for e in matrix_pool if e["regime_label"] == reg]
        by_regime[reg] = summarize_forward_outcomes(sub)

    by_spy_band: dict[str, dict[str, Any]] = {}
    for band in ("cheap_pullback", "fair_midcycle", "expensive_stretched"):
        sub = [e for e in matrix_pool if e["spy_stretch_band"] == band]
        by_spy_band[band] = summarize_forward_outcomes(sub)

    raw_summary = summarize_forward_outcomes(raw_chart_episodes)
    apples_summary = summarize_forward_outcomes(apples_episodes)
    same_reg_summary = summarize_forward_outcomes(same_regime_episodes)

    # Compute Context Shift Delta (Apples-to-Apples minus Raw Chart Only at 60D)
    raw_60 = raw_summary["fwd_60d"]["median_pct"]
    app_60 = apples_summary["fwd_60d"]["median_pct"]
    raw_wr = raw_summary["fwd_60d"]["win_rate_pct"]
    app_wr = apples_summary["fwd_60d"]["win_rate_pct"]
    context_delta = {
        "fwd_60d_median_diff_pct": round(app_60 - raw_60, 2) if (raw_60 is not None and app_60 is not None) else None,
        "fwd_60d_win_rate_diff_pts": round(app_wr - raw_wr, 1) if (raw_wr is not None and app_wr is not None) else None,
    }

    # Build clean fan-chart forward cone (median, p25, p75 at every step 0..59)
    fan_cone: list[dict[str, float]] = []
    if apples_episodes:
        max_len = max(len(e["fwd_path"]) for e in apples_episodes)
        for step in range(max_len):
            pts = sorted(e["fwd_path"][step] for e in apples_episodes if step < len(e["fwd_path"]))
            if not pts:
                continue
            m = len(pts)
            fan_cone.append(
                {
                    "day": step,
                    "p25": pts[max(0, int(0.25 * (m - 1)))],
                    "median": pts[m // 2],
                    "p75": pts[min(m - 1, int(0.75 * (m - 1)))],
                }
            )

    # Strip internal `_idx` before returning JSON
    clean_top = []
    for e in apples_episodes:
        item = {k: v for k, v in e.items() if k != "_idx"}
        clean_top.append(item)

    return {
        "ticker": sym,
        "name": comp["name"],
        "sector": comp["sector"],
        "history_range": {"start": str(dates[0]), "end": str(cur_date), "bars": n},
        "window_days": win,
        "current_context": {
            "date": str(cur_date),
            "price": round(closes[-1], 2),
            "pct_vs_sma200": round(((closes[-1] / sma200_cur) - 1.0) * 100.0, 2) if sma200_cur > 0 else None,
            "ret_20d_pct": cur_ret_20d,
            "ret_60d_pct": cur_ret_60d,
            "regime_label": cur_macro["regime_label"],
            "spread_phase": cur_macro.get("spread_phase", "calm"),
            "hy_oas_chg_20d": cur_macro.get("hy_oas_chg_20d"),
            "hy_oas_off_peak": cur_macro.get("hy_oas_off_peak"),
            "capitulation_index": cur_macro.get("capitulation_index"),
            "spy_stretch_band": cur_macro["spy_stretch_band"],
            "hy_oas_pct": cur_macro.get("hy_oas_pct"),
            "yield_curve_10y2y": cur_macro.get("yield_curve_10y2y"),
            "vix": cur_macro.get("vix"),
            "fed_funds": cur_macro.get("fed_funds"),
            "spy_vs_200d_pct": cur_macro.get("spy_vs_200d_pct"),
            "macro_summary": cur_macro.get("summary") or "",
        },
        "comparison": {
            "raw_chart_only": raw_summary,
            "apples_to_apples": apples_summary,
            "strict_same_regime": same_reg_summary,
            "context_shift_delta": context_delta,
        },
        "by_macro_regime": by_regime,
        "by_spy_stretch": by_spy_band,
        "current_path": cur_path,
        "forward_fan_cone": fan_cone,
        "top_analogs": clean_top,
    }


def run_regime_conditioned_backtest(
    db: Database,
    *,
    universe_pack: str = "sp500",
    years: int = 10,
    signal_type: str = "trend_pullback",
    hold_days: int = 40,
    max_symbols: int = 120,
) -> dict[str, Any]:
    """Backtests a classic technical setup across 10-15Y sliced by Macro Regime & S&P Stretch.

    Signal presets:
      - `trend_pullback`: Price > 200D SMA, 20D pullback -4% to -15% (buying dips in uptrends)
      - `breakout_52w`:   Price within 3% of 252D high with positive 20D momentum > +4%
      - `oversold_bounce`: Price > 12% below 50D SMA & 10D drop <= -10% (mean reversion)
    """
    with db.connection() as conn:
        macro_dates, macro_map = _load_macro_and_spy_map(conn)

        if universe_pack and universe_pack != "all":
            comps = conn.execute(
                """
                SELECT c.id, c.ticker
                FROM companies c
                JOIN universe_pack_members upm ON upm.company_id = c.id
                WHERE upm.pack_code = %s AND c.is_active = TRUE AND NOT c.is_etf
                ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
                LIMIT %s
                """,
                (universe_pack, int(max_symbols)),
            ).fetchall()
        else:
            comps = conn.execute(
                """
                SELECT id, ticker FROM companies
                WHERE is_active = TRUE AND NOT is_etf AND COALESCE(sector, '') <> 'Crypto'
                ORDER BY COALESCE(adv_usd_20d, 0) DESC
                LIMIT %s
                """,
                (int(max_symbols),),
            ).fetchall()

        cids = [int(c["id"]) for c in comps]
        if not cids:
            return {"signal_type": signal_type, "trades_count": 0, "by_macro_regime": {}, "by_spy_stretch": {}}

        bars = conn.execute(
            """
            SELECT company_id, ts::date AS d, close::float8 AS close, high::float8 AS high
            FROM market_bars_1m
            WHERE company_id = ANY(%s)
              AND ts >= now() - (%s || ' years')::interval
              AND close > 0
            ORDER BY company_id, ts ASC
            """,
            (cids, int(years)),
        ).fetchall()

    by_cid: dict[int, list[tuple[date, float, float]]] = {}
    for b in bars:
        by_cid.setdefault(int(b["company_id"]), []).append((b["d"], float(b["close"]), float(b["high"])))

    trades: list[dict[str, Any]] = []
    hd = max(10, min(120, int(hold_days)))

    for cid, series in by_cid.items():
        m = len(series)
        if m < 260 + hd:
            continue
        closes = [x[1] for x in series]
        highs = [x[2] for x in series]
        last_entry_idx = -999

        for i in range(252, m - hd):
            if i - last_entry_idx < hd:
                continue
            px = closes[i]
            sma50 = sum(closes[i - 50 : i]) / 50.0
            sma200 = sum(closes[i - 200 : i]) / 200.0
            ret20 = (px / closes[i - 20]) - 1.0
            ret10 = (px / closes[i - 10]) - 1.0
            hi252 = max(highs[i - 252 : i])

            triggered = False
            if signal_type == "trend_pullback":
                triggered = px > sma200 and (-0.15 <= ret20 <= -0.04)
            elif signal_type == "breakout_52w":
                triggered = hi252 > 0 and (px / hi252) >= 0.97 and ret20 >= 0.04
            elif signal_type == "oversold_bounce":
                triggered = sma50 > 0 and (px / sma50) <= 0.88 and ret10 <= -0.10

            if not triggered:
                continue

            last_entry_idx = i
            fwd_ret = round(((closes[i + hd] / px) - 1.0) * 100.0, 2)
            m_ctx = _lookup_macro_on_or_before(series[i][0], macro_dates, macro_map)
            trades.append(
                {
                    "date": str(series[i][0]),
                    "regime_label": m_ctx["regime_label"],
                    "spy_stretch_band": m_ctx["spy_stretch_band"],
                    "fwd_ret_pct": fwd_ret,
                }
            )

    def _agg(subset: list[dict[str, Any]]) -> dict[str, Any]:
        if not subset:
            return {"trades": 0, "win_rate_pct": None, "mean_ret_pct": None, "median_ret_pct": None}
        rets = sorted(float(t["fwd_ret_pct"]) for t in subset)
        n_t = len(rets)
        wins = sum(1 for r in rets if r > 0)
        return {
            "trades": n_t,
            "win_rate_pct": round((wins / n_t) * 100.0, 1),
            "mean_ret_pct": round(sum(rets) / n_t, 2),
            "median_ret_pct": round(rets[n_t // 2], 2),
        }

    by_reg = {
        reg: _agg([t for t in trades if t["regime_label"] == reg])
        for reg in ("risk_on", "tightening", "recession_watch", "credit_stress")
    }
    by_band = {
        b: _agg([t for t in trades if t["spy_stretch_band"] == b])
        for b in ("cheap_pullback", "fair_midcycle", "expensive_stretched")
    }

    return {
        "signal_type": signal_type,
        "universe_pack": universe_pack,
        "years": years,
        "hold_days": hd,
        "symbols_scanned": len(by_cid),
        "overall": _agg(trades),
        "by_macro_regime": by_reg,
        "by_spy_stretch": by_band,
    }
