"""Tier-1 Dataset #2: FINRA Reg SHO Daily Short Volume + CFTC Weekly COT Positioning ($0 Primary US Regulatory).

Sources:
  1. FINRA Reg SHO Daily Consolidated Short Sale Volume (`cdn.finra.org/equity/regsho/daily/CNMSshvolYYYYMMDD.txt`):
     Tracks daily off-exchange short-sale share of total volume across all ~700 equities + 20D build/cover z-scores.
  2. CFTC Official Socrata Open Data API (`publicreporting.cftc.gov/resource/gpe5-46if.json` & `72hh-3qpy.json`):
     5-year weekly Leveraged Money / Managed Money positioning + 3-year crowding percentiles across 8 macro benchmarks
     (S&P 500, Nasdaq-100, 10Y Treasury, VIX, Bitcoin, Ether, Gold, WTI Crude) to measure capitulation & crowding.
"""

from __future__ import annotations

import logging
import math
from datetime import date, timedelta
from typing import Any

import httpx

from bfc.db import Database

logger = logging.getLogger("bfc.ingest.positioning")

FINRA_URL_TMPL = "https://cdn.finra.org/equity/regsho/daily/CNMSshvol{yyyymmdd}.txt"

CFTC_TFF_URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
CFTC_COMM_URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"

CFTC_BENCHMARKS: list[dict[str, str]] = [
    {"code": "13874A", "alias": "ES", "asset_class": "equity_index", "feed": "tff"},
    {"code": "209742", "alias": "NQ", "asset_class": "equity_index", "feed": "tff"},
    {"code": "043602", "alias": "ZN_10Y", "asset_class": "rates", "feed": "tff"},
    {"code": "1170E1", "alias": "VIX", "asset_class": "volatility", "feed": "tff"},
    {"code": "133741", "alias": "BTC", "asset_class": "crypto", "feed": "tff"},
    {"code": "146021", "alias": "ETH", "asset_class": "crypto", "feed": "tff"},
    {"code": "088691", "alias": "GOLD", "asset_class": "commodities", "feed": "comm"},
    {"code": "067411", "alias": "WTI", "asset_class": "commodities", "feed": "comm"},
]


def _recent_weekdays(n: int) -> list[date]:
    days: list[date] = []
    cur = date.today()
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    return days


def ingest_finra_short_volume(db: Database, *, trading_days: int = 45) -> dict[str, Any]:
    """Downloads FINRA Reg SHO daily short volume files for recent weekdays and computes 20D z-scores."""
    with db.connection() as conn:
        comps = conn.execute(
            "SELECT id, ticker FROM companies WHERE is_active = true AND sector <> 'Crypto'"
        ).fetchall()
        ticker_to_cid = {str(c["ticker"]).upper(): int(c["id"]) for c in comps}
        existing_dates = {
            r["trade_date"]
            for r in conn.execute("SELECT DISTINCT trade_date FROM finra_short_volume_daily").fetchall()
        }

    target_dates = [d for d in _recent_weekdays(max(5, trading_days)) if d not in existing_dates]
    days_fetched = 0
    rows_upserted = 0

    with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        for d in target_dates:
            url = FINRA_URL_TMPL.format(yyyymmdd=d.strftime("%Y%m%d"))
            try:
                r = client.get(url)
                if r.status_code != 200 or "Symbol|ShortVolume" not in r.text[:160]:
                    continue
                batch: list[tuple[Any, ...]] = []
                for line in r.text.splitlines()[1:]:
                    parts = line.split("|")
                    if len(parts) < 5:
                        continue
                    sym = parts[1].strip().upper()
                    cid = ticker_to_cid.get(sym)
                    if not cid:
                        continue
                    try:
                        sh_vol = int(round(float(parts[2] or 0)))
                        ex_vol = int(round(float(parts[3] or 0)))
                        tot_vol = int(round(float(parts[4] or 0)))
                    except ValueError:
                        continue
                    if tot_vol <= 0:
                        continue
                    ratio = round(100.0 * sh_vol / tot_vol, 2)
                    batch.append((cid, sym, d, sh_vol, ex_vol, tot_vol, min(100.0, ratio)))

                if batch:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO finra_short_volume_daily (
                                    company_id, ticker, trade_date, short_volume,
                                    short_exempt_volume, total_volume, short_vol_ratio_pct
                                )
                                VALUES (%s,%s,%s,%s,%s,%s,%s)
                                ON CONFLICT (company_id, trade_date) DO UPDATE SET
                                    short_volume = EXCLUDED.short_volume,
                                    short_exempt_volume = EXCLUDED.short_exempt_volume,
                                    total_volume = EXCLUDED.total_volume,
                                    short_vol_ratio_pct = EXCLUDED.short_vol_ratio_pct
                                """,
                                batch,
                            )
                        conn.commit()
                    days_fetched += 1
                    rows_upserted += len(batch)
            except Exception as exc:  # noqa: BLE001
                logger.debug("FINRA Reg SHO skip %s: %s", d, exc)

    # Recompute rolling 20D average & z-score cleanly in SQL across recent 30 days
    if rows_upserted > 0:
        with db.connection() as conn:
            conn.execute(
                """
                WITH stats AS (
                    SELECT company_id, trade_date, short_vol_ratio_pct,
                           AVG(short_vol_ratio_pct) OVER w AS avg20,
                           STDDEV_SAMP(short_vol_ratio_pct) OVER w AS sd20
                    FROM finra_short_volume_daily
                    WHERE trade_date >= CURRENT_DATE - 90
                    WINDOW w AS (
                        PARTITION BY company_id ORDER BY trade_date
                        ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
                    )
                )
                UPDATE finra_short_volume_daily f
                SET ratio_20d_avg = ROUND(s.avg20::numeric, 2),
                    ratio_zscore = CASE
                        WHEN s.sd20 IS NOT NULL AND s.sd20 > 0.25
                        THEN ROUND(((f.short_vol_ratio_pct - s.avg20) / s.sd20)::numeric, 2)
                        ELSE 0
                    END
                FROM stats s
                WHERE f.company_id = s.company_id
                  AND f.trade_date = s.trade_date
                  AND s.avg20 IS NOT NULL
                """
            )
            conn.commit()

    return {"trading_days_fetched": days_fetched, "rows_upserted": rows_upserted, "skipped_existing_days": len(existing_dates)}


def _compute_percentile_rank(val: float, window: list[float]) -> float | None:
    if len(window) < 12:
        return None
    below = sum(1 for x in window if x <= val)
    return round(100.0 * below / len(window), 1)


def ingest_cftc_cot_weekly(db: Database, *, weeks: int = 260) -> dict[str, Any]:
    """Ingests 5-year weekly CFTC Commitments of Traders across 8 core macro/crypto futures."""
    total_rows = 0
    latest_dates: dict[str, str] = {}

    with httpx.Client(timeout=25.0, follow_redirects=True, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        for spec in CFTC_BENCHMARKS:
            code = spec["code"]
            alias = spec["alias"]
            asset_class = spec["asset_class"]
            is_tff = spec["feed"] == "tff"
            url = CFTC_TFF_URL if is_tff else CFTC_COMM_URL
            try:
                r = client.get(
                    url,
                    params={
                        "$where": f"cftc_contract_market_code='{code}'",
                        "$order": "report_date_as_yyyy_mm_dd DESC",
                        "$limit": max(20, min(400, weeks)),
                    },
                )
                if r.status_code != 200:
                    continue
                raw_rows = r.json() or []
                if not raw_rows:
                    continue

                parsed: list[dict[str, Any]] = []
                for x in raw_rows:
                    rdate_raw = str(x.get("report_date_as_yyyy_mm_dd") or "")[:10]
                    try:
                        rdate = date.fromisoformat(rdate_raw)
                    except ValueError:
                        continue
                    oi = int(float(x.get("open_interest_all") or 0))
                    if is_tff:
                        l_long = int(float(x.get("lev_money_positions_long") or 0))
                        l_short = int(float(x.get("lev_money_positions_short") or 0))
                        am_net = int(float(x.get("asset_mgr_positions_long") or 0)) - int(float(x.get("asset_mgr_positions_short") or 0))
                        dl_net = int(float(x.get("dealer_positions_long_all") or 0)) - int(float(x.get("dealer_positions_short_all") or 0))
                    else:
                        l_long = int(float(x.get("m_money_positions_long_all") or 0))
                        l_short = int(float(x.get("m_money_positions_short_all") or 0))
                        am_net = int(float(x.get("other_rept_positions_long") or 0)) - int(float(x.get("other_rept_positions_short") or 0))
                        dl_net = int(float(x.get("prod_merc_positions_long") or 0)) - int(float(x.get("prod_merc_positions_short") or 0))
                    l_net = l_long - l_short
                    net_pct = round(100.0 * l_net / oi, 2) if oi > 0 else 0.0
                    parsed.append(
                        {
                            "contract_code": code,
                            "report_date": rdate,
                            "contract_name": str(x.get("market_and_exchange_names") or alias),
                            "symbol_alias": alias,
                            "asset_class": asset_class,
                            "open_interest": oi,
                            "lev_money_long": l_long,
                            "lev_money_short": l_short,
                            "lev_money_net": l_net,
                            "asset_mgr_net": am_net,
                            "dealer_net": dl_net,
                            "net_pct_oi": net_pct,
                        }
                    )

                # Sort chronologically to compute rolling 156-week (3Y) crowding percentile
                parsed.sort(key=lambda p: p["report_date"])
                batch: list[tuple[Any, ...]] = []
                for idx, p in enumerate(parsed):
                    win = [float(parsed[j]["net_pct_oi"]) for j in range(max(0, idx - 155), idx + 1)]
                    pctile = _compute_percentile_rank(float(p["net_pct_oi"]), win)
                    batch.append(
                        (
                            p["contract_code"],
                            p["report_date"],
                            p["contract_name"],
                            p["symbol_alias"],
                            p["asset_class"],
                            p["open_interest"],
                            p["lev_money_long"],
                            p["lev_money_short"],
                            p["lev_money_net"],
                            p["asset_mgr_net"],
                            p["dealer_net"],
                            p["net_pct_oi"],
                            pctile,
                        )
                    )

                with db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO cftc_cot_weekly (
                                contract_code, report_date, contract_name, symbol_alias, asset_class,
                                open_interest, lev_money_long, lev_money_short, lev_money_net,
                                asset_mgr_net, dealer_net, net_pct_oi, lev_net_3y_pctile
                            )
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (contract_code, report_date) DO UPDATE SET
                                open_interest = EXCLUDED.open_interest,
                                lev_money_long = EXCLUDED.lev_money_long,
                                lev_money_short = EXCLUDED.lev_money_short,
                                lev_money_net = EXCLUDED.lev_money_net,
                                asset_mgr_net = EXCLUDED.asset_mgr_net,
                                dealer_net = EXCLUDED.dealer_net,
                                net_pct_oi = EXCLUDED.net_pct_oi,
                                lev_net_3y_pctile = EXCLUDED.lev_net_3y_pctile
                            """,
                            batch,
                        )
                    conn.commit()
                total_rows += len(batch)
                latest_dates[alias] = str(parsed[-1]["report_date"])
            except Exception as exc:  # noqa: BLE001
                logger.warning("CFTC COT error for %s (%s): %s", alias, code, exc)

    return {"contracts": len(latest_dates), "rows_upserted": total_rows, "latest_report_dates": latest_dates}
