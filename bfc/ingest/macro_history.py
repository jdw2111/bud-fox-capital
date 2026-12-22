"""20-Year FRED Macro Time Series & Daily Regime Classification Ingestor ($0).

Populates `macro_series_daily` (20 years of daily/weekly macro & credit series)
and `macro_regime_daily` (deterministic regime labels: `risk_on`, `tightening`,
`credit_stress`, `recession_watch`) so desks & the Strategy Backtester can measure
cross-cycle regime sensitivity.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.macro_history")

MACRO_HISTORY_SERIES: dict[str, str] = {
    "DGS2": "2Y Treasury Yield",
    "DGS10": "10Y Treasury Yield",
    "T10Y2Y": "10Y-2Y Yield Curve Spread",
    "DFII10": "10Y Real TIPS Yield (%)",
    "T10YIE": "10Y Breakeven Inflation Rate (%)",
    "DFF": "Effective Fed Funds Rate",
    "BAMLC0A0CM": "US IG Corporate OAS (%)",
    "BAMLH0A0HYM2": "US High Yield OAS (%)",
    "BAA10Y": "Moody's Baa Corporate Bond Spread over 10Y Treasury (%)",
    "VIXCLS": "CBOE VIX Index",
    "NFCI": "Chicago Fed National Financial Conditions Index",
    "UNRATE": "US Unemployment Rate (%)",
    "ICSA": "Initial Jobless Claims",
    "CPIAUCSL": "US CPI All Urban Consumers",
    "DTWEXBGS": "Nominal Broad US Dollar Index",
}


def classify_macro_regime(
    *,
    yield_curve: float | None,
    hy_oas: float | None,
    vix: float | None,
    nfci: float | None,
    fed_funds: float | None,
    fed_funds_1y_ago: float | None = None,
) -> tuple[str, str]:
    """Deterministically classifies daily macro state into 4 institutional regimes."""
    yc = yield_curve if yield_curve is not None else 0.5
    oas = hy_oas if hy_oas is not None else 3.8
    vx = vix if vix is not None else 17.0
    fc = nfci if nfci is not None else -0.2
    ff = fed_funds if fed_funds is not None else 3.0
    ff_chg = (ff - fed_funds_1y_ago) if (fed_funds is not None and fed_funds_1y_ago is not None) else 0.0

    # 1. Credit Stress / Acute Shock
    if oas >= 5.5 or vx >= 30.0 or fc >= 0.35:
        return (
            "credit_stress",
            f"Credit/vol stress: HY OAS {oas:.2f}%, VIX {vx:.1f}, NFCI {fc:+.2f}",
        )

    # 2. Recession Watch (deeply inverted curve or deteriorating credit + inverted curve)
    if yc <= -0.25 or (yc <= 0.0 and oas >= 4.5):
        return (
            "recession_watch",
            f"Curve inverted ({yc:+.2f}%), HY OAS {oas:.2f}%, VIX {vx:.1f}",
        )

    # 3. Tightening Cycle (rapidly rising policy rates or restrictive real stance with elevated vol)
    if ff_chg >= 1.0 or (ff >= 4.25 and (yc < 0.35 or vx >= 20.0)):
        return (
            "tightening",
            f"Restrictive policy: Fed Funds {ff:.2f}% (1Y Δ {ff_chg:+.2f}%), 10Y-2Y {yc:+.2f}%",
        )

    # 4. Risk-On Expansion
    return (
        "risk_on",
        f"Benign credit & vol: HY OAS {oas:.2f}%, VIX {vx:.1f}, 10Y-2Y {yc:+.2f}%",
    )


def ingest_fred_macro_history(
    settings: Settings,
    db: Database,
    *,
    years: int = 20,
) -> dict[str, Any]:
    """Downloads up to 20 years of FRED daily/weekly series and computes daily macro regimes."""
    if not settings.fred_api_key:
        raise ValueError("FRED_API_KEY is not configured in .env")

    start_date = (date.today() - timedelta(days=years * 366)).isoformat()
    base_url = "https://api.stlouisfed.org/fred/series/observations"

    series_data: dict[str, dict[str, float]] = {}
    rows_saved = 0

    with httpx.Client(timeout=30.0) as client:
        for sid in MACRO_HISTORY_SERIES:
            try:
                resp = client.get(
                    base_url,
                    params={
                        "series_id": sid,
                        "api_key": settings.fred_api_key,
                        "file_type": "json",
                        "observation_start": start_date,
                        "sort_order": "asc",
                    },
                )
                resp.raise_for_status()
                batch: list[tuple[str, str, float]] = []
                smap: dict[str, float] = {}
                for obs in resp.json().get("observations", []):
                    raw_v = obs.get("value")
                    dt = obs.get("date")
                    if not dt or raw_v in (None, "", "."):
                        continue
                    try:
                        val = float(raw_v)
                    except ValueError:
                        continue
                    smap[dt] = val
                    batch.append((sid, dt, val))

                series_data[sid] = smap
                if batch:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO macro_series_daily (series_id, obs_date, value)
                                VALUES (%s, %s::date, %s)
                                ON CONFLICT (series_id, obs_date) DO UPDATE SET value = EXCLUDED.value
                                """,
                                batch,
                            )
                        conn.commit()
                    rows_saved += len(batch)
            except Exception as exc:  # noqa: BLE001
                log.warning("FRED history skip %s: %s", sid, exc)

    # Build forward-filled daily macro regime table + credit spread velocity & capitulation index
    return recompute_macro_regimes_from_db(
        db,
        series_loaded=len([s for s, m in series_data.items() if m]),
        series_rows_saved=rows_saved,
    )


def recompute_macro_regimes_from_db(
    db: Database,
    *,
    series_loaded: int | None = None,
    series_rows_saved: int = 0,
) -> dict[str, Any]:
    """Computes full daily macro regimes, HY OAS velocity/phase & Capitulation Index from Postgres."""
    from bfc.ops.credit_context import classify_spread_phase, compute_capitulation_index

    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT series_id, obs_date, value
            FROM macro_series_daily
            WHERE series_id IN ('T10Y2Y', 'BAMLH0A0HYM2', 'BAA10Y', 'VIXCLS', 'DFF', 'NFCI', 'DGS10')
            ORDER BY obs_date ASC
            """
        ).fetchall()

        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        spy_stretch: dict[str, float] = {}
        if spy_row:
            sbars = conn.execute(
                "SELECT ts::date AS d, close::float8 AS close FROM market_bars_1m WHERE company_id = %s ORDER BY ts ASC",
                (spy_row["id"],),
            ).fetchall()
            closes = [float(b["close"]) for b in sbars]
            running = 0.0
            for i, b in enumerate(sbars):
                running += closes[i]
                if i >= 200:
                    running -= closes[i - 200]
                    sma200 = running / 200.0
                    if sma200 > 0:
                        spy_stretch[str(b["d"])] = round(((closes[i] / sma200) - 1.0) * 100.0, 2)

    series_data: dict[str, dict[str, float]] = {}
    for r in rows:
        series_data.setdefault(str(r["series_id"]), {})[str(r["obs_date"])] = float(r["value"])

    all_dates = sorted({d for sid in ("T10Y2Y", "BAMLH0A0HYM2", "BAA10Y", "VIXCLS", "DGS10") for d in series_data.get(sid, {})})
    last_val: dict[str, float | None] = {k: None for k in ("T10Y2Y", "BAMLH0A0HYM2", "BAA10Y", "VIXCLS", "DFF", "NFCI", "DGS10")}
    ff_history: list[float] = []
    oas_history: list[float] = []
    last_spy_stretch: float | None = None
    regime_rows: list[tuple[Any, ...]] = []

    for dt in all_dates:
        for k in last_val:
            if dt in series_data.get(k, {}):
                last_val[k] = series_data[k][dt]
        if dt in spy_stretch:
            last_spy_stretch = spy_stretch[dt]

        if last_val["DFF"] is not None:
            ff_history.append(last_val["DFF"])
        ff_1y = ff_history[-251] if len(ff_history) > 250 else None

        # Use exact ICE BofA HY OAS when available; splice 20Y Moody's Baa credit spread (~1.85x) prior to 2024
        oas = last_val["BAMLH0A0HYM2"]
        if oas is None and last_val["BAA10Y"] is not None:
            oas = round(last_val["BAA10Y"] * 1.85, 4)
        chg_20d = chg_60d = peak_1y = None
        if oas is not None:
            oas_history.append(oas)
            if len(oas_history) > 20:
                chg_20d = round(oas - oas_history[-21], 4)
            if len(oas_history) > 60:
                chg_60d = round(oas - oas_history[-61], 4)
            peak_1y = round(max(oas_history[-252:]), 4)

        spread_phase, off_peak = classify_spread_phase(
            hy_oas=oas, chg_20d=chg_20d, chg_60d=chg_60d, peak_1y=peak_1y
        )
        cap_idx = compute_capitulation_index(
            hy_oas=oas,
            off_peak_1y=off_peak,
            vix=last_val["VIXCLS"],
            spy_vs_200d_pct=last_spy_stretch,
            spread_phase=spread_phase,
        )

        label, summary = classify_macro_regime(
            yield_curve=last_val["T10Y2Y"],
            hy_oas=oas,
            vix=last_val["VIXCLS"],
            nfci=last_val["NFCI"],
            fed_funds=last_val["DFF"],
            fed_funds_1y_ago=ff_1y,
        )
        phase_tag = spread_phase.replace("_", " ")
        bps_20 = f"{chg_20d * 100:+.0f}bps/20d" if chg_20d is not None else "n/a"
        full_summary = f"{summary} | Spreads: {phase_tag} ({bps_20}) | CapIdx: {cap_idx:.0f}/100"

        regime_rows.append(
            (
                dt,
                label,
                last_val["T10Y2Y"],
                oas,
                last_val["VIXCLS"],
                last_val["DFF"],
                last_val["NFCI"],
                last_val["DGS10"],
                full_summary,
                chg_20d,
                chg_60d,
                peak_1y,
                off_peak,
                spread_phase,
                cap_idx,
            )
        )

    if regime_rows:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO macro_regime_daily (
                        obs_date, regime_label, yield_curve_10y2y, hy_oas_pct,
                        vix, fed_funds, nfci, dgs10, summary,
                        hy_oas_chg_20d, hy_oas_chg_60d, hy_oas_1y_peak,
                        hy_oas_off_peak, spread_phase, capitulation_index
                    ) VALUES (%s::date, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (obs_date) DO UPDATE SET
                        regime_label = EXCLUDED.regime_label,
                        yield_curve_10y2y = EXCLUDED.yield_curve_10y2y,
                        hy_oas_pct = EXCLUDED.hy_oas_pct,
                        vix = EXCLUDED.vix,
                        fed_funds = EXCLUDED.fed_funds,
                        nfci = EXCLUDED.nfci,
                        dgs10 = EXCLUDED.dgs10,
                        summary = EXCLUDED.summary,
                        hy_oas_chg_20d = EXCLUDED.hy_oas_chg_20d,
                        hy_oas_chg_60d = EXCLUDED.hy_oas_chg_60d,
                        hy_oas_1y_peak = EXCLUDED.hy_oas_1y_peak,
                        hy_oas_off_peak = EXCLUDED.hy_oas_off_peak,
                        spread_phase = EXCLUDED.spread_phase,
                        capitulation_index = EXCLUDED.capitulation_index
                    """,
                    regime_rows,
                )
            conn.commit()

    latest = regime_rows[-1] if regime_rows else None
    return {
        "series_loaded": series_loaded if series_loaded is not None else len(series_data),
        "series_rows_saved": series_rows_saved,
        "regime_days_saved": len(regime_rows),
        "latest_regime": latest[1] if latest else None,
        "latest_spread_phase": latest[13] if latest else None,
        "latest_capitulation_index": latest[14] if latest else None,
        "earliest_date": all_dates[0] if all_dates else None,
        "latest_date": all_dates[-1] if all_dates else None,
    }
