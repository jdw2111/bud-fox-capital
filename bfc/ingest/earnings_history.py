"""Historical Quarterly Earnings Surprises & Beat/Miss Streak Ingestor ($0).

Collects multi-year quarterly EPS actual vs. consensus estimates (Yahoo yfinance
`earnings_dates` + FMP fallback when configured) and computes consecutive
beat/miss streaks for PEAD (Post-Earnings Announcement Drift) modeling.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.earnings_history")


def compute_beat_streaks(records_asc: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Annotates chronologically sorted earnings records with signed consecutive beat/miss streaks.

    Positive streak (+4) = 4 consecutive EPS beats; negative (-3) = 3 consecutive misses.
    """
    streak = 0
    out: list[dict[str, Any]] = []
    for rec in records_asc:
        r = dict(rec)
        act = r.get("eps_actual")
        est = r.get("eps_estimate")
        surp = r.get("eps_surprise_pct")
        if surp is None and act is not None and est is not None and abs(float(est)) > 1e-6:
            surp = round(((float(act) - float(est)) / abs(float(est))) * 100.0, 3)
            r["eps_surprise_pct"] = surp

        if act is not None and est is not None:
            diff = float(act) - float(est)
            if diff > 1e-6:
                streak = streak + 1 if streak > 0 else 1
            elif diff < -1e-6:
                streak = streak - 1 if streak < 0 else -1
            else:
                streak = 0
        r["beat_streak"] = streak
        out.append(r)
    return out


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else round(f, 4)
    except (TypeError, ValueError):
        return None


def _fetch_yfinance_earnings(ticker: str, limit: int = 16) -> list[dict[str, Any]]:
    import yfinance as yf

    t = yf.Ticker(ticker)
    df = t.get_earnings_dates(limit=limit)
    if df is None or df.empty:
        return []
    recs: list[dict[str, Any]] = []
    for ts, row in df.iterrows():
        act = _safe_float(row.get("Reported EPS"))
        est = _safe_float(row.get("EPS Estimate"))
        surp = _safe_float(row.get("Surprise(%)"))
        if act is None:
            continue  # skip future unreported dates
        dt_str = str(ts)[:10]
        recs.append(
            {
                "reported_date": dt_str,
                "fiscal_quarter": f"Q{((int(dt_str[5:7]) - 1) // 3) + 1}-{dt_str[:4]}",
                "eps_actual": act,
                "eps_estimate": est,
                "eps_surprise_pct": surp,
                "rev_actual_usd": None,
                "rev_estimate_usd": None,
                "rev_surprise_pct": None,
                "source": "yfinance",
            }
        )
    recs.sort(key=lambda x: x["reported_date"])
    return compute_beat_streaks(recs)


def _fetch_fmp_earnings(client: httpx.Client, api_key: str, ticker: str, limit: int = 16) -> list[dict[str, Any]]:
    if not api_key:
        return []
    try:
        resp = client.get(
            "https://financialmodelingprep.com/stable/earnings",
            params={"symbol": ticker, "limit": limit, "apikey": api_key},
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        if not isinstance(data, list):
            return []
        recs: list[dict[str, Any]] = []
        for item in data:
            dt = str(item.get("date") or "")[:10]
            act = _safe_float(item.get("epsActual"))
            if not dt or act is None:
                continue
            est = _safe_float(item.get("epsEstimated"))
            rev_a = _safe_float(item.get("revenueActual"))
            rev_e = _safe_float(item.get("revenueEstimated"))
            rev_s = (
                round(((rev_a - rev_e) / abs(rev_e)) * 100.0, 3)
                if (rev_a is not None and rev_e is not None and abs(rev_e) > 1.0)
                else None
            )
            recs.append(
                {
                    "reported_date": dt,
                    "fiscal_quarter": f"Q{((int(dt[5:7]) - 1) // 3) + 1}-{dt[:4]}",
                    "eps_actual": act,
                    "eps_estimate": est,
                    "eps_surprise_pct": None,
                    "rev_actual_usd": rev_a,
                    "rev_estimate_usd": rev_e,
                    "rev_surprise_pct": rev_s,
                    "source": "fmp",
                }
            )
        recs.sort(key=lambda x: x["reported_date"])
        return compute_beat_streaks(recs)
    except Exception:  # noqa: BLE001
        return []


def ingest_earnings_history(
    settings: Settings,
    db: Database,
    *,
    limit: int = 750,
    quarters: int = 16,
) -> dict[str, int]:
    """Backfills multi-year quarterly earnings surprise history across active equities."""
    with db.connection() as conn:
        targets = conn.execute(
            """
            SELECT c.id, c.ticker
            FROM companies c
            LEFT JOIN LATERAL (
                SELECT count(*) AS cnt FROM earnings_history eh WHERE eh.company_id = c.id
            ) e ON TRUE
            WHERE c.is_active = TRUE AND NOT c.is_etf AND COALESCE(c.sector, '') <> 'Crypto'
            ORDER BY (e.cnt = 0) DESC, COALESCE(c.adv_usd_20d, 0) DESC, c.id ASC
            LIMIT %s
            """,
            (int(limit),),
        ).fetchall()

    ok = err = rows_saved = 0
    fmp_key = getattr(settings, "fmp_api_key", "") or ""

    with httpx.Client(timeout=15.0) as client:
        for idx, row in enumerate(targets, 1):
            cid, ticker = int(row["id"]), str(row["ticker"])
            try:
                recs = _fetch_fmp_earnings(client, fmp_key, ticker, limit=quarters)
                if not recs:
                    recs = _fetch_yfinance_earnings(ticker, limit=quarters)
                if recs:
                    batch = [
                        (
                            cid,
                            r["reported_date"],
                            r["fiscal_quarter"],
                            r["eps_actual"],
                            r["eps_estimate"],
                            r["eps_surprise_pct"],
                            r["rev_actual_usd"],
                            r["rev_estimate_usd"],
                            r["rev_surprise_pct"],
                            r["beat_streak"],
                            r["source"],
                        )
                        for r in recs
                    ]
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO earnings_history (
                                    company_id, reported_date, fiscal_quarter, eps_actual, eps_estimate,
                                    eps_surprise_pct, rev_actual_usd, rev_estimate_usd, rev_surprise_pct,
                                    beat_streak, source, updated_at
                                ) VALUES (%s, %s::date, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                                ON CONFLICT (company_id, reported_date) DO UPDATE SET
                                    eps_actual = COALESCE(EXCLUDED.eps_actual, earnings_history.eps_actual),
                                    eps_estimate = COALESCE(EXCLUDED.eps_estimate, earnings_history.eps_estimate),
                                    eps_surprise_pct = COALESCE(EXCLUDED.eps_surprise_pct, earnings_history.eps_surprise_pct),
                                    rev_actual_usd = COALESCE(EXCLUDED.rev_actual_usd, earnings_history.rev_actual_usd),
                                    rev_estimate_usd = COALESCE(EXCLUDED.rev_estimate_usd, earnings_history.rev_estimate_usd),
                                    rev_surprise_pct = COALESCE(EXCLUDED.rev_surprise_pct, earnings_history.rev_surprise_pct),
                                    beat_streak = EXCLUDED.beat_streak,
                                    updated_at = now()
                                """,
                                batch,
                            )
                        conn.commit()
                    rows_saved += len(batch)
                    ok += 1
                if idx % 50 == 0 or idx == len(targets):
                    log.info("Earnings history progress: %d/%d (ok=%d, rows=%d, err=%d)", idx, len(targets), ok, rows_saved, err)
                time.sleep(0.15)
            except Exception as exc:  # noqa: BLE001
                err += 1
                log.debug("Earnings history skip %s: %s", ticker, exc)

    return {"companies_ok": ok, "rows_saved": rows_saved, "errors": err}
