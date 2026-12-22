"""Daily Top-Down Macro & Cross-Asset Strategist (1 synthesis/day, ~$0.01/day).

Replaces wasteful 957x per-stock macro LLM calls with institutional top-down architecture:
  1. Aggregates all 15 official FRED macro series (`DGS10`, `DGS2`, `T10Y2Y`, `DFII10` Real Yield,
     `T10YIE` Breakeven Inflation, `DFF`, `DTWEXBGS` Broad US Dollar, `CPIAUCSL` CPI YoY & 3M ann.,
     `UNRATE` + Sahm-Rule delta, `ICSA` 4W Jobless Claims, `HY/IG OAS`, `NFCI`, `VIXCLS`),
     weekly CFTC COT crowding, and live Cross-Asset ETF tape (`TLT`, `UUP`, `GLD`, `USO`, `HYG`).
  2. Computes deterministic cross-asset regime flags and GICS sector tailwind/headwind tilts.
  3. Runs ONE daily frontier LLM call (idempotent per trading day) to synthesize a concise
     Macro Strategist Brief stored in `macro_strategist_briefs`.
  4. Feeds Market Overview, Pre-Market Email Briefings, and compact macro-to-stock context into
     `bear_critic` / `technicals` (never leaking into pure `fundamentals` / `options_vol` walls).
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from typing import Any

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ops.macro_strategist")


def _delta(series: list[tuple[date, float]], lag: int) -> float | None:
    if len(series) <= lag:
        return None
    return round(series[-1][1] - series[-1 - lag][1], 4)


def _pct_delta(series: list[tuple[date, float]], lag: int) -> float | None:
    if len(series) <= lag or series[-1 - lag][1] == 0:
        return None
    return round((series[-1][1] / series[-1 - lag][1] - 1.0) * 100.0, 2)


def compute_macro_telemetry_from_series(
    series_map: dict[str, list[tuple[date, float]]],
    *,
    regime_row: dict[str, Any] | None = None,
    etf_moves: dict[str, dict[str, Any]] | None = None,
    cot_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure deterministic macro telemetry calculator across all 15 FRED series."""
    def _latest(sid: str) -> tuple[str | None, float | None]:
        pts = series_map.get(sid) or []
        if not pts:
            return None, None
        return str(pts[-1][0]), round(float(pts[-1][1]), 4)

    dgs10_dt, dgs10 = _latest("DGS10")
    _, dgs2 = _latest("DGS2")
    _, curve_2s10s = _latest("T10Y2Y")
    dfii10_dt, real_10y = _latest("DFII10")
    _, breakeven_10y = _latest("T10YIE")
    _, fed_funds = _latest("DFF")
    _, hy_oas = _latest("BAMLH0A0HYM2")
    _, ig_oas = _latest("BAMLC0A0CM")
    _, vix = _latest("VIXCLS")
    _, nfci = _latest("NFCI")

    dgs10_chg_20d_bps = int(round((_delta(series_map.get("DGS10", []), 20) or 0.0) * 100)) if len(series_map.get("DGS10", [])) > 20 else None
    dgs10_chg_60d_bps = int(round((_delta(series_map.get("DGS10", []), 60) or 0.0) * 100)) if len(series_map.get("DGS10", [])) > 60 else None
    real10y_chg_60d_bps = int(round((_delta(series_map.get("DFII10", []), 60) or 0.0) * 100)) if len(series_map.get("DFII10", [])) > 60 else None

    # US Dollar (DTWEXBGS Broad Trade-Weighted Index)
    usd_pts = series_map.get("DTWEXBGS") or []
    usd_dt, usd_lvl = _latest("DTWEXBGS")
    usd_chg_20d_pct = _pct_delta(usd_pts, 20)
    usd_chg_60d_pct = _pct_delta(usd_pts, 60)
    if usd_chg_60d_pct is not None and usd_chg_60d_pct >= 2.0:
        usd_regime = "strengthening"
    elif usd_chg_60d_pct is not None and usd_chg_60d_pct <= -2.0:
        usd_regime = "weakening"
    else:
        usd_regime = "neutral"

    # CPI Inflation (monthly CPIAUCSL -> exact YoY % and 3M annualized %)
    cpi_pts = series_map.get("CPIAUCSL") or []
    cpi_dt = str(cpi_pts[-1][0]) if cpi_pts else None
    cpi_yoy_pct: float | None = None
    cpi_3m_ann_pct: float | None = None
    if len(cpi_pts) >= 13 and cpi_pts[-13][1] > 0:
        cpi_yoy_pct = round((cpi_pts[-1][1] / cpi_pts[-13][1] - 1.0) * 100.0, 2)
    if len(cpi_pts) >= 4 and cpi_pts[-4][1] > 0:
        cpi_3m_ann_pct = round(((cpi_pts[-1][1] / cpi_pts[-4][1]) ** 4 - 1.0) * 100.0, 2)
    if cpi_yoy_pct is not None and cpi_3m_ann_pct is not None:
        if cpi_3m_ann_pct >= cpi_yoy_pct + 0.5 and cpi_3m_ann_pct >= 3.0:
            inflation_trend = "reaccelerating"
        elif cpi_3m_ann_pct <= 2.3 and cpi_yoy_pct <= 2.7:
            inflation_trend = "cooling"
        else:
            inflation_trend = "sticky"
    else:
        inflation_trend = "unknown"

    # Unemployment Rate (UNRATE) + Sahm-Rule Indicator (3M avg minus 12M low)
    un_pts = series_map.get("UNRATE") or []
    unrate_dt, unrate = _latest("UNRATE")
    sahm_delta: float | None = None
    if len(un_pts) >= 12:
        avg_3m = sum(v for _, v in un_pts[-3:]) / 3.0
        min_12m = min(v for _, v in un_pts[-12:])
        sahm_delta = round(avg_3m - min_12m, 2)

    # Weekly Initial Jobless Claims (ICSA) + 4-week moving average + 13-week trend
    icsa_pts = series_map.get("ICSA") or []
    icsa_dt, icsa_latest = _latest("ICSA")
    icsa_4w_avg: float | None = None
    icsa_13w_chg_pct: float | None = None
    if len(icsa_pts) >= 4:
        icsa_4w_avg = round(sum(v for _, v in icsa_pts[-4:]) / 4.0, 0)
    if len(icsa_pts) >= 17:
        prev_4w = sum(v for _, v in icsa_pts[-17:-13]) / 4.0
        if prev_4w > 0 and icsa_4w_avg is not None:
            icsa_13w_chg_pct = round((icsa_4w_avg / prev_4w - 1.0) * 100.0, 1)

    if (sahm_delta is not None and sahm_delta >= 0.50) or (icsa_4w_avg is not None and icsa_4w_avg >= 275_000):
        labor_regime = "deteriorating"
    elif (sahm_delta is not None and sahm_delta >= 0.30) or (icsa_13w_chg_pct is not None and icsa_13w_chg_pct >= 10.0):
        labor_regime = "softening"
    else:
        labor_regime = "resilient"

    mr = regime_row or {}
    return {
        "as_of_date": str(mr.get("obs_date") or dgs10_dt or date.today()),
        "regime_label": str(mr.get("regime_label") or "risk_on"),
        "spread_phase": str(mr.get("spread_phase") or "calm"),
        "capitulation_index": float(mr.get("capitulation_index") or 0.0),
        "rates": {
            "dgs10_pct": dgs10,
            "dgs10_as_of": dgs10_dt,
            "dgs2_pct": dgs2,
            "curve_2s10s_pct": curve_2s10s,
            "real_10y_tips_pct": real_10y,
            "real_10y_as_of": dfii10_dt,
            "breakeven_10y_pct": breakeven_10y,
            "fed_funds_pct": fed_funds,
            "dgs10_chg_20d_bps": dgs10_chg_20d_bps,
            "dgs10_chg_60d_bps": dgs10_chg_60d_bps,
            "real10y_chg_60d_bps": real10y_chg_60d_bps,
        },
        "dollar": {
            "dtwexbgs": usd_lvl,
            "as_of": usd_dt,
            "chg_20d_pct": usd_chg_20d_pct,
            "chg_60d_pct": usd_chg_60d_pct,
            "regime": usd_regime,
        },
        "econ_reports": {
            "cpi_as_of": cpi_dt,
            "cpi_yoy_pct": cpi_yoy_pct,
            "cpi_3m_ann_pct": cpi_3m_ann_pct,
            "inflation_trend": inflation_trend,
            "unrate_as_of": unrate_dt,
            "unrate_pct": unrate,
            "sahm_rule_delta": sahm_delta,
            "icsa_as_of": icsa_dt,
            "icsa_latest": int(icsa_latest) if icsa_latest is not None else None,
            "icsa_4w_avg": int(icsa_4w_avg) if icsa_4w_avg is not None else None,
            "icsa_13w_chg_pct": icsa_13w_chg_pct,
            "labor_regime": labor_regime,
        },
        "credit_vol": {
            "hy_oas_pct": hy_oas,
            "hy_oas_chg_20d_bps": int(round(float(mr.get("hy_oas_chg_20d") or 0) * 100)) if mr.get("hy_oas_chg_20d") is not None else None,
            "hy_oas_chg_60d_bps": int(round(float(mr.get("hy_oas_chg_60d") or 0) * 100)) if mr.get("hy_oas_chg_60d") is not None else None,
            "ig_oas_pct": ig_oas,
            "nfci": nfci,
            "vix": vix,
        },
        "cross_asset_etfs": etf_moves or {},
        "cot_positioning": cot_rows or [],
    }


def build_deterministic_macro_brief(telemetry: dict[str, Any]) -> dict[str, Any]:
    """Produces a deterministic institutional Macro Strategist brief & sector tilt map."""
    rates = telemetry.get("rates") or {}
    dollar = telemetry.get("dollar") or {}
    econ = telemetry.get("econ_reports") or {}
    cv = telemetry.get("credit_vol") or {}

    dgs10 = rates.get("dgs10_pct")
    real10 = rates.get("real_10y_tips_pct")
    dgs10_60d = rates.get("dgs10_chg_60d_bps") or 0
    usd_reg = dollar.get("regime") or "neutral"
    usd_60d = dollar.get("chg_60d_pct")
    cpi_yoy = econ.get("cpi_yoy_pct")
    inf_tr = econ.get("inflation_trend") or "unknown"
    labor_reg = econ.get("labor_regime") or "resilient"
    icsa_4w = econ.get("icsa_4w_avg")
    sahm = econ.get("sahm_rule_delta")
    hy = cv.get("hy_oas_pct")
    vix = cv.get("vix")
    spread_phase = telemetry.get("spread_phase") or "calm"

    high_rates = (dgs10 is not None and dgs10 >= 4.50) or dgs10_60d >= 30
    falling_rates = dgs10_60d <= -30
    credit_stress = (hy is not None and hy >= 4.75) or spread_phase in ("widening_shock", "grinding_wider")

    # Deterministic GICS sector tilts
    tilts: dict[str, dict[str, str]] = {}
    if high_rates:
        tilts["Real Estate"] = {"tilt": "headwind", "why": f"10Y at {dgs10:.2f}% pressures cap rates & refi costs"}
        tilts["Utilities"] = {"tilt": "headwind", "why": f"Bond-proxy multiple pressure with 10Y at {dgs10:.2f}%"}
        tilts["Financials"] = {"tilt": "tailwind", "why": "Elevated yields & positive curve support NII"}
    elif falling_rates:
        tilts["Real Estate"] = {"tilt": "tailwind", "why": "Falling Treasury yields ease cap rates & refinancing"}
        tilts["Utilities"] = {"tilt": "tailwind", "why": "Lower yields boost dividend-proxy valuation"}
        tilts["Information Technology"] = {"tilt": "tailwind", "why": "Lower discount rates lift long-duration growth"}

    if usd_reg == "strengthening":
        tilts["Materials"] = {"tilt": "headwind", "why": f"Strong USD ({usd_60d:+.1f}%/60D) weighs on dollar-priced commodities"}
        tilts.setdefault("Consumer Staples", {"tilt": "headwind", "why": "Stronger USD creates multinational FX translation drag"})
    elif usd_reg == "weakening":
        tilts["Materials"] = {"tilt": "tailwind", "why": f"Weakening USD ({usd_60d:+.1f}%/60D) boosts metals & global exporters"}
        tilts["Information Technology"] = {"tilt": "tailwind", "why": "Softer USD creates FX revenue tailwind for global tech"}

    if credit_stress or labor_reg == "deteriorating":
        tilts["Healthcare"] = {"tilt": "tailwind", "why": "Acyclical demand outperforms in credit/labor slowdown"}
        tilts["Consumer Staples"] = {"tilt": "tailwind", "why": "Defensive earnings shelter when credit widens"}
        tilts["Consumer Discretionary"] = {"tilt": "headwind", "why": "Cyclical demand exposed to tighter credit / softer labor"}
        macro_stance = "cautious"
    elif high_rates and inf_tr in ("reaccelerating", "sticky"):
        tilts.setdefault("Energy", {"tilt": "tailwind", "why": "Inflation hedge & strong cash-flow yield under sticky CPI"})
        macro_stance = "selective_risk_on"
    else:
        tilts.setdefault("Industrials", {"tilt": "tailwind", "why": "Resilient labor & benign credit support cyclical capex"})
        macro_stance = "constructive"

    rates_str = f"10Y Treasury {dgs10:.2f}%" if dgs10 is not None else "10Y Treasury n/a"
    if real10 is not None:
        rates_str += f" (Real TIPS {real10:.2f}%)"
    if dgs10_60d:
        rates_str += f", {dgs10_60d:+d} bps/60D"

    usd_str = f"Broad USD {usd_reg}" + (f" ({usd_60d:+.1f}%/60D)" if usd_60d is not None else "")
    cpi_str = f"CPI YoY {cpi_yoy:.1f}% ({inf_tr})" if cpi_yoy is not None else "CPI n/a"
    labor_str = f"Labor {labor_reg}" + (f" (4W Claims {icsa_4w:,}" + (f", Sahm {sahm:+.2f}" if sahm is not None else "") + ")" if icsa_4w else "")

    headline = (
        f"Elevated Yields ({dgs10:.2f}% 10Y) · {usd_str.title()} · {labor_reg.title()} Labor"
        if high_rates and dgs10 is not None
        else f"{str(telemetry.get('regime_label') or 'Risk On').replace('_', ' ').title()} · {rates_str} · {usd_str}"
    )

    risks: list[str] = []
    if dgs10 is not None and dgs10 >= 4.75:
        risks.append(f"10Y yield near {dgs10:.2f}% tightens equity risk premium and pressures levered/rate-sensitive sectors.")
    if credit_stress:
        risks.append(f"Credit spreads ({spread_phase}, HY OAS {hy:.2f}%) signal tightening corporate funding conditions.")
    if inf_tr in ("reaccelerating", "sticky"):
        risks.append(f"Inflation remains {inf_tr} ({cpi_str}), limiting near-term Fed easing capacity.")
    if labor_reg != "resilient":
        risks.append(f"Labor momentum is {labor_reg} ({labor_str}).")
    if not risks:
        risks.append("Watch upcoming CPI, weekly jobless claims, and 10Y auction demand for regime inflection.")

    return {
        "as_of_date": telemetry["as_of_date"],
        "regime_label": telemetry["regime_label"],
        "macro_stance": macro_stance,
        "headline": headline[:180],
        "executive_summary": (
            f"Macro regime is {str(telemetry['regime_label']).replace('_', ' ')} with {rates_str}, "
            f"{usd_str}, HY OAS {hy:.2f}% ({spread_phase}), and VIX {vix:.1f}. "
            f"{cpi_str}; {labor_str}."
            if (hy is not None and vix is not None)
            else f"Macro regime is {str(telemetry['regime_label']).replace('_', ' ')}: {rates_str}; {usd_str}; {cpi_str}; {labor_str}."
        ),
        "rates_dollar_note": f"{rates_str} · Curve 2s10s {rates.get('curve_2s10s_pct'):+.2f}% · {usd_str}." if rates.get("curve_2s10s_pct") is not None else f"{rates_str} · {usd_str}.",
        "econ_data_note": f"{cpi_str} · {labor_str} · NFCI {cv.get('nfci'):+.2f}." if cv.get("nfci") is not None else f"{cpi_str} · {labor_str}.",
        "sector_tilts": tilts,
        "key_risks": risks[:4],
        "telemetry": telemetry,
        "model_used": "deterministic",
    }


def load_live_macro_telemetry(conn) -> dict[str, Any]:
    """Loads 15 FRED series, latest macro_regime_daily, cross-asset ETF tape & CFTC COT."""
    rows = conn.execute(
        """
        SELECT series_id, obs_date, value::float8 AS val
        FROM macro_series_daily
        WHERE obs_date >= CURRENT_DATE - INTERVAL '420 days'
        ORDER BY series_id, obs_date ASC
        """
    ).fetchall()
    smap: dict[str, list[tuple[date, float]]] = {}
    for r in rows:
        smap.setdefault(str(r["series_id"]), []).append((r["obs_date"], float(r["val"])))

    mr = conn.execute(
        """
        SELECT obs_date, regime_label, spread_phase, hy_oas_pct, hy_oas_chg_20d, hy_oas_chg_60d,
               vix, dgs10, yield_curve_10y2y, fed_funds, nfci, capitulation_index
        FROM macro_regime_daily
        ORDER BY obs_date DESC
        LIMIT 1
        """
    ).fetchone()

    # Cross-asset ETF 5D / 20D moves
    etf_tickers = ["SPY", "QQQ", "IWM", "TLT", "UUP", "GLD", "USO", "HYG"]
    etf_moves: dict[str, dict[str, Any]] = {}
    try:
        erows = conn.execute(
            """
            WITH daily AS (
                SELECT c.ticker, b.ts::date AS d,
                       (ARRAY_AGG(b.close ORDER BY b.ts DESC))[1]::float8 AS px
                FROM market_bars_1m b
                JOIN companies c ON c.id = b.company_id
                WHERE c.ticker = ANY(%s) AND b.ts >= NOW() - INTERVAL '45 days'
                GROUP BY c.ticker, b.ts::date
            ),
            ranked AS (
                SELECT ticker, px, ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY d DESC) AS rn
                FROM daily
            )
            SELECT ticker,
                   MAX(px) FILTER (WHERE rn = 1) AS px,
                   MAX(px) FILTER (WHERE rn = 6) AS px5,
                   MAX(px) FILTER (WHERE rn = 21) AS px20
            FROM ranked WHERE rn <= 21
            GROUP BY ticker
            """,
            (etf_tickers,),
        ).fetchall()
        for er in erows:
            px, px5, px20 = er["px"], er["px5"], er["px20"]
            etf_moves[str(er["ticker"])] = {
                "px": round(px, 2) if px else None,
                "ret_5d_pct": round((px / px5 - 1.0) * 100.0, 2) if (px and px5) else None,
                "ret_20d_pct": round((px / px20 - 1.0) * 100.0, 2) if (px and px20) else None,
            }
    except Exception:  # noqa: BLE001
        pass

    cot_rows: list[dict[str, Any]] = []
    try:
        crows = conn.execute(
            """
            SELECT DISTINCT ON (symbol_alias)
                   symbol_alias, report_date, lev_net_3y_pctile::float8 AS pctile_3y
            FROM cftc_cot_weekly
            ORDER BY symbol_alias, report_date DESC
            """
        ).fetchall()
        cot_rows = [
            {"symbol": r["symbol_alias"], "date": str(r["report_date"]), "pctile_3y": round(float(r["pctile_3y"]), 1)}
            for r in crows
            if r["pctile_3y"] is not None
        ]
    except Exception:  # noqa: BLE001
        pass

    return compute_macro_telemetry_from_series(
        smap,
        regime_row=dict(mr) if mr else None,
        etf_moves=etf_moves,
        cot_rows=cot_rows,
    )


def run_daily_macro_strategist(
    settings: Settings,
    db: Database,
    *,
    force: bool = False,
    refresh_fred: bool = True,
) -> dict[str, Any]:
    """Runs the 1-call-per-day Top-Down Macro & Cross-Asset Strategist and persists to Postgres."""
    if refresh_fred and settings.fred_api_key:
        try:
            from bfc.ingest.macro_history import ingest_fred_macro_history

            ingest_fred_macro_history(settings, db, years=2)
        except Exception as exc:  # noqa: BLE001
            log.warning("Macro strategist FRED incremental refresh failed (continuing with DB): %s", exc)

    with db.connection() as conn:
        telemetry = load_live_macro_telemetry(conn)
        as_of = telemetry["as_of_date"]
        if not force:
            existing = conn.execute(
                """
                SELECT as_of_date, regime_label, macro_stance, headline, executive_summary,
                       rates_dollar_note, econ_data_note, sector_tilts_json, key_risks_json,
                       telemetry_json, model_used, created_at
                FROM macro_strategist_briefs
                WHERE as_of_date = %s::date
                """,
                (as_of,),
            ).fetchone()
            if existing:
                return _row_to_brief_dict(dict(existing))

    brief = build_deterministic_macro_brief(telemetry)

    # Upgrade narrative + sector tilts via 1 frontier LLM call (idempotent once/day, ~$0.01; strictly OpenRouter/Gemini)
    has_llm = bool(settings.openrouter_api_key or settings.gemini_api_key)
    if has_llm:
        try:
            from bfc.llm.router import LLMRouter, extract_json_object

            router = LLMRouter(settings)
            sys_prompt = (
                "You are the Chief Macro & Cross-Asset Strategist at Bud Fox Capital. "
                "Synthesize the verified FRED macro series (Treasuries, 10Y Real TIPS Yield, Breakeven Inflation, "
                "US Dollar DTWEXBGS, CPI YoY & 3M ann., Unemployment & Sahm-Rule delta, 4W Jobless Claims, HY/IG Credit OAS, "
                "VIX, NFCI), CFTC COT crowding, and cross-asset ETF tape into ONE crisp daily top-down institutional macro brief. "
                "NEVER invent any numbers not present in the JSON telemetry. Return ONLY valid JSON matching:\n"
                "{\n"
                '  "macro_stance": "<constructive | selective_risk_on | neutral | cautious | defensive>",\n'
                '  "headline": "<sharp 1-line headline <= 115 chars citing key rate/dollar/econ driver>",\n'
                '  "executive_summary": "<concise 2-3 sentence institutional macro thesis citing exact numbers>",\n'
                '  "rates_dollar_note": "<1-2 sentences on 10Y/2Y, Real Yields, Dollar strength, and FX/duration impact>",\n'
                '  "econ_data_note": "<1-2 sentences on CPI trend, Weekly Jobless Claims, Unemployment/Sahm Rule & credit>",\n'
                '  "sector_tilts": {"<GICS Sector>": {"tilt": "tailwind|headwind", "why": "<concise 10-16 word reason>"}},\n'
                '  "key_risks": ["<concrete macro risk 1>", "<concrete macro risk 2>", "<concrete macro risk 3>"]\n'
                "}"
            )
            user_prompt = (
                "Produce today's Top-Down Macro Strategist Brief strictly from this verified telemetry:\n"
                + json.dumps(telemetry, default=str, sort_keys=True)
            )
            resp = router.complete(
                tier="reasoning",
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                desk_code="macro_strategist",
                max_tokens=2200,
                temperature=0.2,
            )
            parsed = extract_json_object(resp.text)
            if isinstance(parsed, dict) and parsed.get("headline") and parsed.get("executive_summary"):
                brief["macro_stance"] = str(parsed.get("macro_stance") or brief["macro_stance"])[:40]
                brief["headline"] = str(parsed["headline"]).strip()[:180]
                brief["executive_summary"] = str(parsed["executive_summary"]).strip()[:900]
                if parsed.get("rates_dollar_note"):
                    brief["rates_dollar_note"] = str(parsed["rates_dollar_note"]).strip()[:450]
                if parsed.get("econ_data_note"):
                    brief["econ_data_note"] = str(parsed["econ_data_note"]).strip()[:450]
                if isinstance(parsed.get("sector_tilts"), dict) and parsed["sector_tilts"]:
                    brief["sector_tilts"] = parsed["sector_tilts"]
                if isinstance(parsed.get("key_risks"), list) and parsed["key_risks"]:
                    brief["key_risks"] = [str(x).strip()[:220] for x in parsed["key_risks"][:4]]
                brief["model_used"] = str(resp.model or "llm")
        except Exception as exc:  # noqa: BLE001
            log.warning("Macro strategist LLM synthesis fell back to deterministic: %s", exc)

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO macro_strategist_briefs (
                as_of_date, regime_label, macro_stance, headline, executive_summary,
                rates_dollar_note, econ_data_note, sector_tilts_json, key_risks_json,
                telemetry_json, model_used
            ) VALUES (
                %s::date, %s, %s, %s, %s,
                %s, %s, %s::jsonb, %s::jsonb,
                %s::jsonb, %s
            )
            ON CONFLICT (as_of_date) DO UPDATE SET
                regime_label = EXCLUDED.regime_label,
                macro_stance = EXCLUDED.macro_stance,
                headline = EXCLUDED.headline,
                executive_summary = EXCLUDED.executive_summary,
                rates_dollar_note = EXCLUDED.rates_dollar_note,
                econ_data_note = EXCLUDED.econ_data_note,
                sector_tilts_json = EXCLUDED.sector_tilts_json,
                key_risks_json = EXCLUDED.key_risks_json,
                telemetry_json = EXCLUDED.telemetry_json,
                model_used = EXCLUDED.model_used,
                created_at = now()
            """,
            (
                brief["as_of_date"],
                brief["regime_label"],
                brief["macro_stance"],
                brief["headline"],
                brief["executive_summary"],
                brief["rates_dollar_note"],
                brief["econ_data_note"],
                json.dumps(brief["sector_tilts"]),
                json.dumps(brief["key_risks"]),
                json.dumps(brief["telemetry"]),
                brief["model_used"],
            ),
        )
        conn.commit()

    try:
        cal_res = sync_us_macro_catalyst_calendar(settings, db, days_ahead=60)
        brief["macro_calendar_synced"] = cal_res
    except Exception as exc:  # noqa: BLE001
        log.warning("Macro catalyst calendar sync skipped: %s", exc)

    return brief


# Tier-1 Market-Moving US Macro Releases for the Catalyst Calendar
_TIER1_MACRO_PATTERNS: tuple[tuple[str, bool, str], ...] = (
    ("fed interest rate decision", True, "FOMC Rate Decision"),
    ("fomc economic projections", True, "FOMC Projections"),
    ("fomc minutes", True, "FOMC Minutes"),
    ("press conference", True, "FOMC Press Conference"),
    ("inflation rate yoy", True, "US CPI YoY"),
    ("core inflation rate yoy", True, "US Core CPI YoY"),
    ("inflation rate mom", True, "US CPI MoM"),
    ("core inflation rate mom", True, "US Core CPI MoM"),
    ("consumer price index", True, "US CPI"),
    ("core pce price index", True, "US Core PCE"),
    ("pce price index", True, "US PCE"),
    ("non farm payrolls", True, "Nonfarm Payrolls"),
    ("nonfarm payrolls", True, "Nonfarm Payrolls"),
    ("unemployment rate", True, "US Unemployment Rate"),
    ("gdp growth rate", True, "US GDP Growth"),
    ("ism manufacturing pmi", False, "ISM Manufacturing PMI"),
    ("ism services pmi", False, "ISM Services PMI"),
    ("retail sales mom", False, "US Retail Sales"),
    ("ppi mom", False, "US PPI"),
    ("core ppi", False, "US Core PPI"),
    ("initial jobless claims", False, "Initial Jobless Claims"),
    ("durable goods orders", False, "Durable Goods Orders"),
    ("michigan consumer sentiment", False, "Michigan Consumer Sentiment"),
)


def classify_macro_calendar_event(event_name: str, impact: str | None = None) -> tuple[bool, bool, str]:
    """Filters FMP economic-calendar entries to Tier-1 market-moving US releases.

    Returns `(keep, is_binary, short_category)`.
    """
    low = (event_name or "").strip().lower()
    imp = (impact or "").strip().lower()
    if not low:
        return False, False, ""
    if "4-week average" in low or "continuing jobless" in low or ("prelim" in low and "michigan" not in low):
        return False, False, ""
    for pat, is_bin, tag in _TIER1_MACRO_PATTERNS:
        if pat in low:
            if pat == "press conference" and imp != "high":
                continue
            return True, is_bin, tag
    return False, False, ""


def sync_us_macro_catalyst_calendar(
    settings: Settings,
    db: Database,
    *,
    days_ahead: int = 60,
) -> dict[str, Any]:
    """Ingests Tier-1 US macro releases (FOMC, CPI, PCE, NFP, GDP, ISM, Claims) into `corporate_events` (event_type='macro')."""
    if not settings.fmp_api_key:
        return {"events_saved": 0, "reason": "fmp_api_key_missing"}

    from datetime import timedelta

    import httpx

    today = date.today()
    end_d = today + timedelta(days=max(14, min(120, int(days_ahead))))
    try:
        r = httpx.get(
            "https://financialmodelingprep.com/stable/economic-calendar",
            params={"from": today.isoformat(), "to": end_d.isoformat(), "apikey": settings.fmp_api_key},
            timeout=20.0,
        )
        if r.status_code != 200:
            return {"events_saved": 0, "http_status": r.status_code}
        raw_items = r.json() or []
    except Exception as exc:  # noqa: BLE001
        log.warning("FMP economic-calendar fetch failed: %s", exc)
        return {"events_saved": 0, "error": str(exc)}

    with db.connection() as conn:
        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        if not spy_row:
            return {"events_saved": 0, "reason": "spy_company_missing"}
        spy_cid = int(spy_row["id"])

        saved = 0
        seen_keys: set[str] = set()
        for item in raw_items:
            if str(item.get("country") or "").strip().upper() != "US":
                continue
            ev_name = str(item.get("event") or "").strip()
            impact = str(item.get("impact") or "").strip()
            keep, is_bin, cat_tag = classify_macro_calendar_event(ev_name, impact)
            if not keep:
                continue

            raw_dt = str(item.get("date") or "").strip()
            if len(raw_dt) < 10:
                continue
            ev_date = raw_dt[:10]
            ext_id = f"fmp_macro_{ev_date}_{cat_tag.lower().replace(' ', '_')}"
            if ext_id in seen_keys:
                continue
            seen_keys.add(ext_id)

            est = item.get("estimate")
            prev = item.get("previous")
            unit = str(item.get("unit") or "").strip()
            est_bits: list[str] = []
            if est is not None and str(est) != "":
                est_bits.append(f"Est {est}{unit}")
            if prev is not None and str(prev) != "":
                est_bits.append(f"Prev {prev}{unit}")
            suffix = f" ({' · '.join(est_bits)})" if est_bits else ""
            title = f"US Macro: {ev_name}{suffix}"[:230]

            payload = {
                "category": cat_tag,
                "event": ev_name,
                "impact": impact or "High",
                "release_utc": raw_dt,
                "estimate": est,
                "previous": prev,
                "actual": item.get("actual"),
                "unit": unit,
                "source": "fmp_economic_calendar",
            }
            cur = conn.execute(
                """
                INSERT INTO corporate_events (
                    company_id, event_type, title, event_date, is_binary, external_id, payload
                ) VALUES (%s, 'macro', %s, %s::date, %s, %s, %s::jsonb)
                ON CONFLICT (company_id, event_type, external_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    is_binary = EXCLUDED.is_binary,
                    payload = EXCLUDED.payload
                RETURNING id
                """,
                (spy_cid, title, ev_date, is_bin, ext_id, json.dumps(payload)),
            )
            if cur.fetchone():
                saved += 1
        conn.commit()

    return {"events_saved": saved, "window_days": days_ahead}


def _row_to_brief_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "as_of_date": str(row["as_of_date"]),
        "regime_label": row.get("regime_label") or "risk_on",
        "macro_stance": row.get("macro_stance") or "neutral",
        "headline": row.get("headline") or "",
        "executive_summary": row.get("executive_summary") or "",
        "rates_dollar_note": row.get("rates_dollar_note") or "",
        "econ_data_note": row.get("econ_data_note") or "",
        "sector_tilts": row.get("sector_tilts_json") or {},
        "key_risks": row.get("key_risks_json") or [],
        "telemetry": row.get("telemetry_json") or {},
        "model_used": row.get("model_used") or "deterministic",
        "created_at": row["created_at"].isoformat() if hasattr(row.get("created_at"), "isoformat") else str(row.get("created_at") or ""),
    }


def fetch_latest_macro_strategist_brief(conn) -> dict[str, Any]:
    """Returns the latest persisted daily Macro Strategist brief, or computes deterministic fallback."""
    try:
        row = conn.execute(
            """
            SELECT as_of_date, regime_label, macro_stance, headline, executive_summary,
                   rates_dollar_note, econ_data_note, sector_tilts_json, key_risks_json,
                   telemetry_json, model_used, created_at
            FROM macro_strategist_briefs
            ORDER BY as_of_date DESC
            LIMIT 1
            """
        ).fetchone()
        if row:
            return _row_to_brief_dict(dict(row))
    except Exception:  # noqa: BLE001
        pass
    return build_deterministic_macro_brief(load_live_macro_telemetry(conn))


def format_macro_context_for_stock(
    brief: dict[str, Any],
    *,
    sector: str | None = None,
    us_pct: float | None = None,
    refi_risk_score: float | None = None,
) -> dict[str, Any]:
    """Builds a compact, stock-relevant top-down macro overlay for `bear_critic` & `technicals`."""
    tel = brief.get("telemetry") or {}
    rates = tel.get("rates") or {}
    dollar = tel.get("dollar") or {}
    econ = tel.get("econ_reports") or {}
    tilts = brief.get("sector_tilts") or {}
    sec_tilt = tilts.get(str(sector or "")) if sector else None

    stock_flags: list[str] = []
    dgs10 = rates.get("dgs10_pct")
    usd_reg = dollar.get("regime")
    if dgs10 is not None and dgs10 >= 4.50 and refi_risk_score is not None and refi_risk_score >= 50.0:
        stock_flags.append(f"High refinancing sensitivity (refi={refi_risk_score:.0f}/100) with 10Y Treasury elevated at {dgs10:.2f}%.")
    if usd_reg == "strengthening" and us_pct is not None and us_pct < 55.0:
        stock_flags.append(f"High international revenue ({100.0 - us_pct:.0f}% non-US) facing strengthening USD ({dollar.get('chg_60d_pct')}%/60D).")
    elif usd_reg == "weakening" and us_pct is not None and us_pct < 55.0:
        stock_flags.append(f"High international revenue ({100.0 - us_pct:.0f}% non-US) getting FX tailwind from weakening USD.")

    return {
        "as_of_date": brief.get("as_of_date"),
        "macro_stance": brief.get("macro_stance"),
        "headline": brief.get("headline"),
        "rates_summary": {
            "dgs10_pct": dgs10,
            "real_10y_tips_pct": rates.get("real_10y_tips_pct"),
            "breakeven_10y_pct": rates.get("breakeven_10y_pct"),
            "curve_2s10s_pct": rates.get("curve_2s10s_pct"),
            "dgs10_chg_60d_bps": rates.get("dgs10_chg_60d_bps"),
        },
        "dollar_summary": dollar,
        "econ_summary": {
            "cpi_yoy_pct": econ.get("cpi_yoy_pct"),
            "inflation_trend": econ.get("inflation_trend"),
            "unrate_pct": econ.get("unrate_pct"),
            "sahm_rule_delta": econ.get("sahm_rule_delta"),
            "icsa_4w_avg": econ.get("icsa_4w_avg"),
            "labor_regime": econ.get("labor_regime"),
        },
        "sector_tilt": sec_tilt,
        "stock_macro_flags": stock_flags,
    }
