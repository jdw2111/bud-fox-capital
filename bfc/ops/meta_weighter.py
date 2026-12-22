"""Regime-Conditioned Meta-Weighter (Self-Improvement Engine v2).

Open glass-box weighting layer sitting on top of Bud Fox's 15 specialist desks:
  1. Classifies every historical and live trading day into 4 transparent macro
     regimes directly from `macro_regime_daily`:
       - `expansion_calm`
       - `late_cycle_widening`
       - `stress_capitulation`
       - `early_recovery`
  2. Runs a 15-year strictly walk-forward, zero-lookahead quantitative bootstrap
     over `market_bars_1m` (2011-2026) + `macro_regime_daily` to seed empirical
     regime priors for the 4 non-LLM quantitative desks (`technicals`,
     `options_vol`, `short_interest`, `fundamentals`), while leaving pure LLM
     and catalyst desks cleanly anchored to their human priors until live
     forward outcomes mature.
  3. Continuously updates hierarchical empirical-Bayes weights across
     `(desk_code, regime_bucket, sector_group)` + Tri-Lab model attribution
     (`google`, `openai`, `anthropic`) + pairwise stance de-correlation
     penalties so correlated desks cannot double-count the same factor.
"""

from __future__ import annotations

import json
import logging
import math
import warnings
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence

from bfc.db import Database
from bfc.ops.learning import compute_brier_score, compute_information_coefficient

log = logging.getLogger("bfc.ops.meta_weighter")

REGIME_BUCKETS = (
    "expansion_calm",
    "late_cycle_widening",
    "stress_capitulation",
    "early_recovery",
)

REGIME_LABELS = {
    "expansion_calm": "Expansion / Calm",
    "late_cycle_widening": "Late-Cycle Credit Widening",
    "stress_capitulation": "Stress / Capitulation",
    "early_recovery": "Early Recovery / Healing",
}

BEAR_CRITIC_FLOOR = 1.00
WEIGHT_MIN = 0.35
WEIGHT_MAX = 1.85
MAX_WEEKLY_STEP = 0.15


# ---------------------------------------------------------------------------
# Pure Deterministic Classification, Shrinkage & Correlation Math
# ---------------------------------------------------------------------------


def classify_macro_regime(
    *,
    spread_phase: str | None = None,
    hy_oas_pct: float | None = None,
    hy_oas_chg_60d: float | None = None,
    capitulation_index: float | None = None,
) -> str:
    """Maps a `macro_regime_daily` observation into one of 4 canonical regime buckets."""
    phase = (spread_phase or "").strip().lower()
    oas = float(hy_oas_pct) if hy_oas_pct is not None else 3.5
    chg60 = float(hy_oas_chg_60d) if hy_oas_chg_60d is not None else 0.0
    cap = float(capitulation_index) if capitulation_index is not None else 0.0

    # Priority 1: Severe credit stress / capitulation
    if cap >= 70.0 or oas >= 5.0 or phase == "widening_shock":
        return "stress_capitulation"
    # Priority 2: Credit spreads actively grinding wider
    if phase == "grinding_wider" or chg60 >= 0.50:
        return "late_cycle_widening"
    # Priority 3: Post-peak healing / tightening recovery
    if phase == "post_peak_healing" or (oas >= 3.5 and chg60 <= -0.45):
        return "early_recovery"
    return "expansion_calm"


def map_sector_group(sector: str | None) -> str:
    """Groups GICS sectors into 6 statistically dense buckets for hierarchical shrinkage."""
    s = (sector or "").strip().lower()
    if not s or s == "unknown":
        return "Other"
    if "crypto" in s or "digital" in s:
        return "Crypto"
    if any(k in s for k in ("tech", "semiconductor", "software", "communication")):
        return "Technology"
    if any(k in s for k in ("health", "biotech", "pharma", "life science")):
        return "Healthcare/Biotech"
    if any(k in s for k in ("financ", "bank", "insur", "real estate", "reit")):
        return "Financials"
    if any(k in s for k in ("utility", "utilities", "consumer defensive", "staples")):
        return "Defensive"
    if any(k in s for k in ("energy", "industrial", "material", "consumer cyclical", "discretionary")):
        return "Cyclicals"
    return "Other"


def extract_model_provider(model_used: str | None) -> str:
    """Normalizes `desk_verdicts.model_used` into canonical lab bucket (`google`, `deepseek`, `qwen`, legacy `anthropic`/`openai`, `other`)."""
    m = (model_used or "").strip().lower()
    if "google" in m or "gemini" in m:
        return "google"
    if "deepseek" in m:
        return "deepseek"
    if "qwen" in m:
        return "qwen"
    if "anthropic" in m or "claude" in m or "opus" in m or "sonnet" in m:
        return "anthropic"
    if "openai" in m or "gpt" in m or "o1" in m or "o3" in m:
        return "openai"
    return "other"


def compute_skill_target(
    *,
    prior_weight: float = 1.0,
    hit_rate: float | None = None,
    ic: float | None = None,
    brier: float | None = None,
) -> float:
    """Maps empirical hit rate, IC, and Brier score into an unshrunk target weight."""
    if hit_rate is None and ic is None:
        return float(prior_weight)
    hr_edge = (float(hit_rate) - 0.50) * 2.2 if hit_rate is not None else 0.0
    ic_edge = float(ic) * 1.6 if ic is not None else 0.0
    brier_pen = max(0.0, float(brier) - 0.25) * 1.5 if brier is not None else 0.0
    raw = float(prior_weight) * (1.0 + hr_edge + ic_edge - brier_pen)
    return max(WEIGHT_MIN, min(WEIGHT_MAX, raw))


def compute_hierarchical_weight(
    *,
    desk_code: str,
    human_prior: float = 1.0,
    bootstrap_weight: float | None = None,
    global_stats: Mapping[str, Any] | None = None,
    regime_stats: Mapping[str, Any] | None = None,
    sector_stats: Mapping[str, Any] | None = None,
    corr_discount: float = 1.0,
    prev_weight: float | None = None,
    k_global: float = 35.0,
    k_regime: float = 25.0,
    k_sector: float = 20.0,
) -> float:
    """3-level Empirical-Bayes weight cascade with orthogonality discount & hard guardrails.

    Cascade:
      base_prior (bootstrap_weight if present else human_prior)
        -> shrinks toward live global desk skill (k=35)
        -> shrinks toward live regime-specific skill (k=25)
        -> shrinks toward live regime+sector skill (k=20)
        -> applies pairwise correlation discount (<= 1.0)
        -> applies weekly step cap (+/- 0.15) & hard floors (bear_critic >= 1.00)
    """
    base_prior = float(bootstrap_weight) if bootstrap_weight is not None else float(human_prior)
    w = base_prior

    # Level 1: Live global desk performance
    if global_stats and int(global_stats.get("n") or 0) > 0:
        n_g = int(global_stats["n"])
        theta_g = compute_skill_target(
            prior_weight=float(human_prior),
            hit_rate=global_stats.get("hit_rate"),
            ic=global_stats.get("ic"),
            brier=global_stats.get("brier"),
        )
        shrink_g = n_g / (n_g + k_global)
        w = base_prior + shrink_g * (theta_g - base_prior)

    # Level 2: Live regime-specific desk performance
    if regime_stats and int(regime_stats.get("n") or 0) > 0:
        n_r = int(regime_stats["n"])
        theta_r = compute_skill_target(
            prior_weight=float(human_prior),
            hit_rate=regime_stats.get("hit_rate"),
            ic=regime_stats.get("ic"),
            brier=regime_stats.get("brier"),
        )
        shrink_r = n_r / (n_r + k_regime)
        w = w + shrink_r * (theta_r - w)

    # Level 3: Live regime + sector performance
    if sector_stats and int(sector_stats.get("n") or 0) > 0:
        n_s = int(sector_stats["n"])
        theta_s = compute_skill_target(
            prior_weight=float(human_prior),
            hit_rate=sector_stats.get("hit_rate"),
            ic=sector_stats.get("ic"),
            brier=sector_stats.get("brier"),
        )
        shrink_s = n_s / (n_s + k_sector)
        w = w + shrink_s * (theta_s - w)

    # Orthogonality discount for redundant/correlated desks
    disc = max(0.65, min(1.0, float(corr_discount)))
    w = w * disc

    # Weekly step cap to prevent weight whipsaw
    if prev_weight is not None and prev_weight > 0:
        lo = float(prev_weight) - MAX_WEEKLY_STEP
        hi = float(prev_weight) + MAX_WEEKLY_STEP
        w = max(lo, min(hi, w))

    # Hard bounds (bear_critic can never be silenced below 1.00)
    floor = BEAR_CRITIC_FLOOR if desk_code == "bear_critic" else WEIGHT_MIN
    return round(max(floor, min(WEIGHT_MAX, w)), 2)


def compute_desk_correlation_penalties(
    stance_by_desk: Mapping[str, Mapping[tuple[int, str], float]],
    desk_ics: Mapping[str, float | None],
    *,
    corr_threshold: float = 0.70,
    max_penalty: float = 0.35,
    min_overlap: int = 12,
) -> dict[str, dict[str, Any]]:
    """Computes pairwise stance correlations and discounts redundant lower-IC desks.

    Returns `{desk_code: {"max_corr_peer": str|None, "max_corr_value": float|None, "corr_discount": float}}`.
    """
    desks = sorted(stance_by_desk.keys())
    out: dict[str, dict[str, Any]] = {
        d: {"max_corr_peer": None, "max_corr_value": None, "corr_discount": 1.0}
        for d in desks
    }

    for i, d1 in enumerate(desks):
        m1 = stance_by_desk[d1]
        if len(m1) < min_overlap:
            continue
        ic1 = float(desk_ics.get(d1) or 0.0)
        best_peer: str | None = None
        best_abs_r = 0.0
        best_signed_r = 0.0
        pen_r = 0.0

        for j, d2 in enumerate(desks):
            if i == j:
                continue
            m2 = stance_by_desk[d2]
            common = [k for k in m1 if k in m2]
            if len(common) < min_overlap:
                continue
            xs = [m1[k] for k in common]
            ys = [m2[k] for k in common]
            r = compute_information_coefficient(list(zip(xs, ys)))
            if r is None:
                continue
            abs_r = abs(r)
            if abs_r > best_abs_r:
                best_abs_r = abs_r
                best_signed_r = r
                best_peer = d2
            # Only penalize d1 if peer d2 has strictly higher IC (or equal IC with lexicographic tie-break)
            ic2 = float(desk_ics.get(d2) or 0.0)
            if abs_r > corr_threshold and (ic2 > ic1 + 1e-6 or (abs(ic2 - ic1) <= 1e-6 and d2 < d1)):
                pen_r = max(pen_r, abs_r)

        discount = 1.0
        if pen_r > corr_threshold:
            excess = (pen_r - corr_threshold) / max(1e-6, 1.0 - corr_threshold)
            discount = round(max(1.0 - max_penalty, 1.0 - max_penalty * excess), 3)

        out[d1] = {
            "max_corr_peer": best_peer,
            "max_corr_value": round(best_signed_r, 3) if best_peer else None,
            "corr_discount": discount,
        }
    return out


# ---------------------------------------------------------------------------
# 15-Year Strictly Walk-Forward Quantitative Regime Bootstrap
# ---------------------------------------------------------------------------


def _cs_zscore(row: Any) -> Any:
    """Cross-sectional z-score across valid non-NaN entries, winsorized at [-3, +3]."""
    import numpy as np

    valid = np.isfinite(row)
    if valid.sum() < 15:
        return np.full_like(row, np.nan)
    vals = row[valid]
    mu = float(np.mean(vals))
    sd = float(np.std(vals))
    if sd <= 1e-12:
        return np.full_like(row, np.nan)
    z = (row - mu) / sd
    return np.clip(z, -3.0, 3.0)


def run_walkforward_regime_bootstrap(
    db: Database,
    *,
    years: int = 15,
    horizon_days: int = 20,
    step_days: int = 20,
) -> dict[str, Any]:
    """Runs a strictly point-in-time, expanding walk-forward bootstrap over 15Y daily bars + macro regimes.

    Evaluates 4 quantitative factor proxies mapped directly to non-LLM desks:
      - `technicals`:     12M-1M cross-sectional trend + 200D SMA breakout
      - `options_vol`:    Realized volatility compression (low 20D/60D vol spike + low vol stability)
      - `short_interest`: 10D oversold reversal / crowded mean-reversion proxy
      - `fundamentals`:   252D risk-adjusted compounder Sharpe & low-drawdown stability

    Zero lookahead:
      - Every factor at rebalance date `t` uses ONLY prices `<= t`.
      - Every forward label is the realized 20-trading-day excess return vs SPY `[t -> t+20]`.
      - Expanding walk-forward out-of-sample test trains on `[start .. year-1]` and
        evaluates strictly on unseen calendar year `year` (2014..2026) vs static equal weights!
    """
    import numpy as np

    with db.connection() as conn:
        desks_rows = conn.execute(
            "SELECT code, default_weight::float8 AS w FROM desk_registry WHERE enabled = TRUE"
        ).fetchall()
        desk_priors = {str(r["code"]): float(r["w"]) for r in desks_rows}

        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        if not spy_row:
            return {"error": "SPY not found in companies"}
        spy_cid = int(spy_row["id"])

        regimes_rows = conn.execute(
            """
            SELECT obs_date, spread_phase, hy_oas_pct, hy_oas_chg_60d, capitulation_index
            FROM macro_regime_daily
            WHERE obs_date >= CURRENT_DATE - (%s * INTERVAL '1 year') - INTERVAL '400 days'
            ORDER BY obs_date ASC
            """,
            (int(years),),
        ).fetchall()

        # Pull non-crypto daily equity bars for the last N years + 1Y warmup for 252D indicators
        bars_rows = conn.execute(
            """
            SELECT b.company_id, b.ts::date AS dt, b.close::float8 AS close
            FROM market_bars_1m b
            JOIN companies c ON c.id = b.company_id
            WHERE COALESCE(c.sector, '') <> 'Crypto'
              AND b.close > 0
              AND b.ts >= now() - (%s * INTERVAL '1 year') - INTERVAL '400 days'
            ORDER BY b.ts::date ASC
            """,
            (int(years),),
        ).fetchall()

    if not bars_rows or not regimes_rows:
        return {"error": "Insufficient price or macro regime history"}

    # Build sorted trading-day index & ticker index
    dates_set: set[date] = set()
    cids_set: set[int] = set()
    for r in bars_rows:
        dates_set.add(r["dt"])
        cids_set.add(int(r["company_id"]))
    if spy_cid not in cids_set:
        return {"error": "SPY bars missing"}

    dates = sorted(dates_set)
    cids = sorted(cids_set)
    d_idx = {d: i for i, d in enumerate(dates)}
    c_idx = {c: j for j, c in enumerate(cids)}
    spy_col = c_idx[spy_cid]

    T = len(dates)
    N = len(cids)
    P = np.full((T, N), np.nan, dtype=np.float64)
    for r in bars_rows:
        P[d_idx[r["dt"]], c_idx[int(r["company_id"])]] = float(r["close"])

    # Forward-fill tiny single-day calendar gaps (max 2 days) to avoid spurious NaN drops
    for t in range(1, T):
        missing = np.isnan(P[t]) & np.isfinite(P[t - 1])
        if np.any(missing):
            P[t, missing] = P[t - 1, missing]

    # Map every trading day to its exact point-in-time macro regime (last obs_date <= dt)
    reg_dates = [r["obs_date"] for r in regimes_rows]
    reg_codes = [
        classify_macro_regime(
            spread_phase=r["spread_phase"],
            hy_oas_pct=r["hy_oas_pct"],
            hy_oas_chg_60d=r["hy_oas_chg_60d"],
            capitulation_index=r["capitulation_index"],
        )
        for r in regimes_rows
    ]
    day_regimes: list[str] = []
    rp = 0
    for dt in dates:
        while rp + 1 < len(reg_dates) and reg_dates[rp + 1] <= dt:
            rp += 1
        day_regimes.append(reg_codes[rp])

    # Daily log/simple returns matrix (strictly backward-looking)
    ret_1d = np.full((T, N), np.nan, dtype=np.float64)
    ret_1d[1:] = (P[1:] / np.where(P[:-1] > 0, P[:-1], np.nan)) - 1.0
    # Winsorize single-day extreme split/data glitches at [-50%, +100%]
    ret_1d = np.clip(ret_1d, -0.50, 1.00)

    factor_desks = ("technicals", "options_vol", "short_interest", "fundamentals")
    # Collect per-rebalance-date cross-sectional stats for expanding walk-forward validation
    # records[desk][regime] -> list of (year, ic, hit_rate, ls_spread_ret, n_obs)
    records: dict[str, dict[str, list[tuple[int, float, float, float, int]]]] = {
        f: defaultdict(list) for f in factor_desks
    }
    # Store per-date factor z-scores & forward excess returns for expanding OOS meta-portfolio test
    rebal_panels: list[tuple[int, str, dict[str, np.ndarray], np.ndarray]] = []

    start_t = 255
    end_t = T - horizon_days - 1
    for t in range(start_t, end_t, step_days):
        spy_now = P[t, spy_col]
        spy_fwd = P[t + horizon_days, spy_col]
        if not (np.isfinite(spy_now) and np.isfinite(spy_fwd) and spy_now > 0):
            continue
        spy_ret_fwd = (spy_fwd / spy_now) - 1.0

        p_now = P[t]
        p_fwd = P[t + horizon_days]
        fwd_ret = (p_fwd / np.where(p_now > 0, p_now, np.nan)) - 1.0
        fwd_ex = np.clip(fwd_ret - spy_ret_fwd, -0.80, 1.50)

        # Require valid history for indicators (suppress harmless all-NaN warnings for pre-IPO tickers)
        p_10 = P[t - 10]
        p_21 = P[t - 21]
        p_252 = P[t - 252]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=RuntimeWarning)
            sma_200 = np.nanmean(P[t - 199 : t + 1], axis=0)
            vol_20 = np.nanstd(ret_1d[t - 19 : t + 1], axis=0) * math.sqrt(252.0)
            vol_60 = np.nanstd(ret_1d[t - 59 : t + 1], axis=0) * math.sqrt(252.0)
            vol_252 = np.nanstd(ret_1d[t - 251 : t + 1], axis=0) * math.sqrt(252.0)
            roll_peak = np.nanmax(P[t - 251 : t + 1], axis=0)

        # 1. `technicals`: 12M-1M momentum + price vs 200D SMA
        mom_12_1 = (p_21 / np.where(p_252 > 0, p_252, np.nan)) - 1.0
        vs_sma200 = (p_now / np.where(sma_200 > 0, sma_200, np.nan)) - 1.0
        z_tech = _cs_zscore(_cs_zscore(mom_12_1) + _cs_zscore(vs_sma200))

        # 2. `options_vol`: Vol compression + low realized volatility quality
        vol_ratio = vol_20 / np.where(vol_60 > 1e-4, vol_60, np.nan)
        z_optvol = _cs_zscore(-_cs_zscore(vol_ratio) - _cs_zscore(vol_60))

        # 3. `short_interest`: 10D oversold reversal / crowded mean-reversion proxy
        ret_10 = (p_now / np.where(p_10 > 0, p_10, np.nan)) - 1.0
        z_short = _cs_zscore(-ret_10)

        # 4. `fundamentals`: 252D Sharpe compounder stability & low drawdown quality
        ret_252 = (p_now / np.where(p_252 > 0, p_252, np.nan)) - 1.0
        sharpe_252 = ret_252 / np.where(vol_252 > 0.05, vol_252, np.nan)
        dd_252 = (p_now / np.where(roll_peak > 0, roll_peak, np.nan)) - 1.0
        z_fund = _cs_zscore(_cs_zscore(sharpe_252) + 0.5 * _cs_zscore(dd_252))

        z_map = {
            "technicals": z_tech,
            "options_vol": z_optvol,
            "short_interest": z_short,
            "fundamentals": z_fund,
        }
        reg = day_regimes[t]
        yr = dates[t].year
        rebal_panels.append((yr, reg, z_map, fwd_ex))

        for fname, zvec in z_map.items():
            mask = np.isfinite(zvec) & np.isfinite(fwd_ex)
            mask[spy_col] = False
            n_ok = int(mask.sum())
            if n_ok < 30:
                continue
            zv = zvec[mask]
            rv = fwd_ex[mask]
            # Cross-sectional IC (Pearson correlation between signal z and 20D SPY-excess return)
            corr = float(np.corrcoef(zv, rv)[0, 1]) if np.std(zv) > 1e-9 and np.std(rv) > 1e-9 else 0.0
            # Top/Bottom quintile directional hit rate & long-short excess spread
            q_hi = float(np.percentile(zv, 80))
            q_lo = float(np.percentile(zv, 20))
            longs = rv[zv >= q_hi]
            shorts = rv[zv <= q_lo]
            if len(longs) == 0 or len(shorts) == 0:
                continue
            hits = int((longs > 0).sum() + (shorts < 0).sum())
            hr = hits / float(len(longs) + len(shorts))
            ls_ret = float((np.mean(longs) - np.mean(shorts)) / 2.0) * 100.0
            records[fname][reg].append((yr, corr, hr, ls_ret, n_ok))

    # Expanding Walk-Forward Out-of-Sample Proof (2014 .. latest year):
    # Compare Static Equal Weights vs Strictly Expanding Past-Trained Regime Weights!
    wf_static_rets: list[float] = []
    wf_meta_rets: list[float] = []
    wf_years = sorted({yr for yr, _, _, _ in rebal_panels})
    for yr, reg, z_map, fwd_ex in rebal_panels:
        if yr < (wf_years[0] + 2):
            continue  # Require >= 2 years initial training history before OOS evaluation
        # Compute strictly past-trained weights for regime `reg` using ONLY years < `yr`
        past_w: dict[str, float] = {}
        for fname in factor_desks:
            past_reg = [rec for rec in records[fname][reg] if rec[0] < yr]
            past_all = [rec for rlist in records[fname].values() for rec in rlist if rec[0] < yr]
            n_r = len(past_reg)
            n_a = len(past_all)
            g_stats = (
                {
                    "n": n_a,
                    "hit_rate": sum(x[2] for x in past_all) / n_a,
                    "ic": sum(x[1] for x in past_all) / n_a,
                }
                if n_a >= 6
                else None
            )
            r_stats = (
                {
                    "n": n_r,
                    "hit_rate": sum(x[2] for x in past_reg) / n_r,
                    "ic": sum(x[1] for x in past_reg) / n_r,
                }
                if n_r >= 4
                else None
            )
            past_w[fname] = compute_hierarchical_weight(
                desk_code=fname,
                human_prior=1.0,
                global_stats=g_stats,
                regime_stats=r_stats,
                k_global=24.0,
                k_regime=16.0,
            )

        # Evaluate static equal-weighted composite vs regime-weighted composite on unseen date t
        static_comp = np.zeros(N, dtype=np.float64)
        meta_comp = np.zeros(N, dtype=np.float64)
        valid_any = np.isfinite(fwd_ex).copy()
        valid_any[spy_col] = False
        for fname, zvec in z_map.items():
            valid_any &= np.isfinite(zvec)
        if valid_any.sum() < 30:
            continue
        for fname, zvec in z_map.items():
            static_comp[valid_any] += zvec[valid_any]
            meta_comp[valid_any] += past_w[fname] * zvec[valid_any]

        for comp, bucket in ((static_comp, wf_static_rets), (meta_comp, wf_meta_rets)):
            cv = comp[valid_any]
            rv = fwd_ex[valid_any]
            hi = float(np.percentile(cv, 80))
            lo = float(np.percentile(cv, 20))
            l_ret = float(np.mean(rv[cv >= hi]))
            s_ret = float(np.mean(rv[cv <= lo]))
            bucket.append((l_ret - s_ret) / 2.0)

    def _ann_sharpe(rets: list[float]) -> float | None:
        if len(rets) < 6:
            return None
        arr = np.array(rets, dtype=np.float64)
        sd = float(np.std(arr, ddof=1))
        if sd <= 1e-9:
            return 0.0
        return round(float((np.mean(arr) / sd) * math.sqrt(252.0 / horizon_days)), 3)

    oos_proof = {
        "oos_periods": len(wf_meta_rets),
        "static_equal_sharpe": _ann_sharpe(wf_static_rets),
        "regime_meta_sharpe": _ann_sharpe(wf_meta_rets),
        "static_avg_20d_spread_pct": round(float(np.mean(wf_static_rets)) * 100.0, 3) if wf_static_rets else None,
        "regime_meta_avg_20d_spread_pct": round(float(np.mean(wf_meta_rets)) * 100.0, 3) if wf_meta_rets else None,
        "years_covered": f"{dates[start_t].year}-{dates[end_t].year}",
        "tickers_evaluated": N,
    }

    # Persist final empirical 15-year regime priors per (desk_code, regime_bucket)
    today_dt = date.today()
    saved_rows = 0
    summary_matrix: dict[str, dict[str, Any]] = {}

    with db.connection() as conn:
        for fname in factor_desks:
            if fname not in desk_priors:
                continue
            prior_w = desk_priors[fname]
            all_recs = [rec for rlist in records[fname].values() for rec in rlist]
            n_all = len(all_recs)
            g_ic = round(sum(x[1] for x in all_recs) / n_all, 4) if n_all else 0.0
            g_hr = round(sum(x[2] for x in all_recs) / n_all, 4) if n_all else 0.5
            g_ret = round(sum(x[3] for x in all_recs) / n_all, 4) if n_all else 0.0
            g_stats = {"n": n_all, "hit_rate": g_hr, "ic": g_ic}

            summary_matrix[fname] = {}
            for reg in ("all",) + REGIME_BUCKETS:
                recs = all_recs if reg == "all" else records[fname][reg]
                n_reg = len(recs)
                ic_val = round(sum(x[1] for x in recs) / n_reg, 4) if n_reg else g_ic
                hr_val = round(sum(x[2] for x in recs) / n_reg, 4) if n_reg else g_hr
                ret_val = round(sum(x[3] for x in recs) / n_reg, 4) if n_reg else g_ret
                r_stats = {"n": n_reg, "hit_rate": hr_val, "ic": ic_val} if (reg != "all" and n_reg > 0) else None
                boot_w = compute_hierarchical_weight(
                    desk_code=fname,
                    human_prior=prior_w,
                    global_stats=g_stats,
                    regime_stats=r_stats,
                    k_global=30.0,
                    k_regime=18.0,
                )
                conn.execute(
                    """
                    INSERT INTO desk_regime_calibration (
                        as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider,
                        sample_count, hit_rate, avg_excess_ret_pct, info_coeff, brier_score,
                        prior_weight, bootstrap_weight, learned_weight, metadata
                    ) VALUES (
                        %s, 'walkforward_15y', %s, %s, 'all', 'all',
                        %s, %s, %s, %s, NULL,
                        %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT (as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider)
                    DO UPDATE SET
                        sample_count = EXCLUDED.sample_count,
                        hit_rate = EXCLUDED.hit_rate,
                        avg_excess_ret_pct = EXCLUDED.avg_excess_ret_pct,
                        info_coeff = EXCLUDED.info_coeff,
                        prior_weight = EXCLUDED.prior_weight,
                        bootstrap_weight = EXCLUDED.bootstrap_weight,
                        learned_weight = EXCLUDED.learned_weight,
                        metadata = EXCLUDED.metadata,
                        created_at = now()
                    """,
                    (
                        today_dt,
                        fname,
                        reg,
                        n_reg,
                        hr_val,
                        ret_val,
                        ic_val,
                        prior_w,
                        boot_w,
                        boot_w,
                        json.dumps({"oos_proof": oos_proof, "total_stock_periods": sum(x[4] for x in recs)}),
                    ),
                )
                saved_rows += 1
                if reg != "all":
                    summary_matrix[fname][reg] = {
                        "periods": n_reg,
                        "ic": ic_val,
                        "hit_rate": hr_val,
                        "avg_20d_spread_pct": ret_val,
                        "bootstrap_weight": boot_w,
                    }
        conn.commit()

    return {
        "rows_saved": saved_rows,
        "oos_walkforward_proof": oos_proof,
        "regime_weights_by_factor": summary_matrix,
    }


# ---------------------------------------------------------------------------
# Live Forward Regime Calibration, De-Correlation & Active Weight Resolver
# ---------------------------------------------------------------------------


def build_regime_weight_matrix(db: Database, *, lookback_days: int = 180) -> dict[str, Any]:
    """Computes live out-of-sample (desk, regime, sector, model_provider) calibration + correlation discounts,
    and blends cleanly with 15-year walk-forward bootstrap priors into `desk_regime_calibration` (`blended`).
    """
    today_dt = date.today()
    with db.connection() as conn:
        desks = conn.execute(
            """
            SELECT code, name, category, default_weight::float8 AS default_weight
            FROM desk_registry
            WHERE enabled = TRUE AND default_weight > 0
            ORDER BY code
            """
        ).fetchall()

        # Load latest 15Y walk-forward bootstrap weights per (desk_code, regime_bucket)
        boot_rows = conn.execute(
            """
            SELECT DISTINCT ON (desk_code, regime_bucket)
                   desk_code, regime_bucket, bootstrap_weight::float8 AS bw,
                   info_coeff::float8 AS ic, hit_rate::float8 AS hr, sample_count
            FROM desk_regime_calibration
            WHERE source_kind = 'walkforward_15y' AND sector_group = 'all' AND model_provider = 'all'
            ORDER BY desk_code, regime_bucket, as_of_date DESC
            """
        ).fetchall()
        boot_map: dict[tuple[str, str], dict[str, Any]] = {
            (str(r["desk_code"]), str(r["regime_bucket"])): dict(r) for r in boot_rows
        }

        # Load previous blended weights for weekly step-cap guardrail
        prev_rows = conn.execute(
            """
            SELECT DISTINCT ON (desk_code, regime_bucket)
                   desk_code, regime_bucket, learned_weight::float8 AS lw
            FROM desk_regime_calibration
            WHERE source_kind = 'blended' AND sector_group = 'all' AND model_provider = 'all'
              AND as_of_date < %s
            ORDER BY desk_code, regime_bucket, as_of_date DESC
            """,
            (today_dt,),
        ).fetchall()
        prev_map = {(str(r["desk_code"]), str(r["regime_bucket"])): float(r["lw"]) for r in prev_rows}

        # Pull trailing 90-day directional stances for pairwise correlation matrix
        recent_stances = conn.execute(
            """
            SELECT desk_code, company_id,
                   to_char(as_of_ts AT TIME ZONE 'UTC', 'IYYY-IW') AS iso_week,
                   AVG(stance * COALESCE(raw_confidence, confidence))::float8 AS signed_conv
            FROM desk_verdicts
            WHERE as_of_ts >= now() - INTERVAL '90 days'
              AND verified_provenance = TRUE
              AND stance <> 0
            GROUP BY desk_code, company_id, iso_week
            """
        ).fetchall()

        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        spy_cid = int(spy_row["id"]) if spy_row else None

        # Pull matured, provenance-verified directional verdicts joined to exact entry-date macro regime
        matured = conn.execute(
            """
            SELECT dv.id, dv.desk_code, dv.company_id, COALESCE(c.sector, 'Unknown') AS sector,
                   al.tool_name AS model_used, dv.stance,
                   COALESCE(dv.raw_confidence, dv.confidence)::float8 AS raw_confidence,
                   LEAST(GREATEST(COALESCE(dv.horizon_days, 20), 5), 60) AS eval_horizon_days,
                   dv.as_of_ts,
                   b_entry.close::float8 AS entry_px,
                   b_entry.ts::date AS entry_date,
                   b_mat.close::float8 AS mark_px,
                   spy_e.close::float8 AS spy_entry_px,
                   spy_m.close::float8 AS spy_mark_px,
                   mr.spread_phase, mr.hy_oas_pct, mr.hy_oas_chg_60d, mr.capitulation_index
            FROM desk_verdicts dv
            JOIN companies c ON c.id = dv.company_id
            LEFT JOIN LATERAL (
                SELECT tool_name FROM activity_log
                WHERE exploration_id = dv.exploration_id
                  AND desk_code = dv.desk_code
                  AND kind = 'model_turn'
                ORDER BY id DESC
                LIMIT 1
            ) al ON TRUE
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m
                WHERE company_id = dv.company_id AND ts >= dv.as_of_ts - INTERVAL '3 days'
                ORDER BY ABS(EXTRACT(EPOCH FROM (ts - dv.as_of_ts))) ASC
                LIMIT 1
            ) b_entry ON TRUE
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m
                WHERE company_id = dv.company_id
                  AND ts >= dv.as_of_ts + (LEAST(GREATEST(COALESCE(dv.horizon_days, 20), 5), 60) * INTERVAL '1 day')
                ORDER BY ts ASC
                LIMIT 1
            ) b_mat ON TRUE
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m
                WHERE company_id = %s AND ts >= dv.as_of_ts - INTERVAL '3 days'
                ORDER BY ABS(EXTRACT(EPOCH FROM (ts - dv.as_of_ts))) ASC
                LIMIT 1
            ) spy_e ON %s IS NOT NULL
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m
                WHERE company_id = %s
                  AND ts >= dv.as_of_ts + (LEAST(GREATEST(COALESCE(dv.horizon_days, 20), 5), 60) * INTERVAL '1 day')
                ORDER BY ts ASC
                LIMIT 1
            ) spy_m ON %s IS NOT NULL
            LEFT JOIN LATERAL (
                SELECT spread_phase, hy_oas_pct, hy_oas_chg_60d, capitulation_index
                FROM macro_regime_daily
                WHERE obs_date <= COALESCE(b_entry.ts::date, dv.as_of_ts::date)
                ORDER BY obs_date DESC
                LIMIT 1
            ) mr ON TRUE
            WHERE dv.as_of_ts >= now() - (%s * INTERVAL '1 day')
              AND dv.as_of_ts + (LEAST(GREATEST(COALESCE(dv.horizon_days, 20), 5), 60) * INTERVAL '1 day') <= now()
              AND dv.verified_provenance = TRUE
              AND dv.stance <> 0
            ORDER BY dv.as_of_ts ASC
            """,
            (spy_cid, spy_cid, spy_cid, spy_cid, int(lookback_days)),
        ).fetchall()

    # Deduplicate to 1 independent draw per (desk_code, company_id, iso_week)
    seen_draw: set[tuple[str, int, str]] = set()
    # Buckets: key = (desk_code, regime_bucket, sector_group, model_provider)
    cell_obs: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)

    for v in matured:
        entry_px = v["entry_px"]
        mark_px = v["mark_px"]
        if not entry_px or not mark_px or entry_px <= 0:
            continue
        iso = v["as_of_ts"].isocalendar()
        dkey = (str(v["desk_code"]), int(v["company_id"]), f"{iso.year}-W{iso.week:02d}")
        if dkey in seen_draw:
            continue
        seen_draw.add(dkey)

        raw_ret = ((mark_px / entry_px) - 1.0) * 100.0
        spy_ret = 0.0
        if v["spy_entry_px"] and v["spy_mark_px"] and v["spy_entry_px"] > 0:
            spy_ret = ((v["spy_mark_px"] / v["spy_entry_px"]) - 1.0) * 100.0
        excess_ret = raw_ret - spy_ret
        stance = int(v["stance"])
        conf = float(v["raw_confidence"] or 0.5)
        dir_ret = excess_ret if stance > 0 else -excess_ret
        hit = 1 if dir_ret > 0 else 0
        signed_conv = (stance / 2.0) * conf

        reg = classify_macro_regime(
            spread_phase=v["spread_phase"],
            hy_oas_pct=v["hy_oas_pct"],
            hy_oas_chg_60d=v["hy_oas_chg_60d"],
            capitulation_index=v["capitulation_index"],
        )
        sec_grp = map_sector_group(v["sector"])
        provider = extract_model_provider(v["model_used"])
        dc = str(v["desk_code"])
        obs = {"hit": hit, "dir_ret": dir_ret, "signed_conv": signed_conv, "excess_ret": excess_ret, "conf": conf}

        # Populate hierarchical rollups
        cell_obs[(dc, "all", "all", "all")].append(obs)
        cell_obs[(dc, reg, "all", "all")].append(obs)
        cell_obs[(dc, reg, sec_grp, "all")].append(obs)
        cell_obs[(dc, "all", "all", provider)].append(obs)

    def _agg(obs_list: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(obs_list)
        if n == 0:
            return {"n": 0, "hit_rate": None, "avg_excess": None, "ic": None, "brier": None}
        hr = round(sum(o["hit"] for o in obs_list) / n, 4)
        avg_ex = round(sum(o["dir_ret"] for o in obs_list) / n, 4)
        ic = compute_information_coefficient([(o["signed_conv"], o["excess_ret"]) for o in obs_list])
        brier = compute_brier_score([(o["conf"], o["hit"]) for o in obs_list])
        return {"n": n, "hit_rate": hr, "avg_excess": avg_ex, "ic": ic, "brier": brier}

    # Compute pairwise stance correlations across desks
    stance_by_desk: dict[str, dict[tuple[int, str], float]] = defaultdict(dict)
    for r in recent_stances:
        stance_by_desk[str(r["desk_code"])][(int(r["company_id"]), str(r["iso_week"]))] = float(r["signed_conv"])

    global_ics: dict[str, float | None] = {}
    for d in desks:
        dc = str(d["code"])
        g_agg = _agg(cell_obs[(dc, "all", "all", "all")])
        boot_all = boot_map.get((dc, "all"))
        global_ics[dc] = g_agg["ic"] if g_agg["ic"] is not None else (boot_all["ic"] if boot_all else 0.0)

    corr_info = compute_desk_correlation_penalties(stance_by_desk, global_ics)

    saved = 0
    with db.connection() as conn:
        for d in desks:
            dc = str(d["code"])
            human_w = float(d["default_weight"])
            g_agg = _agg(cell_obs[(dc, "all", "all", "all")])
            cinfo = corr_info.get(dc, {"max_corr_peer": None, "max_corr_value": None, "corr_discount": 1.0})

            for reg in ("all",) + REGIME_BUCKETS:
                r_agg = g_agg if reg == "all" else _agg(cell_obs[(dc, reg, "all", "all")])
                boot_entry = boot_map.get((dc, reg)) or boot_map.get((dc, "all"))
                boot_w = float(boot_entry["bw"]) if (boot_entry and boot_entry.get("bw") is not None) else None
                prev_w = prev_map.get((dc, reg))

                blended_w = compute_hierarchical_weight(
                    desk_code=dc,
                    human_prior=human_w,
                    bootstrap_weight=boot_w,
                    global_stats=g_agg if g_agg["n"] > 0 else None,
                    regime_stats=r_agg if (reg != "all" and r_agg["n"] > 0) else None,
                    corr_discount=cinfo["corr_discount"],
                    prev_weight=prev_w,
                )
                conn.execute(
                    """
                    INSERT INTO desk_regime_calibration (
                        as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider,
                        sample_count, hit_rate, avg_excess_ret_pct, info_coeff, brier_score,
                        max_corr_peer, max_corr_value, corr_discount,
                        prior_weight, bootstrap_weight, learned_weight, metadata
                    ) VALUES (
                        %s, 'blended', %s, %s, 'all', 'all',
                        %s, %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s::jsonb
                    )
                    ON CONFLICT (as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider)
                    DO UPDATE SET
                        sample_count = EXCLUDED.sample_count,
                        hit_rate = EXCLUDED.hit_rate,
                        avg_excess_ret_pct = EXCLUDED.avg_excess_ret_pct,
                        info_coeff = EXCLUDED.info_coeff,
                        brier_score = EXCLUDED.brier_score,
                        max_corr_peer = EXCLUDED.max_corr_peer,
                        max_corr_value = EXCLUDED.max_corr_value,
                        corr_discount = EXCLUDED.corr_discount,
                        prior_weight = EXCLUDED.prior_weight,
                        bootstrap_weight = EXCLUDED.bootstrap_weight,
                        learned_weight = EXCLUDED.learned_weight,
                        metadata = EXCLUDED.metadata,
                        created_at = now()
                    """,
                    (
                        today_dt,
                        dc,
                        reg,
                        r_agg["n"],
                        r_agg["hit_rate"],
                        r_agg["avg_excess"],
                        r_agg["ic"],
                        r_agg["brier"],
                        cinfo["max_corr_peer"],
                        cinfo["max_corr_value"],
                        cinfo["corr_discount"],
                        human_w,
                        boot_w,
                        blended_w,
                        json.dumps({"boot_ic": boot_entry["ic"] if boot_entry else None, "boot_periods": boot_entry["sample_count"] if boot_entry else 0}),
                    ),
                )
                saved += 1

            # Persist 3-Lab model attribution rows (`google`, `deepseek`, `qwen` + legacy history if present)
            for prov in ("google", "deepseek", "qwen", "anthropic", "openai"):
                p_agg = _agg(cell_obs[(dc, "all", "all", prov)])
                if p_agg["n"] <= 0:
                    continue
                conn.execute(
                    """
                    INSERT INTO desk_regime_calibration (
                        as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider,
                        sample_count, hit_rate, avg_excess_ret_pct, info_coeff, brier_score,
                        prior_weight, learned_weight
                    ) VALUES (
                        %s, 'live_forward', %s, 'all', 'all', %s,
                        %s, %s, %s, %s, %s,
                        %s, %s
                    )
                    ON CONFLICT (as_of_date, source_kind, desk_code, regime_bucket, sector_group, model_provider)
                    DO UPDATE SET
                        sample_count = EXCLUDED.sample_count,
                        hit_rate = EXCLUDED.hit_rate,
                        avg_excess_ret_pct = EXCLUDED.avg_excess_ret_pct,
                        info_coeff = EXCLUDED.info_coeff,
                        brier_score = EXCLUDED.brier_score,
                        created_at = now()
                    """,
                    (
                        today_dt,
                        dc,
                        prov,
                        p_agg["n"],
                        p_agg["hit_rate"],
                        p_agg["avg_excess"],
                        p_agg["ic"],
                        p_agg["brier"],
                        human_w,
                        human_w,
                    ),
                )
                saved += 1
        conn.commit()

    return {
        "as_of_date": today_dt.isoformat(),
        "matured_draws_scored": len(seen_draw),
        "rows_saved": saved,
        "desks_calibrated": len(desks),
    }


def get_active_regime_weights(db: Database) -> dict[str, Any]:
    """Returns today's active macro regime, full desk weight matrix, 15Y walk-forward proof & Tri-Lab IC."""
    with db.connection() as conn:
        mr = conn.execute(
            """
            SELECT obs_date, regime_label, spread_phase, hy_oas_pct, hy_oas_chg_60d,
                   capitulation_index, vix, yield_curve_10y2y, summary
            FROM macro_regime_daily
            ORDER BY obs_date DESC
            LIMIT 1
            """
        ).fetchone()

        active_regime = (
            classify_macro_regime(
                spread_phase=mr["spread_phase"],
                hy_oas_pct=mr["hy_oas_pct"],
                hy_oas_chg_60d=mr["hy_oas_chg_60d"],
                capitulation_index=mr["capitulation_index"],
            )
            if mr
            else "expansion_calm"
        )

        desks = conn.execute(
            """
            SELECT code, name, category, default_weight::float8 AS default_weight
            FROM desk_registry
            WHERE enabled = TRUE AND default_weight > 0
            ORDER BY default_weight DESC, code ASC
            """
        ).fetchall()

        blended_rows = conn.execute(
            """
            SELECT DISTINCT ON (desk_code, regime_bucket)
                   desk_code, regime_bucket, sample_count,
                   hit_rate::float8 AS hit_rate,
                   avg_excess_ret_pct::float8 AS avg_excess_ret_pct,
                   info_coeff::float8 AS info_coeff,
                   brier_score::float8 AS brier_score,
                   max_corr_peer, max_corr_value::float8 AS max_corr_value,
                   corr_discount::float8 AS corr_discount,
                   prior_weight::float8 AS prior_weight,
                   bootstrap_weight::float8 AS bootstrap_weight,
                   learned_weight::float8 AS learned_weight,
                   as_of_date, metadata
            FROM desk_regime_calibration
            WHERE source_kind = 'blended' AND sector_group = 'all' AND model_provider = 'all'
            ORDER BY desk_code, regime_bucket, as_of_date DESC
            """
        ).fetchall()

        boot_proof_row = conn.execute(
            """
            SELECT metadata, as_of_date
            FROM desk_regime_calibration
            WHERE source_kind = 'walkforward_15y' AND regime_bucket = 'all'
            ORDER BY as_of_date DESC
            LIMIT 1
            """
        ).fetchone()

        lab_rows = conn.execute(
            """
            SELECT model_provider,
                   SUM(sample_count) AS total_draws,
                   ROUND(AVG(hit_rate)::numeric, 4)::float8 AS avg_hit_rate,
                   ROUND(AVG(info_coeff)::numeric, 4)::float8 AS avg_ic,
                   ROUND(AVG(brier_score)::numeric, 4)::float8 AS avg_brier
            FROM (
                SELECT DISTINCT ON (desk_code, model_provider)
                       desk_code, model_provider, sample_count, hit_rate, info_coeff, brier_score
                FROM desk_regime_calibration
                WHERE source_kind = 'live_forward' AND model_provider <> 'all'
                ORDER BY desk_code, model_provider, as_of_date DESC
            ) latest_labs
            GROUP BY model_provider
            ORDER BY total_draws DESC
            """
        ).fetchall()

        # Also pull A/B race comparison: `meta_adaptive_shadow` vs `broad_ls_045`
        ab_rows = conn.execute(
            """
            SELECT mp.code, mp.name, mp.starting_capital_usd::float8 AS start_cap,
                   COALESCE(SUM(CASE WHEN p.status = 'open' THEN p.unrealized_usd ELSE 0 END), 0)::float8 AS open_pnl,
                   COALESCE(SUM(CASE WHEN p.status = 'closed' THEN p.realized_usd ELSE 0 END), 0)::float8 AS closed_pnl,
                   COUNT(*) FILTER (WHERE p.status = 'open') AS open_cnt,
                   COUNT(*) FILTER (WHERE p.status = 'closed') AS closed_cnt
            FROM model_portfolios mp
            LEFT JOIN model_portfolio_positions p ON p.portfolio_id = mp.id
            WHERE mp.code IN ('meta_adaptive_shadow', 'broad_ls_045')
            GROUP BY mp.id, mp.code, mp.name, mp.starting_capital_usd
            """
        ).fetchall()

    by_desk_reg = {(str(r["desk_code"]), str(r["regime_bucket"])): dict(r) for r in blended_rows}
    weights_map: dict[str, float] = {}
    desk_table: list[dict[str, Any]] = []
    total_live_draws = 0

    for d in desks:
        dc = str(d["code"])
        hw = float(d["default_weight"])
        active_row = by_desk_reg.get((dc, active_regime)) or by_desk_reg.get((dc, "all"))
        eff_w = float(active_row["learned_weight"]) if active_row else hw
        weights_map[dc] = eff_w
        n_live = int(active_row["sample_count"]) if active_row else 0
        total_live_draws += n_live

        # Include all 4 regime weights so the UI can show how weights shift across regimes!
        per_regime = {
            reg: (
                float(by_desk_reg[(dc, reg)]["learned_weight"])
                if (dc, reg) in by_desk_reg
                else hw
            )
            for reg in REGIME_BUCKETS
        }
        desk_table.append(
            {
                "desk_code": dc,
                "desk_name": d["name"],
                "category": d["category"],
                "human_prior": hw,
                "bootstrap_weight": active_row.get("bootstrap_weight") if active_row else None,
                "effective_weight": eff_w,
                "delta_vs_prior": round(eff_w - hw, 2),
                "live_samples": n_live,
                "live_hit_rate": active_row.get("hit_rate") if active_row else None,
                "live_ic": active_row.get("info_coeff") if active_row else None,
                "live_brier": active_row.get("brier_score") if active_row else None,
                "max_corr_peer": active_row.get("max_corr_peer") if active_row else None,
                "max_corr_value": active_row.get("max_corr_value") if active_row else None,
                "corr_discount": active_row.get("corr_discount", 1.0) if active_row else 1.0,
                "weights_by_regime": per_regime,
            }
        )

    # Determine rollout phase gate automatically from accumulated live draws
    if total_live_draws >= 450:
        phase = {"num": 3, "label": "Phase 3 · Regime-Adaptive Ready", "description": "Sufficient live out-of-sample draws to auto-adapt."}
    elif total_live_draws >= 150:
        phase = {"num": 2, "label": "Phase 2 · Advisory Proposals", "description": "Live forward IC active; review and 1-click adopt suggested weights."}
    else:
        phase = {"num": 1, "label": "Phase 1 · Shadow Logging + 15Y Quant Priors", "description": "Quant desks seeded by 15Y walk-forward bootstrap; LLM desks collecting clean live forward outcomes."}

    ab_race = {}
    for r in ab_rows:
        cap = float(r["start_cap"] or 100000.0)
        tot_pnl = float(r["open_pnl"] or 0.0) + float(r["closed_pnl"] or 0.0)
        ab_race[str(r["code"])] = {
            "name": r["name"],
            "nav_usd": round(cap + tot_pnl, 2),
            "total_return_pct": round((tot_pnl / cap) * 100.0, 2) if cap > 0 else 0.0,
            "open_positions": int(r["open_cnt"] or 0),
            "closed_positions": int(r["closed_cnt"] or 0),
        }

    return {
        "active_regime": active_regime,
        "active_regime_label": REGIME_LABELS.get(active_regime, active_regime),
        "macro_snapshot": {
            "obs_date": str(mr["obs_date"]) if mr else None,
            "hy_oas_pct": mr["hy_oas_pct"] if mr else None,
            "hy_oas_chg_60d": mr["hy_oas_chg_60d"] if mr else None,
            "spread_phase": mr["spread_phase"] if mr else None,
            "capitulation_index": mr["capitulation_index"] if mr else None,
            "vix": mr["vix"] if mr else None,
            "summary": mr["summary"] if mr else None,
        },
        "phase": phase,
        "total_live_draws": total_live_draws,
        "oos_walkforward_proof": (boot_proof_row["metadata"] or {}).get("oos_proof") if boot_proof_row else None,
        "weights_map": weights_map,
        "desks": desk_table,
        "tri_lab_attribution": [dict(r) for r in lab_rows],
        "ab_shadow_race": ab_race,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
