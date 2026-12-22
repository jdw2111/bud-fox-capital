"""Tier-1 Dataset #3: FMP Revenue Geographic/Product Segmentation + Local 10-K Debt Maturity Term-Structure Walls ($0 extra).

Sources:
  1. FMP `/stable/revenue-geographic-segmentation` & `/stable/revenue-product-segmentation` (included in user's FMP plan):
     Captures China/US regional revenue exposure & product-line mix across equities.
  2. Local Primary SEC `10-K` Corpus (`sec_filings` table — $0 LLM, deterministic footnote parser):
     Extracts 5-year contractual debt maturity schedules (2026..2031 + Thereafter) so credit/refi risk
     reflects true term-structure maturity walls (`pct_due_within_24m`, `near_term_wall_flag`).
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

logger = logging.getLogger("bfc.ingest.segments_debt")

FMP_BASE = "https://financialmodelingprep.com/stable"

_MATURITY_ANCHOR_RE = re.compile(
    r"(?:maturities\s+of\s+(?:long[- ]term\s+)?debt|aggregate\s+maturities|scheduled\s+(?:principal\s+)?maturities|future\s+(?:principal\s+)?maturities|principal\s+repayments?\s+of\s+(?:long[- ]term\s+)?debt)",
    re.IGNORECASE,
)
_YEAR_AMT_RE = re.compile(
    r"(?<!\d)(202[5-9]|203[0-5])\b[^\n\r]{0,35}?(?:\$|\s)\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\b"
)
_THEREAFTER_RE = re.compile(
    r"\b(?:thereafter|after\s+203\d|203\d\s+and\s+(?:after|thereafter))\b[^\n\r]{0,35}?(?:\$|\s)\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\b",
    re.IGNORECASE,
)


def parse_debt_maturity_schedule(filing_text: str, filing_year: int) -> dict[str, Any] | None:
    """Deterministically parses a 5-year contractual debt maturity schedule from 10-K text."""
    if not filing_text or len(filing_text) < 500:
        return None

    best_schedule: dict[str, float] = {}
    best_excerpt = ""
    best_unit = "millions"
    best_mult = 1_000_000.0

    for m in _MATURITY_ANCHOR_RE.finditer(filing_text):
        start = max(0, m.start() - 250)
        end = min(len(filing_text), m.end() + 1800)
        window = filing_text[start:end]

        low_win = window.lower()
        if "in billions" in low_win or "($ in billions)" in low_win:
            unit, mult = "billions", 1_000_000_000.0
        elif "in thousands" in low_win or "($ in thousands)" in low_win:
            unit, mult = "thousands", 1_000.0
        else:
            unit, mult = "millions", 1_000_000.0

        found: dict[str, float] = {}
        for ym in _YEAR_AMT_RE.finditer(window):
            yr = int(ym.group(1))
            if yr < filing_year or yr > filing_year + 8:
                continue
            val = float(ym.group(2).replace(",", ""))
            # Ignore stray page numbers or dates
            if val <= 0:
                continue
            if str(yr) not in found:
                found[str(yr)] = round(val * mult, 2)

        if len(found) >= 3:
            th = _THEREAFTER_RE.search(window)
            if th:
                th_val = float(th.group(1).replace(",", ""))
                if th_val > 0:
                    found["thereafter"] = round(th_val * mult, 2)
            if len(found) > len(best_schedule):
                best_schedule = found
                best_excerpt = window[:900].strip()
                best_unit = unit
                best_mult = mult

    if len(best_schedule) < 3:
        return None

    total_usd = sum(best_schedule.values())
    if total_usd <= 0:
        return None

    today_yr = date.today().year
    due_12m = sum(v for k, v in best_schedule.items() if k.isdigit() and int(k) <= today_yr)
    due_24m = sum(v for k, v in best_schedule.items() if k.isdigit() and int(k) <= today_yr + 1)
    due_36m = sum(v for k, v in best_schedule.items() if k.isdigit() and int(k) <= today_yr + 2)
    pct_24m = round(100.0 * due_24m / total_usd, 2)
    return {
        "unit_scale": best_unit,
        "total_scheduled_usd": round(total_usd, 2),
        "due_12m_usd": round(due_12m, 2),
        "due_24m_usd": round(due_24m, 2),
        "due_36m_usd": round(due_36m, 2),
        "pct_due_within_24m": pct_24m,
        "near_term_wall_flag": pct_24m >= 30.0 and due_24m >= 50_000_000.0,
        "maturity_schedule_json": best_schedule,
        "excerpt": best_excerpt,
    }


def extract_debt_maturity_walls_from_10k(db: Database, *, limit_companies: int = 750) -> dict[str, Any]:
    """Scans the latest downloaded 10-K per company locally and extracts contractual debt maturity walls."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (sf.company_id)
                   sf.company_id, c.ticker, sf.filing_date, sf.full_text
            FROM sec_filings sf
            JOIN companies c ON c.id = sf.company_id
            WHERE sf.form_type IN ('10-K', '10-K/A')
              AND c.is_active = true
              AND length(COALESCE(sf.full_text, '')) > 2000
            ORDER BY sf.company_id, sf.filing_date DESC
            LIMIT %s
            """,
            (limit_companies,),
        ).fetchall()

    parsed_count = 0
    wall_flags = 0
    batch: list[tuple[Any, ...]] = []
    for r in rows:
        fdate = r["filing_date"]
        fyear = fdate.year if isinstance(fdate, date) else int(str(fdate)[:4])
        res = parse_debt_maturity_schedule(str(r["full_text"] or ""), fyear)
        if not res:
            continue
        parsed_count += 1
        if res["near_term_wall_flag"]:
            wall_flags += 1
        batch.append(
            (
                int(r["company_id"]),
                str(r["ticker"]),
                fdate,
                res["unit_scale"],
                res["total_scheduled_usd"],
                res["due_12m_usd"],
                res["due_24m_usd"],
                res["due_36m_usd"],
                res["pct_due_within_24m"],
                res["near_term_wall_flag"],
                json.dumps(res["maturity_schedule_json"]),
                res["excerpt"],
            )
        )

    if batch:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO company_debt_maturity_wall (
                        company_id, ticker, filing_date, unit_scale, total_scheduled_usd,
                        due_12m_usd, due_24m_usd, due_36m_usd, pct_due_within_24m,
                        near_term_wall_flag, maturity_schedule_json, excerpt, updated_at
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s, now())
                    ON CONFLICT (company_id) DO UPDATE SET
                        filing_date = EXCLUDED.filing_date,
                        unit_scale = EXCLUDED.unit_scale,
                        total_scheduled_usd = EXCLUDED.total_scheduled_usd,
                        due_12m_usd = EXCLUDED.due_12m_usd,
                        due_24m_usd = EXCLUDED.due_24m_usd,
                        due_36m_usd = EXCLUDED.due_36m_usd,
                        pct_due_within_24m = EXCLUDED.pct_due_within_24m,
                        near_term_wall_flag = EXCLUDED.near_term_wall_flag,
                        maturity_schedule_json = EXCLUDED.maturity_schedule_json,
                        excerpt = EXCLUDED.excerpt,
                        updated_at = now()
                    """,
                    batch,
                )
            conn.commit()

    return {"filings_scanned": len(rows), "debt_walls_parsed": parsed_count, "near_term_wall_flags": wall_flags}


def _summarize_segments(raw_data: dict[str, Any], seg_type: str) -> dict[str, Any]:
    clean: dict[str, float] = {}
    for k, v in (raw_data or {}).items():
        try:
            num = float(v)
        except (TypeError, ValueError):
            continue
        if num > 0:
            clean[str(k).strip()] = num
    total = sum(clean.values())
    if total <= 0:
        return {"total": 0.0, "china_pct": None, "us_pct": None, "top_name": None, "top_pct": None, "pcts": {}}

    pcts = {k: round(100.0 * v / total, 1) for k, v in sorted(clean.items(), key=lambda kv: kv[1], reverse=True)}
    top_name, top_pct = next(iter(pcts.items()))
    china_pct = None
    us_pct = None
    if seg_type == "geographic":
        ch = sum(v for k, v in clean.items() if any(w in k.lower() for w in ("china", "greater china", "hong kong")))
        us = sum(v for k, v in clean.items() if any(w in k.lower() for w in ("united states", "u.s.", "us ", "americas")) or k.strip().lower() == "us")
        if ch > 0:
            china_pct = round(100.0 * ch / total, 1)
        if us > 0:
            us_pct = round(100.0 * us / total, 1)

    return {
        "total": round(total, 2),
        "china_pct": china_pct,
        "us_pct": us_pct,
        "top_name": top_name[:120],
        "top_pct": top_pct,
        "pcts": pcts,
    }


def ingest_fmp_revenue_segments(
    db: Database,
    settings: Settings,
    *,
    limit_companies: int = 350,
) -> dict[str, Any]:
    """Fetches FMP geographic & product revenue segmentation (resumable, skips tickers synced within 30 days)."""
    api_key = (settings.fmp_api_key or "").strip()
    if not api_key:
        return {"error": "FMP_API_KEY not configured", "rows_upserted": 0}

    with db.connection() as conn:
        comps = conn.execute(
            """
            SELECT c.id, c.ticker
            FROM companies c
            WHERE c.is_active = true AND c.is_etf = false AND c.sector <> 'Crypto'
              AND NOT EXISTS (
                  SELECT 1 FROM company_revenue_segments s
                  WHERE s.company_id = c.id AND s.ingested_at >= now() - INTERVAL '30 days'
              )
            ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT %s
            """,
            (limit_companies,),
        ).fetchall()

    upserted = 0
    errors = 0
    with httpx.Client(timeout=15.0) as client:
        for idx, c in enumerate(comps):
            cid = int(c["id"])
            tkr = str(c["ticker"])
            batch: list[tuple[Any, ...]] = []
            for seg_type, ep in (("geographic", "revenue-geographic-segmentation"), ("product", "revenue-product-segmentation")):
                try:
                    r = client.get(f"{FMP_BASE}/{ep}", params={"symbol": tkr, "apikey": api_key})
                    if r.status_code == 429:
                        time.sleep(2.5)
                        continue
                    if r.status_code != 200:
                        continue
                    items = r.json()
                    if not isinstance(items, list):
                        continue
                    for entry in items[:3]:
                        dstr = str(entry.get("date") or "")[:10]
                        try:
                            pdate = date.fromisoformat(dstr)
                        except ValueError:
                            continue
                        fy = entry.get("fiscalYear")
                        summ = _summarize_segments(entry.get("data") or {}, seg_type)
                        if summ["total"] <= 0:
                            continue
                        batch.append(
                            (
                                cid,
                                tkr,
                                seg_type,
                                pdate,
                                int(fy) if fy else pdate.year,
                                summ["total"],
                                summ["china_pct"],
                                summ["us_pct"],
                                summ["top_name"],
                                summ["top_pct"],
                                json.dumps({"usd": entry.get("data") or {}, "pct": summ["pcts"]}),
                            )
                        )
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    logger.debug("FMP segment error %s %s: %s", tkr, seg_type, exc)

            if batch:
                with db.connection() as conn:
                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO company_revenue_segments (
                                company_id, ticker, segment_type, period_date, fiscal_year,
                                total_revenue_usd, china_pct, us_pct, top_segment_name,
                                top_segment_pct, segments_json, ingested_at
                            )
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb, now())
                            ON CONFLICT (company_id, segment_type, period_date) DO UPDATE SET
                                total_revenue_usd = EXCLUDED.total_revenue_usd,
                                china_pct = EXCLUDED.china_pct,
                                us_pct = EXCLUDED.us_pct,
                                top_segment_name = EXCLUDED.top_segment_name,
                                top_segment_pct = EXCLUDED.top_segment_pct,
                                segments_json = EXCLUDED.segments_json,
                                ingested_at = now()
                            """,
                            batch,
                        )
                    conn.commit()
                upserted += len(batch)

            # Polite FMP Starter pacing (~4 req/sec = 2 tickers/sec -> well under 300/min)
            time.sleep(0.42)
            if (idx + 1) % 50 == 0:
                logger.info("FMP segments progress: %d/%d | rows=%d err=%d", idx + 1, len(comps), upserted, errors)

    return {"companies_scanned": len(comps), "rows_upserted": upserted, "errors": errors}
