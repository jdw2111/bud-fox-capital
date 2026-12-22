"""Executive Market Overview Aggregator ("What Are Markets Doing & Key Themes?").

Pure Postgres + live SIP price aggregation ($0 LLM latency, <150ms):
  - Cross-asset live tape (Equities, Rates/Credit, Commodities/FX, Crypto)
  - 11 S&P Select Sector SPDR rotation (1D / 5D / 1M / YTD)
  - Full-universe breadth (% Advancing, % >50D SMA, % >200D SMA) + Top Gainers/Losers
  - 8 Institutional Market Themes (`THEMATIC_BASKETS`) with live 1D/5D/1M/YTD & Bud Fox desk tilt
  - Macro / Credit regime + CFTC crowding + FINRA dark-pool surges + Next 7D catalysts
  - Deterministic, plain-English 3-bullet investor narrative grounded strictly in live data
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence

from bfc.db import Database
from bfc.ops.meta_weighter import REGIME_LABELS, classify_macro_regime
from bfc.ops.thematic_lab import THEMATIC_BASKETS

CROSS_ASSET_TAPE: list[tuple[str, str, str]] = [
    # (ticker, short_label, group)
    ("SPY", "S&P 500", "Equities"),
    ("QQQ", "Nasdaq 100", "Equities"),
    ("IWM", "Russell 2000", "Equities"),
    ("DIA", "Dow 30", "Equities"),
    ("SMH", "Semiconductors", "Equities"),
    ("XBI", "Biotech", "Equities"),
    ("TLT", "20Y+ Treasury", "Rates & Credit"),
    ("IEF", "7–10Y Treasury", "Rates & Credit"),
    ("HYG", "High Yield", "Rates & Credit"),
    ("LQD", "Inv. Grade", "Rates & Credit"),
    ("GLD", "Gold", "Commodities & FX"),
    ("UUP", "US Dollar", "Commodities & FX"),
    ("BTC", "Bitcoin", "Crypto"),
    ("ETH", "Ethereum", "Crypto"),
    ("SOL", "Solana", "Crypto"),
]

SECTOR_ETFS: list[tuple[str, str]] = [
    ("XLK", "Technology"),
    ("XLC", "Comm. Services"),
    ("XLY", "Consumer Disc."),
    ("XLF", "Financials"),
    ("XLI", "Industrials"),
    ("XLV", "Health Care"),
    ("XLE", "Energy"),
    ("XLB", "Materials"),
    ("XLP", "Consumer Staples"),
    ("XLU", "Utilities"),
    ("XLRE", "Real Estate"),
]


def compute_return_pct(latest: float | None, prior: float | None) -> float | None:
    if latest is None or prior is None or prior <= 0:
        return None
    return round(((float(latest) / float(prior)) - 1.0) * 100.0, 2)


def build_market_narrative(
    *,
    tape_by_ticker: Mapping[str, Mapping[str, Any]],
    breadth: Mapping[str, Any],
    sectors: Sequence[Mapping[str, Any]],
    themes: Sequence[Mapping[str, Any]],
    macro: Mapping[str, Any],
    cftc_extremes: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Synthesizes a concise, plain-English headline + 3 investor bullets strictly from live numbers."""
    spy = tape_by_ticker.get("SPY") or {}
    qqq = tape_by_ticker.get("QQQ") or {}
    iwm = tape_by_ticker.get("IWM") or {}
    spy_1d = spy.get("ret_1d")
    qqq_1d = qqq.get("ret_1d")
    iwm_1d = iwm.get("ret_1d")

    if spy_1d is None:
        headline = "Market Tape Loading"
    elif spy_1d >= 1.25:
        headline = "Broad Risk-On Rally"
    elif spy_1d >= 0.35:
        headline = "Constructive Risk-On Advance"
    elif spy_1d <= -1.25:
        headline = "Broad Risk-Off Selloff"
    elif spy_1d <= -0.35:
        headline = "Defensive Pullback Underway"
    else:
        headline = "Mixed / Rotational Tape"

    bullets: list[dict[str, str]] = []

    # 1. Tape & Breadth
    idx_bits = []
    for sym, val in (("SPY", spy_1d), ("QQQ", qqq_1d), ("IWM", iwm_1d)):
        if val is not None:
            idx_bits.append(f"{sym} {val:+.2f}%")
    adv_pct = breadth.get("adv_pct")
    a200 = breadth.get("above_200d_pct")
    sec_1d = [s for s in sectors if s.get("ret_1d") is not None]
    sec_1d.sort(key=lambda x: float(x["ret_1d"]), reverse=True)
    sec_note = ""
    if len(sec_1d) >= 2:
        sec_note = (
            f" Leadership in {sec_1d[0]['name']} ({sec_1d[0]['ret_1d']:+.2f}%) & "
            f"{sec_1d[1]['name']} ({sec_1d[1]['ret_1d']:+.2f}%); "
            f"lagging: {sec_1d[-1]['name']} ({sec_1d[-1]['ret_1d']:+.2f}%)."
        )
    tape_line = ", ".join(idx_bits) if idx_bits else "Index bars syncing"
    breadth_line = f" with {adv_pct:.0f}% of covered equities advancing" if adv_pct is not None else ""
    trend_line = f" ({a200:.0f}% above 200D SMA)" if a200 is not None else ""
    bullets.append({"label": "Tape & Breadth", "text": f"{tape_line}{breadth_line}{trend_line}.{sec_note}"})

    # 2. Key Themes
    th_1d = [t for t in themes if t.get("ret_1d") is not None]
    th_1d.sort(key=lambda x: float(x["ret_1d"]), reverse=True)
    if len(th_1d) >= 2:
        top1, top2, lag = th_1d[0], th_1d[1], th_1d[-1]
        bullets.append(
            {
                "label": "Theme Rotation",
                "text": (
                    f"Strongest themes: {top1['name']} ({top1['ret_1d']:+.2f}% 1D, {top1.get('ret_1m') or 0:+.1f}% 1M) "
                    f"and {top2['name']} ({top2['ret_1d']:+.2f}% 1D). "
                    f"Laggard: {lag['name']} ({lag['ret_1d']:+.2f}% 1D)."
                ),
            }
        )

    # 3. Macro, Credit & Positioning
    reg_lbl = macro.get("regime_label_human") or "Normal"
    hy = macro.get("hy_oas_pct")
    hy60 = macro.get("hy_oas_chg_60d")
    vix = macro.get("vix")
    d10 = macro.get("dgs10")
    mbits = [f"Regime: {reg_lbl}"]
    if hy is not None:
        chg_txt = f" ({hy60 * 100:+.0f} bps/60D)" if hy60 is not None else ""
        mbits.append(f"HY OAS {hy:.2f}%{chg_txt}")
    if d10 is not None:
        mbits.append(f"10Y UST {d10:.2f}%")
    if vix is not None:
        mbits.append(f"VIX {vix:.1f}")
    cftc_bit = ""
    if cftc_extremes:
        ex = cftc_extremes[0]
        cftc_bit = f" CFTC crowding alert: {ex['contract_code']} at {ex['pctile_3y']:.0f}th 3Y pctile."
    bullets.append({"label": "Macro & Credit", "text": " · ".join(mbits) + "." + cftc_bit})

    return {"headline": headline, "bullets": bullets}


def fetch_market_overview(db: Database) -> dict[str, Any]:
    """Assembles the 1-page Market Overview payload directly from Postgres."""
    ytd_start = date(date.today().year, 1, 1)

    with db.connection() as conn:
        # 1. Single fast windowed scan over last 210 trading days for ALL active companies + ETFs
        perf_rows = conn.execute(
            """
            WITH ranked AS (
                SELECT
                    b.company_id,
                    b.ts::date AS dt,
                    b.close::float8 AS close,
                    ROW_NUMBER() OVER (PARTITION BY b.company_id ORDER BY b.ts DESC) AS rn
                FROM market_bars_1m b
                JOIN companies c ON c.id = b.company_id
                WHERE c.is_active = TRUE
                  AND b.ts >= now() - INTERVAL '400 days'
                  AND b.close > 0
            ),
            ytd_base AS (
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS ytd_px
                FROM market_bars_1m
                WHERE ts >= %s::date - INTERVAL '7 days' AND ts < %s::date + INTERVAL '1 day' AND close > 0
                ORDER BY company_id, ts DESC
            )
            SELECT
                c.id AS company_id,
                c.ticker,
                c.name,
                COALESCE(c.sector, 'Unknown') AS sector,
                c.is_etf,
                MAX(r.dt) FILTER (WHERE r.rn = 1) AS latest_date,
                MAX(r.close) FILTER (WHERE r.rn = 1) AS px_now,
                MAX(r.close) FILTER (WHERE r.rn = 2) AS px_1d,
                MAX(r.close) FILTER (WHERE r.rn = 6) AS px_5d,
                MAX(r.close) FILTER (WHERE r.rn = 22) AS px_1m,
                AVG(r.close) FILTER (WHERE r.rn <= 50) AS sma_50,
                AVG(r.close) FILTER (WHERE r.rn <= 200) AS sma_200,
                COUNT(*) FILTER (WHERE r.rn <= 200) AS bars_200,
                yb.ytd_px
            FROM companies c
            JOIN ranked r ON r.company_id = c.id AND r.rn <= 200
            LEFT JOIN ytd_base yb ON yb.company_id = c.id
            WHERE c.is_active = TRUE
            GROUP BY c.id, c.ticker, c.name, c.sector, c.is_etf, yb.ytd_px
            """,
            (ytd_start, ytd_start),
        ).fetchall()

        # 2. Latest consensus sentiment per ticker (for thematic desk conviction overlay)
        verdict_rows = conn.execute(
            """
            SELECT
                c.ticker,
                COUNT(*) FILTER (WHERE fv.desk_code <> 'bear_critic') AS desks,
                AVG(
                    CASE fv.stance
                        WHEN 2 THEN 1.0 WHEN 1 THEN 0.78 WHEN -1 THEN -0.78 WHEN -2 THEN -1.0 ELSE 0.0
                    END
                )::float8 AS avg_tilt
            FROM v_latest_fresh_verdicts fv
            JOIN companies c ON c.id = fv.company_id
            WHERE c.is_active = TRUE AND NOT c.is_etf
            GROUP BY c.ticker
            """
        ).fetchall()

        # 3. Latest macro regime & FRED readings
        mr_row = conn.execute(
            """
            SELECT obs_date, regime_label, spread_phase, hy_oas_pct, hy_oas_chg_20d, hy_oas_chg_60d,
                   vix, dgs10, yield_curve_10y2y, fed_funds, nfci, capitulation_index, summary
            FROM macro_regime_daily
            ORDER BY obs_date DESC
            LIMIT 1
            """
        ).fetchone()

        # 4. CFTC COT weekly crowding (latest row per contract)
        cftc_rows = conn.execute(
            """
            SELECT DISTINCT ON (symbol_alias)
                   symbol_alias AS contract_code,
                   report_date,
                   lev_money_net AS net_noncommercial,
                   lev_net_3y_pctile::float8 AS pctile_3y
            FROM cftc_cot_weekly
            ORDER BY symbol_alias, report_date DESC
            """
        ).fetchall()

        # 5. FINRA dark-pool short volume surges (latest date, z >= 1.8)
        finra_rows = conn.execute(
            """
            WITH latest_dt AS (SELECT MAX(trade_date) AS dt FROM finra_short_volume_daily)
            SELECT c.ticker, c.sector, f.trade_date,
                   ROUND(f.short_vol_ratio_pct::numeric, 1)::float8 AS short_ratio_pct,
                   ROUND(f.ratio_zscore::numeric, 2)::float8 AS z_score
            FROM finra_short_volume_daily f
            JOIN latest_dt ld ON f.trade_date = ld.dt
            JOIN companies c ON c.id = f.company_id
            WHERE f.ratio_zscore >= 1.8
            ORDER BY f.ratio_zscore DESC
            LIMIT 6
            """
        ).fetchall()

        # 6. Upcoming catalysts (next 10 days) + Tier-1 US Macro Releases (next 21 days)
        cat_rows = conn.execute(
            """
            SELECT DISTINCT ON (c.ticker, ce.event_date, ce.event_type)
                   c.ticker, c.sector, ce.event_type, ce.event_date, ce.title, ce.is_binary
            FROM corporate_events ce
            JOIN companies c ON c.id = ce.company_id
            WHERE ce.event_date >= CURRENT_DATE
              AND ce.event_date <= CURRENT_DATE + INTERVAL '10 days'
              AND c.is_active = TRUE
            ORDER BY c.ticker, ce.event_date ASC, ce.event_type, ce.is_binary DESC
            LIMIT 10
            """
        ).fetchall()

        macro_cal_rows = conn.execute(
            """
            SELECT event_date, title, is_binary, payload
            FROM corporate_events
            WHERE event_type = 'macro'
              AND event_date >= CURRENT_DATE
              AND event_date <= CURRENT_DATE + INTERVAL '21 days'
            ORDER BY event_date ASC, is_binary DESC, id ASC
            LIMIT 12
            """
        ).fetchall()

        from bfc.ops.macro_strategist import fetch_latest_macro_strategist_brief

        macro_strategist = fetch_latest_macro_strategist_brief(conn)

    by_ticker: dict[str, dict[str, Any]] = {}
    eq_rows: list[dict[str, Any]] = []
    latest_tape_date: date | None = None

    for r in perf_rows:
        tkr = str(r["ticker"]).upper()
        px = r["px_now"]
        r1d = compute_return_pct(px, r["px_1d"])
        r5d = compute_return_pct(px, r["px_5d"])
        r1m = compute_return_pct(px, r["px_1m"])
        rytd = compute_return_pct(px, r["ytd_px"])
        dt = r["latest_date"]
        if dt and (latest_tape_date is None or dt > latest_tape_date):
            latest_tape_date = dt
        item = {
            "ticker": tkr,
            "name": r["name"],
            "sector": r["sector"],
            "is_etf": bool(r["is_etf"]),
            "price": round(float(px), 2) if px is not None else None,
            "ret_1d": r1d,
            "ret_5d": r5d,
            "ret_1m": r1m,
            "ret_ytd": rytd,
            "above_50d": bool(px and r["sma_50"] and float(px) > float(r["sma_50"])),
            "above_200d": bool(px and r["sma_200"] and int(r["bars_200"] or 0) >= 150 and float(px) > float(r["sma_200"])),
            "has_200d": bool(int(r["bars_200"] or 0) >= 150),
        }
        by_ticker[tkr] = item
        if not item["is_etf"] and item["sector"] != "Crypto":
            eq_rows.append(item)

    verdict_by_tkr = {str(v["ticker"]).upper(): dict(v) for v in verdict_rows}

    # Build Cross-Asset Tape
    tape: list[dict[str, Any]] = []
    tape_by_ticker: dict[str, dict[str, Any]] = {}
    for sym, label, group in CROSS_ASSET_TAPE:
        info = by_ticker.get(sym)
        if not info:
            continue
        entry = {
            "ticker": sym,
            "label": label,
            "group": group,
            "price": info["price"],
            "ret_1d": info["ret_1d"],
            "ret_5d": info["ret_5d"],
            "ret_1m": info["ret_1m"],
            "ret_ytd": info["ret_ytd"],
        }
        tape.append(entry)
        tape_by_ticker[sym] = entry

    # Build 11 S&P Sector Rotation
    sectors: list[dict[str, Any]] = []
    for sym, name in SECTOR_ETFS:
        info = by_ticker.get(sym)
        if not info:
            continue
        sectors.append(
            {
                "ticker": sym,
                "name": name,
                "price": info["price"],
                "ret_1d": info["ret_1d"],
                "ret_5d": info["ret_5d"],
                "ret_1m": info["ret_1m"],
                "ret_ytd": info["ret_ytd"],
            }
        )
    sectors.sort(key=lambda x: float(x["ret_1d"] if x["ret_1d"] is not None else -999), reverse=True)

    # Universe Breadth & Top Movers
    with_1d = [e for e in eq_rows if e["ret_1d"] is not None]
    adv = sum(1 for e in with_1d if float(e["ret_1d"]) > 0.05)
    dec = sum(1 for e in with_1d if float(e["ret_1d"]) < -0.05)
    unch = len(with_1d) - adv - dec
    n_tot = len(with_1d)
    with_200 = [e for e in eq_rows if e["has_200d"]]
    breadth = {
        "total_equities": n_tot,
        "advancing": adv,
        "declining": dec,
        "unchanged": unch,
        "adv_pct": round(100.0 * adv / n_tot, 1) if n_tot else None,
        "above_50d_pct": round(100.0 * sum(1 for e in eq_rows if e["above_50d"]) / len(eq_rows), 1) if eq_rows else None,
        "above_200d_pct": round(100.0 * sum(1 for e in with_200 if e["above_200d"]) / len(with_200), 1) if with_200 else None,
    }
    sorted_movers = sorted(with_1d, key=lambda x: float(x["ret_1d"]), reverse=True)
    top_gainers = [
        {"ticker": e["ticker"], "name": e["name"], "sector": e["sector"], "price": e["price"], "ret_1d": e["ret_1d"], "ret_5d": e["ret_5d"]}
        for e in sorted_movers[:6]
    ]
    top_losers = [
        {"ticker": e["ticker"], "name": e["name"], "sector": e["sector"], "price": e["price"], "ret_1d": e["ret_1d"], "ret_5d": e["ret_5d"]}
        for e in reversed(sorted_movers[-6:])
    ]

    # Build 8 Institutional Market Themes (live SIP performance + Bud Fox desk conviction)
    themes: list[dict[str, Any]] = []
    for b in THEMATIC_BASKETS:
        members = [by_ticker[t] for t in b["tickers"] if t in by_ticker]
        if not members:
            continue

        def _avg_field(fld: str) -> float | None:
            vals = [float(m[fld]) for m in members if m.get(fld) is not None]
            return round(sum(vals) / len(vals), 2) if vals else None

        tilts = [float(verdict_by_tkr[m["ticker"]]["avg_tilt"]) for m in members if m["ticker"] in verdict_by_tkr and verdict_by_tkr[m["ticker"]].get("avg_tilt") is not None]
        avg_tilt = round(100.0 * (sum(tilts) / len(tilts)), 1) if tilts else 0.0
        bull_n = sum(1 for x in tilts if x >= 0.12)
        bear_n = sum(1 for x in tilts if x <= -0.12)
        stance = "BULLISH" if avg_tilt >= 15 else ("BEARISH" if avg_tilt <= -15 else "MIXED")

        mem_sorted = sorted([m for m in members if m.get("ret_1d") is not None], key=lambda x: float(x["ret_1d"]), reverse=True)
        adv_m = sum(1 for m in mem_sorted if float(m["ret_1d"]) > 0)
        themes.append(
            {
                "code": b["code"],
                "ticker_tag": b["ticker_tag"],
                "name": b["name"],
                "tagline": b["tagline"],
                "members_count": len(members),
                "advancing_count": adv_m,
                "ret_1d": _avg_field("ret_1d"),
                "ret_5d": _avg_field("ret_5d"),
                "ret_1m": _avg_field("ret_1m"),
                "ret_ytd": _avg_field("ret_ytd"),
                "desk_tilt": avg_tilt,
                "desk_stance": stance,
                "bull_members": bull_n,
                "bear_members": bear_n,
                "leaders": [{"ticker": m["ticker"], "ret_1d": m["ret_1d"], "price": m["price"]} for m in mem_sorted[:3]],
                "laggard": {"ticker": mem_sorted[-1]["ticker"], "ret_1d": mem_sorted[-1]["ret_1d"]} if mem_sorted else None,
            }
        )
    themes.sort(key=lambda x: float(x["ret_1d"] if x["ret_1d"] is not None else -999), reverse=True)

    # Macro & Positioning
    reg_code = (
        classify_macro_regime(
            spread_phase=mr_row["spread_phase"],
            hy_oas_pct=mr_row["hy_oas_pct"],
            hy_oas_chg_60d=mr_row["hy_oas_chg_60d"],
            capitulation_index=mr_row["capitulation_index"],
        )
        if mr_row
        else "expansion_calm"
    )
    macro_out = {
        "obs_date": str(mr_row["obs_date"]) if mr_row else None,
        "regime_code": reg_code,
        "regime_label_human": REGIME_LABELS.get(reg_code, reg_code),
        "spread_phase": mr_row["spread_phase"] if mr_row else None,
        "hy_oas_pct": round(float(mr_row["hy_oas_pct"]), 2) if (mr_row and mr_row["hy_oas_pct"] is not None) else None,
        "hy_oas_chg_60d": round(float(mr_row["hy_oas_chg_60d"]), 2) if (mr_row and mr_row["hy_oas_chg_60d"] is not None) else None,
        "vix": round(float(mr_row["vix"]), 1) if (mr_row and mr_row["vix"] is not None) else None,
        "dgs10": round(float(mr_row["dgs10"]), 2) if (mr_row and mr_row["dgs10"] is not None) else None,
        "yield_curve_10y2y": round(float(mr_row["yield_curve_10y2y"]), 2) if (mr_row and mr_row["yield_curve_10y2y"] is not None) else None,
        "fed_funds": round(float(mr_row["fed_funds"]), 2) if (mr_row and mr_row["fed_funds"] is not None) else None,
        "capitulation_index": round(float(mr_row["capitulation_index"]), 1) if (mr_row and mr_row["capitulation_index"] is not None) else None,
    }

    cftc_list = [
        {
            "contract_code": r["contract_code"],
            "report_date": str(r["report_date"]),
            "net_noncommercial": int(r["net_noncommercial"]) if r["net_noncommercial"] is not None else None,
            "pctile_3y": round(float(r["pctile_3y"]), 1) if r["pctile_3y"] is not None else None,
            "crowding_flag": (
                "crowded_long"
                if (r["pctile_3y"] is not None and float(r["pctile_3y"]) >= 85.0)
                else ("crowded_short" if (r["pctile_3y"] is not None and float(r["pctile_3y"]) <= 15.0) else "neutral")
            ),
        }
        for r in cftc_rows
    ]
    cftc_extremes = sorted(
        [c for c in cftc_list if c["pctile_3y"] is not None and (c["pctile_3y"] >= 85.0 or c["pctile_3y"] <= 15.0)],
        key=lambda x: abs(float(x["pctile_3y"]) - 50.0),
        reverse=True,
    )

    narrative = build_market_narrative(
        tape_by_ticker=tape_by_ticker,
        breadth=breadth,
        sectors=sectors,
        themes=themes,
        macro=macro_out,
        cftc_extremes=cftc_extremes,
    )

    return {
        "as_of_date": latest_tape_date.isoformat() if latest_tape_date else None,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "narrative": narrative,
        "macro": macro_out,
        "macro_strategist": macro_strategist,
        "upcoming_macro_calendar": [
            {
                "event_date": str(r["event_date"]),
                "title": r["title"],
                "is_binary": bool(r["is_binary"]),
                "category": (r["payload"] or {}).get("category") if isinstance(r["payload"], dict) else "Macro",
                "estimate": (r["payload"] or {}).get("estimate") if isinstance(r["payload"], dict) else None,
                "previous": (r["payload"] or {}).get("previous") if isinstance(r["payload"], dict) else None,
            }
            for r in macro_cal_rows
        ],
        "breadth": breadth,
        "tape": tape,
        "sectors": sectors,
        "themes": themes,
        "top_gainers": top_gainers,
        "top_losers": top_losers,
        "cftc_positioning": cftc_list,
        "finra_short_surges": [
            {
                "ticker": r["ticker"],
                "sector": r["sector"],
                "trade_date": str(r["trade_date"]),
                "short_ratio_pct": r["short_ratio_pct"],
                "z_score": r["z_score"],
            }
            for r in finra_rows
        ],
        "upcoming_catalysts": [
            {
                "ticker": r["ticker"],
                "sector": r["sector"],
                "event_type": r["event_type"],
                "event_date": str(r["event_date"]),
                "title": r["title"],
                "is_binary": bool(r["is_binary"]),
            }
            for r in cat_rows
        ],
    }
