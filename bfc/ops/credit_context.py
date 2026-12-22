"""Credit Spread Velocity/Path, Company Refi-Risk Profiling & Anti-Capitulation Engine.

Directly addresses three institutional failure modes of naive AI trading models:
  1. Static credit-spread level blindness: separates 500 bps *widening shock*
     from 500 bps *post-peak healing* using 20D/60D spread velocity & 1Y peak drawdown.
  2. Uniform macro impact fallacy: scores every company's idiosyncratic refinancing
     and balance-sheet vulnerability (net cash vs. levered maturity/burn risk).
  3. "Max bearish at the bottom" trap: computes a 0-100 Capitulation Index and
     contrarian exhaustion warnings to throttle reckless short-chasing at washouts.
"""

from __future__ import annotations

import logging
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ops.credit_context")


# ---------------------------------------------------------------------------
# Pure Deterministic Credit Velocity, Capitulation & Refi-Risk Models
# ---------------------------------------------------------------------------


def classify_spread_phase(
    *,
    hy_oas: float | None,
    chg_20d: float | None,
    chg_60d: float | None,
    peak_1y: float | None,
) -> tuple[str, float | None]:
    """Classifies credit-spread path into calm / widening_shock / grinding_wider / post_peak_healing.

    Returns (spread_phase, off_peak_1y) where off_peak_1y = hy_oas - peak_1y (<= 0).
    """
    if hy_oas is None:
        return "calm", None

    oas = float(hy_oas)
    d20 = float(chg_20d) if chg_20d is not None else 0.0
    d60 = float(chg_60d) if chg_60d is not None else 0.0
    pk = float(peak_1y) if peak_1y is not None else oas
    off_peak = round(oas - pk, 4)

    # 1. Acute Widening Shock (rapid blowout = forced liquidation / panic)
    if d20 >= 0.65 or (oas >= 4.75 and d20 >= 0.35):
        return "widening_shock", off_peak

    # 2. Post-Peak Healing (spreads still elevated OR recently stressed, now compressing off peak)
    if pk >= 4.75 and off_peak <= -0.45 and d20 <= 0.15:
        return "post_peak_healing", off_peak

    # 3. Grinding Wider (chronic multi-month credit deterioration)
    if (d60 >= 0.55 and oas >= 3.85) or (oas >= 5.25 and d20 >= -0.15):
        return "grinding_wider", off_peak

    return "calm", off_peak


def compute_capitulation_index(
    *,
    hy_oas: float | None,
    off_peak_1y: float | None,
    vix: float | None,
    spy_vs_200d_pct: float | None,
    spread_phase: str = "calm",
    bearish_desk_pct: float | None = None,
) -> float:
    """Computes a 0-100 Market Capitulation / Bottom-Exhaustion Risk Index.

    Higher values (>= 65) signal that fear, spreads, vol, and oversold breadth are
    already at extremes — warning against chasing fresh shorts at washout bottoms.
    """
    score = 0.0

    # 1. Elevated HY OAS level (max 28 pts)
    if hy_oas is not None:
        if hy_oas >= 7.0:
            score += 28.0
        elif hy_oas >= 5.5:
            score += 20.0 + ((hy_oas - 5.5) / 1.5) * 8.0
        elif hy_oas >= 4.2:
            score += ((hy_oas - 4.2) / 1.3) * 18.0

    # 2. VIX fear spike (max 26 pts)
    if vix is not None:
        if vix >= 40.0:
            score += 26.0
        elif vix >= 28.0:
            score += 15.0 + ((vix - 28.0) / 12.0) * 11.0
        elif vix >= 20.0:
            score += ((vix - 20.0) / 8.0) * 13.0

    # 3. S&P 500 washout below 200D SMA (max 26 pts)
    if spy_vs_200d_pct is not None and spy_vs_200d_pct < 0:
        dd = abs(float(spy_vs_200d_pct))
        if dd >= 16.0:
            score += 26.0
        elif dd >= 8.0:
            score += 14.0 + ((dd - 8.0) / 8.0) * 12.0
        elif dd >= 3.0:
            score += ((dd - 3.0) / 5.0) * 12.0

    # 4. Post-peak credit healing bonus (spreads already turned = peak panic passed! max 12 pts)
    if spread_phase == "post_peak_healing":
        score += 12.0
    elif off_peak_1y is not None and off_peak_1y <= -0.35 and (hy_oas or 0) >= 4.5:
        score += 7.0

    # 5. Optional unanimous cross-desk bearishness crowding (max 15 pts)
    if bearish_desk_pct is not None and bearish_desk_pct >= 65.0:
        score += min(15.0, ((bearish_desk_pct - 65.0) / 25.0) * 15.0)

    return round(max(0.0, min(100.0, score)), 1)


def compute_company_refi_profile(
    *,
    cash_usd: float | None,
    total_debt_usd: float | None,
    ttm_opinc_usd: float | None,
    ttm_fcf_usd: float | None,
    has_active_shelf_or_atm: bool = False,
    is_clinical_stage: bool = False,
) -> dict[str, Any]:
    """Computes idiosyncratic refinancing & credit-spread vulnerability (0-100) from XBRL GAAP data."""
    if (
        cash_usd is None
        and total_debt_usd is None
        and ttm_opinc_usd is None
        and ttm_fcf_usd is None
    ):
        return {
            "cash_usd": None,
            "total_debt_usd": None,
            "net_debt_usd": None,
            "ttm_opinc_usd": None,
            "ttm_fcf_usd": None,
            "cash_to_debt_ratio": None,
            "net_debt_to_opinc": None,
            "fcf_to_debt_ratio": None,
            "has_active_shelf_or_atm": bool(has_active_shelf_or_atm),
            "refi_risk_score": None,
            "refi_tier": "unknown",
            "credit_spread_note": (
                "Insufficient GAAP balance-sheet/FCF filings to classify refinancing risk; "
                "do not assume net-cash safety without verified balance-sheet figures."
            ),
        }

    cash = float(cash_usd) if cash_usd is not None else 0.0
    debt = float(total_debt_usd) if total_debt_usd is not None else 0.0
    net_debt = debt - cash
    opinc = float(ttm_opinc_usd) if ttm_opinc_usd is not None else None
    fcf = float(ttm_fcf_usd) if ttm_fcf_usd is not None else None

    cash_to_debt = round(cash / debt, 3) if debt > 1_000_000 else (99.0 if cash > 0 else None)
    net_debt_to_opinc = (
        round(net_debt / opinc, 2)
        if (opinc is not None and opinc > 1_000_000)
        else (None if net_debt <= 0 else 12.0)
    )
    fcf_to_debt = round(fcf / debt, 3) if (fcf is not None and debt > 1_000_000) else None

    score = 22.0  # neutral baseline

    # Net cash fortress vs. leveraged balance sheet
    if net_debt <= 0 and (fcf is None or fcf >= 0):
        score -= 14.0
    elif debt > 0:
        if cash_to_debt is not None and cash_to_debt < 0.20:
            score += 16.0
        elif cash_to_debt is not None and cash_to_debt < 0.50:
            score += 8.0

        if net_debt_to_opinc is not None:
            if net_debt_to_opinc >= 6.0:
                score += 24.0
            elif net_debt_to_opinc >= 3.5:
                score += 14.0
            elif net_debt_to_opinc <= 1.0:
                score -= 6.0

        if fcf_to_debt is not None:
            if fcf_to_debt < 0:
                score += 18.0
            elif fcf_to_debt < 0.08:
                score += 10.0
            elif fcf_to_debt >= 0.25:
                score -= 8.0

    # Negative FCF / cash burn + active shelf/ATM dilution exposure
    if fcf is not None and fcf < 0:
        runway_yrs = (cash / abs(fcf)) if abs(fcf) > 1_000_000 else 5.0
        if runway_yrs < 1.25:
            score += 26.0
        elif runway_yrs < 2.25:
            score += 14.0
    if has_active_shelf_or_atm:
        score += 12.0
    if is_clinical_stage and (fcf is None or fcf < 0):
        score += 8.0

    score = round(max(0.0, min(100.0, score)), 1)

    if score <= 22.0:
        tier = "fortress_net_cash"
        note = (
            "Fortress net-cash / strong FCF coverage — wide HY credit spreads have minimal direct "
            "refinancing impact and may create opportunistic buyback/M&A advantages."
        )
    elif score <= 48.0:
        tier = "manageable"
        note = (
            "Manageable leverage & liquidity — moderate sensitivity to credit spread widening; "
            "monitor maturity cadence rather than assuming acute refi distress."
        )
    elif score <= 72.0:
        tier = "elevated_refi_risk"
        note = (
            "Elevated leverage, thin FCF/debt coverage, or active shelf/ATM overhang — "
            "widening credit spreads directly raise cost of capital and dilution/refi risk."
        )
    else:
        tier = "acute_funding_stress"
        note = (
            "Acute external funding / refi dependence (short cash runway, negative FCF, or high leverage + shelf) — "
            "highly exposed to credit spread widening and equity dilution."
        )

    return {
        "cash_usd": cash_usd,
        "total_debt_usd": total_debt_usd,
        "net_debt_usd": round(net_debt, 2) if (cash_usd is not None or total_debt_usd is not None) else None,
        "ttm_opinc_usd": ttm_opinc_usd,
        "ttm_fcf_usd": ttm_fcf_usd,
        "cash_to_debt_ratio": cash_to_debt if cash_to_debt != 99.0 else 99.0,
        "net_debt_to_opinc": net_debt_to_opinc,
        "fcf_to_debt_ratio": fcf_to_debt,
        "has_active_shelf_or_atm": bool(has_active_shelf_or_atm),
        "refi_risk_score": score,
        "refi_tier": tier,
        "credit_spread_note": note,
    }


def evaluate_anti_capitulation_guardrail(
    *,
    capitulation_index: float,
    spread_phase: str,
    stock_pct_vs_sma200: float | None = None,
    stock_ret_1m_pct: float | None = None,
    peer_bearish_pct: float | None = None,
) -> dict[str, Any]:
    """Determines whether market/stock is in a washout capitulation zone where max-bearishness is dangerous."""
    reasons: list[str] = []
    level = "normal"

    if capitulation_index >= 75.0:
        level = "extreme_capitulation"
        reasons.append(
            f"Macro Capitulation Index={capitulation_index:.0f}/100 "
            "(extreme fear & spread dislocation — tightening short entry bar and halving short size)"
        )
    elif capitulation_index >= 58.0:
        level = "elevated_bottom_risk"
        reasons.append(f"Elevated Macro Capitulation Index={capitulation_index:.0f}/100")

    if spread_phase == "post_peak_healing":
        if level == "normal":
            level = "elevated_bottom_risk"
        reasons.append("Credit spreads are COMPRESSING off peak (post_peak_healing) — extrapolating wide spread levels bearishly is a classic bottom trap")

    if stock_pct_vs_sma200 is not None and stock_pct_vs_sma200 <= -25.0 and (stock_ret_1m_pct or 0.0) <= -12.0:
        if level == "normal":
            level = "elevated_bottom_risk"
        reasons.append(
            f"Ticker already washed out ({stock_pct_vs_sma200:.1f}% vs 200D SMA, {stock_ret_1m_pct:.1f}% 1M) — asymmetric short-squeeze risk"
        )

    if peer_bearish_pct is not None and peer_bearish_pct >= 80.0 and (stock_pct_vs_sma200 or 0.0) <= -15.0:
        reasons.append(f"Crowded unanimous bearishness across desks ({peer_bearish_pct:.0f}% bearish) on already beaten-down name")

    extra_short_threshold = 0.0
    short_size_multiplier = 1.0
    if level == "extreme_capitulation":
        extra_short_threshold = 0.14
        short_size_multiplier = 0.50
    elif level == "elevated_bottom_risk":
        extra_short_threshold = 0.07
        short_size_multiplier = 0.75

    return {
        "level": level,
        "triggered": level != "normal",
        "extra_short_threshold": extra_short_threshold,
        "short_size_multiplier": short_size_multiplier,
        "reasons": reasons,
    }


def classify_quality_washout(
    *,
    pct_vs_50d: float | None,
    dd_65d: float | None,
    refi_risk_score: float | None,
    refi_tier: str | None = None,
    ttm_fcf_usd: float | None = None,
    bear_critic_stance: int | None = None,
    insider_buy_cnt: int = 0,
    insider_buy_usd: float = 0.0,
) -> dict[str, Any]:
    """Deterministic Quality Washout / Contrarian classifier (zero extra LLM cost).

    Flags genuine forced-selling dislocations while blocking leveraged value traps:
      1. Oversold stretch: <= -10% below 50D SMA, OR (<= -18% off 3M high AND <= -5% below 50D SMA)
      2. Balance-sheet & cash-flow quality: refi_risk_score <= 40 AND positive TTM FCF (> $0)
      3. Contrarian confirmation: Bear Critic flipped Contrarian Bull (>= +1) OR Form 4 open-market insider buy
    """
    vs50 = float(pct_vs_50d) if pct_vs_50d is not None else None
    dd65 = float(dd_65d) if dd_65d is not None else None
    refi = float(refi_risk_score) if refi_risk_score is not None else None
    fcf = float(ttm_fcf_usd) if ttm_fcf_usd is not None else None
    critic = int(bear_critic_stance) if bear_critic_stance is not None else 0
    ins_n = int(insider_buy_cnt or 0)
    ins_usd = float(insider_buy_usd or 0.0)

    oversold_ok = False
    if vs50 is not None and vs50 <= -10.0:
        oversold_ok = True
    elif dd65 is not None and vs50 is not None and dd65 <= -18.0 and vs50 <= -5.0:
        oversold_ok = True

    quality_ok = (refi is None or refi <= 40.0) and (fcf is not None and fcf > 0.0)
    contrarian_ok = (critic >= 1) or (ins_n >= 1)

    qualifies = bool(oversold_ok and quality_ok and contrarian_ok)
    reasons: list[str] = []
    if vs50 is not None:
        reasons.append(f"{vs50:+.1f}% vs 50D")
    if dd65 is not None and dd65 <= -18.0:
        reasons.append(f"{dd65:+.1f}% off 3M hi")

    tier_lbl = (
        "Fortress Net Cash"
        if (refi_tier == "fortress_net_cash" or (refi is not None and refi <= 20.0))
        else ("Low Refi Risk" if (refi is not None and refi <= 40.0) else None)
    )
    if tier_lbl:
        reasons.append(tier_lbl)
    if fcf is not None and fcf > 0.0:
        if fcf >= 1e9:
            reasons.append(f"${fcf / 1e9:.2f}B FCF")
        else:
            reasons.append(f"${fcf / 1e6:.0f}M FCF")
    if critic >= 1:
        reasons.append("Contrarian Bull Critic")
    if ins_n >= 1:
        reasons.append(f"{ins_n} Insider(s) ${ins_usd / 1e6:.1f}M")

    return {
        "is_quality_washout": qualifies,
        "pct_vs_50d": round(vs50, 1) if vs50 is not None else None,
        "dd_65d": round(dd65, 1) if dd65 is not None else None,
        "refi_risk_score": round(refi, 1) if refi is not None else None,
        "refi_tier": refi_tier,
        "ttm_fcf_usd": fcf,
        "insider_buy_cnt": ins_n,
        "insider_buy_usd": round(ins_usd, 2),
        "washout_summary": " · ".join(reasons) if qualifies else None,
    }


def evaluate_ticker_short_squeeze_gate(
    *,
    short_pct_float: float | None = None,
    days_to_cover: float | None = None,
    ftd_zscore_60d: float | None = None,
    finra_short_vol_zscore: float | None = None,
    pct_vs_sma50: float | None = None,
    ret_5d_pct: float | None = None,
) -> dict[str, Any]:
    """Deterministic single-ticker short-squeeze & crowding guardrail for bearish entries.

    Accepts `short_pct_float` either as fraction (0.18) or percentage (18.0).
    Hard-blocks fresh short equity / put spreads on extreme squeeze crowding (`squeeze_score >= 65`
    or `SI >= 25%`), and tightens conviction bar + shrinks sizing on elevated squeeze risk (`35..64`).
    """
    si_pct: float | None = None
    if short_pct_float is not None:
        raw_si = float(short_pct_float)
        if raw_si >= 0:
            si_pct = raw_si * 100.0 if raw_si <= 1.5 else raw_si

    dtc = float(days_to_cover) if days_to_cover is not None and float(days_to_cover) >= 0 else None
    ftd_z = float(ftd_zscore_60d) if ftd_zscore_60d is not None else None
    finra_z = float(finra_short_vol_zscore) if finra_short_vol_zscore is not None else None
    vs50 = float(pct_vs_sma50) if pct_vs_sma50 is not None else None
    r5 = float(ret_5d_pct) if ret_5d_pct is not None else None

    score = 0.0
    reasons: list[str] = []

    if si_pct is not None:
        if si_pct >= 25.0:
            score += 55.0
            reasons.append(f"SI {si_pct:.1f}% float (extreme)")
        elif si_pct >= 18.0:
            score += 38.0
            reasons.append(f"SI {si_pct:.1f}% float")
        elif si_pct >= 13.0:
            score += 26.0
            reasons.append(f"SI {si_pct:.1f}% float")
        elif si_pct >= 9.0:
            score += 12.0

    if dtc is not None:
        if dtc >= 7.0:
            score += 28.0
            reasons.append(f"DTC {dtc:.1f}d")
        elif dtc >= 5.0:
            score += 20.0
            reasons.append(f"DTC {dtc:.1f}d")
        elif dtc >= 3.5:
            score += 12.0
            reasons.append(f"DTC {dtc:.1f}d")

    if ftd_z is not None:
        if ftd_z >= 3.0:
            score += 24.0
            reasons.append(f"FTD z={ftd_z:+.1f}")
        elif ftd_z >= 2.0:
            score += 14.0
            reasons.append(f"FTD z={ftd_z:+.1f}")

    if finra_z is not None and finra_z >= 2.0:
        score += 12.0
        reasons.append(f"FINRA short vol z={finra_z:+.1f}")

    # Short-covering thrust off washed-out tape or active squeeze momentum
    if vs50 is not None and r5 is not None and vs50 <= -12.0 and r5 >= 5.0:
        score += 26.0
        reasons.append(f"washout squeeze thrust ({r5:+.1f}% 5D off {vs50:+.1f}% vs 50D)")
    elif si_pct is not None and r5 is not None and si_pct >= 14.0 and r5 >= 4.0:
        score += 18.0
        reasons.append(f"active squeeze rally ({r5:+.1f}% 5D)")

    score = round(min(100.0, score), 1)
    hard_block = bool(score >= 65.0 or (si_pct is not None and si_pct >= 25.0))
    if hard_block:
        level = "extreme_squeeze_block"
        extra_thresh = 0.99
        size_mult = 0.0
    elif score >= 35.0:
        level = "elevated_squeeze_risk"
        extra_thresh = 0.08
        size_mult = 0.60
    else:
        level = "normal"
        extra_thresh = 0.0
        size_mult = 1.0

    return {
        "level": level,
        "block_short": hard_block,
        "squeeze_score": score,
        "extra_short_threshold": extra_thresh,
        "short_size_multiplier": size_mult,
        "short_pct_float": round(si_pct, 2) if si_pct is not None else None,
        "days_to_cover": round(dtc, 2) if dtc is not None else None,
        "ftd_zscore_60d": round(ftd_z, 2) if ftd_z is not None else None,
        "reasons": reasons,
        "summary": " · ".join(reasons) if reasons else "Normal short positioning",
    }


def load_ticker_short_squeeze_map(conn, company_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Batch-loads deterministic short-squeeze gate evaluations for a set of company IDs."""
    cids = sorted({int(c) for c in company_ids if c is not None})
    if not cids:
        return {}

    si_map: dict[int, tuple[float | None, float | None]] = {}
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id)
                   company_id,
                   payload->'short_interest'->>'short_pct_of_float' AS si_f,
                   payload->'short_interest'->>'short_ratio' AS dtc
            FROM evidence_snapshots
            WHERE company_id = ANY(%s)
              AND snapshot_kind = 'fundamentals_short_news'
            ORDER BY company_id, as_of_ts DESC
            """,
            (cids,),
        ).fetchall()
        for r in rows:
            cid = int(r["company_id"])
            si_v = float(r["si_f"]) if r["si_f"] not in (None, "") else None
            dtc_v = float(r["dtc"]) if r["dtc"] not in (None, "") else None
            si_map[cid] = (si_v, dtc_v)
    except Exception:  # noqa: BLE001
        pass

    ftd_map: dict[int, float] = {}
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id)
                   company_id, ftd_zscore_60d::float8 AS z
            FROM sec_fails_to_deliver
            WHERE company_id = ANY(%s)
              AND settlement_date >= CURRENT_DATE - INTERVAL '30 days'
              AND ftd_zscore_60d IS NOT NULL
            ORDER BY company_id, settlement_date DESC
            """,
            (cids,),
        ).fetchall()
        for r in rows:
            ftd_map[int(r["company_id"])] = float(r["z"])
    except Exception:  # noqa: BLE001
        pass

    finra_map: dict[int, float] = {}
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id)
                   company_id, ratio_zscore::float8 AS z
            FROM finra_short_volume_daily
            WHERE company_id = ANY(%s)
              AND trade_date >= CURRENT_DATE - INTERVAL '14 days'
              AND ratio_zscore IS NOT NULL
            ORDER BY company_id, trade_date DESC
            """,
            (cids,),
        ).fetchall()
        for r in rows:
            finra_map[int(r["company_id"])] = float(r["z"])
    except Exception:  # noqa: BLE001
        pass

    px_map: dict[int, tuple[float | None, float | None]] = {}
    try:
        rows = conn.execute(
            """
            WITH daily AS (
                SELECT company_id, ts::date AS d,
                       (ARRAY_AGG(close ORDER BY ts DESC))[1]::float8 AS close_px
                FROM market_bars_1m
                WHERE company_id = ANY(%s) AND ts >= NOW() - INTERVAL '110 days'
                GROUP BY company_id, ts::date
            ),
            ranked AS (
                SELECT company_id, close_px,
                       ROW_NUMBER() OVER (PARTITION BY company_id ORDER BY d DESC) AS rn
                FROM daily
            )
            SELECT company_id,
                   MAX(close_px) FILTER (WHERE rn = 1) AS last_px,
                   MAX(close_px) FILTER (WHERE rn = 6) AS px_5d,
                   AVG(close_px) FILTER (WHERE rn <= 50) AS sma50
            FROM ranked
            WHERE rn <= 50
            GROUP BY company_id
            """,
            (cids,),
        ).fetchall()
        for r in rows:
            lp = r["last_px"]
            s50 = r["sma50"]
            p5 = r["px_5d"]
            vs50 = ((lp / s50) - 1.0) * 100.0 if (lp and s50 and s50 > 0) else None
            r5 = ((lp / p5) - 1.0) * 100.0 if (lp and p5 and p5 > 0) else None
            px_map[int(r["company_id"])] = (vs50, r5)
    except Exception:  # noqa: BLE001
        pass

    out: dict[int, dict[str, Any]] = {}
    for cid in cids:
        si_v, dtc_v = si_map.get(cid, (None, None))
        vs50, r5 = px_map.get(cid, (None, None))
        out[cid] = evaluate_ticker_short_squeeze_gate(
            short_pct_float=si_v,
            days_to_cover=dtc_v,
            ftd_zscore_60d=ftd_map.get(cid),
            finra_short_vol_zscore=finra_map.get(cid),
            pct_vs_sma50=vs50,
            ret_5d_pct=r5,
        )
    return out


# ---------------------------------------------------------------------------
# Database Orchestrator: Populate `company_refi_profiles` for All Equities
# ---------------------------------------------------------------------------


def build_all_company_refi_profiles(db: Database) -> dict[str, int]:
    """Computes and upserts `company_refi_profiles` from 10Y XBRL GAAP + SEC S-3/424B5 dilution tables."""
    with db.connection() as conn:
        comps = conn.execute(
            """
            SELECT id, ticker, COALESCE(is_clinical_stage, FALSE) AS is_clinical_stage
            FROM companies
            WHERE is_active = TRUE AND NOT is_etf AND COALESCE(sector, '') <> 'Crypto'
            """
        ).fetchall()

        # Latest balance sheet (cash, total_debt) per company
        bs_rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id)
                   company_id, cash_usd::float8 AS cash_usd, total_debt_usd::float8 AS total_debt_usd
            FROM company_financials
            WHERE cash_usd IS NOT NULL OR total_debt_usd IS NOT NULL
            ORDER BY company_id, period_end DESC
            """
        ).fetchall()
        bs_map = {int(r["company_id"]): dict(r) for r in bs_rows}

        # TTM operating income & FCF (prefer latest 10-K or sum of last 4 10-Qs)
        flow_rows = conn.execute(
            """
            SELECT company_id, form_type, period_end,
                   operating_income_usd::float8 AS opinc,
                   free_cash_flow_usd::float8 AS fcf
            FROM company_financials
            WHERE operating_income_usd IS NOT NULL OR free_cash_flow_usd IS NOT NULL
            ORDER BY company_id, period_end DESC
            """
        ).fetchall()
        flows_by_cid: dict[int, list[dict[str, Any]]] = {}
        for f in flow_rows:
            flows_by_cid.setdefault(int(f["company_id"]), []).append(dict(f))

        # Active S-3 / 424B5 shelf or ATM filings in last 18 months
        shelf_cids = {
            int(r["company_id"])
            for r in conn.execute(
                """
                SELECT DISTINCT company_id
                FROM sec_dilution_filings
                WHERE (is_shelf_reg OR is_atm_program)
                  AND filing_date >= CURRENT_DATE - INTERVAL '540 days'
                """
            ).fetchall()
        }

    batch: list[tuple[Any, ...]] = []
    tier_counts: dict[str, int] = {}

    for c in comps:
        cid = int(c["id"])
        bs = bs_map.get(cid)
        if not bs and cid not in flows_by_cid:
            continue

        # Compute TTM opinc and FCF from last 4 10-Qs, falling back to latest 10-K
        flist = flows_by_cid.get(cid, [])
        q_op = [r["opinc"] for r in flist if r["form_type"] == "10-Q" and r["opinc"] is not None][:4]
        k_op = [r["opinc"] for r in flist if r["form_type"] == "10-K" and r["opinc"] is not None][:1]
        ttm_op = sum(q_op) if len(q_op) == 4 else (k_op[0] if k_op else (sum(q_op) * (4.0 / len(q_op)) if q_op else None))

        q_fcf = [r["fcf"] for r in flist if r["form_type"] == "10-Q" and r["fcf"] is not None][:4]
        k_fcf = [r["fcf"] for r in flist if r["form_type"] == "10-K" and r["fcf"] is not None][:1]
        ttm_fcf = sum(q_fcf) if len(q_fcf) == 4 else (k_fcf[0] if k_fcf else (sum(q_fcf) * (4.0 / len(q_fcf)) if q_fcf else None))

        prof = compute_company_refi_profile(
            cash_usd=bs["cash_usd"] if bs else None,
            total_debt_usd=bs["total_debt_usd"] if bs else None,
            ttm_opinc_usd=ttm_op,
            ttm_fcf_usd=ttm_fcf,
            has_active_shelf_or_atm=(cid in shelf_cids),
            is_clinical_stage=bool(c["is_clinical_stage"]),
        )
        tier_counts[prof["refi_tier"]] = tier_counts.get(prof["refi_tier"], 0) + 1
        batch.append(
            (
                cid,
                c["ticker"],
                prof["cash_usd"],
                prof["total_debt_usd"],
                prof["net_debt_usd"],
                prof["ttm_opinc_usd"],
                prof["ttm_fcf_usd"],
                prof["cash_to_debt_ratio"],
                prof["net_debt_to_opinc"],
                prof["fcf_to_debt_ratio"],
                prof["has_active_shelf_or_atm"],
                prof["refi_risk_score"],
                prof["refi_tier"],
                prof["credit_spread_note"],
            )
        )

    if batch:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO company_refi_profiles (
                        company_id, ticker, cash_usd, total_debt_usd, net_debt_usd,
                        ttm_opinc_usd, ttm_fcf_usd, cash_to_debt_ratio, net_debt_to_opinc,
                        fcf_to_debt_ratio, has_active_shelf_or_atm, refi_risk_score,
                        refi_tier, credit_spread_note, updated_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
                    ON CONFLICT (company_id) DO UPDATE SET
                        cash_usd = EXCLUDED.cash_usd,
                        total_debt_usd = EXCLUDED.total_debt_usd,
                        net_debt_usd = EXCLUDED.net_debt_usd,
                        ttm_opinc_usd = EXCLUDED.ttm_opinc_usd,
                        ttm_fcf_usd = EXCLUDED.ttm_fcf_usd,
                        cash_to_debt_ratio = EXCLUDED.cash_to_debt_ratio,
                        net_debt_to_opinc = EXCLUDED.net_debt_to_opinc,
                        fcf_to_debt_ratio = EXCLUDED.fcf_to_debt_ratio,
                        has_active_shelf_or_atm = EXCLUDED.has_active_shelf_or_atm,
                        refi_risk_score = EXCLUDED.refi_risk_score,
                        refi_tier = EXCLUDED.refi_tier,
                        credit_spread_note = EXCLUDED.credit_spread_note,
                        updated_at = now()
                    """,
                    batch,
                )
            conn.commit()

    return {"profiles_saved": len(batch), **tier_counts}
