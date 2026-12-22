"""Official SEC Fails-to-Deliver (FTD) Ingestor ($0 API cost).

Downloads semi-monthly official SEC CNS Fails-to-Deliver zip files
(`https://www.sec.gov/files/data/fails-deliver-data/cnsfailsYYYYMM{a,b}.zip`),
matches tickers against Bud Fox Capital's Security Master, and stores daily
settlement fail quantities & dollar values in `sec_fails_to_deliver`.
"""

from __future__ import annotations

import io
import logging
import time
import zipfile
from datetime import date, timedelta
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.sec_ftd")

FTD_BASE_URL = "https://www.sec.gov/files/data/fails-deliver-data"


def recent_ftd_filenames(today: date | None = None, count: int = 4) -> list[str]:
    """Generates the most recent SEC semi-monthly FTD archive filenames (cnsfailsYYYYMM{a,b}.zip)."""
    d = today or date.today()
    cursor = d.replace(day=1)
    names: list[str] = []
    max_months = max(10, (count // 2) + 6)
    for _ in range(max_months):
        ym = cursor.strftime("%Y%m")
        names.append(f"cnsfails{ym}b.zip")
        names.append(f"cnsfails{ym}a.zip")
        cursor = (cursor - timedelta(days=1)).replace(day=1)
        if len(names) >= count + 6:
            break
    return names


def parse_ftd_pipe_lines(
    text: str,
    ticker_to_cid: dict[str, int],
) -> list[tuple[int, str, str, str, int, float | None, float | None]]:
    """Parses SEC pipe-delimited FTD text into rows matched to our Security Master."""
    rows: list[tuple[int, str, str, str, int, float | None, float | None]] = []
    for line in (text or "").splitlines():
        parts = line.split("|")
        if len(parts) < 6:
            continue
        raw_dt = parts[0].strip()
        if len(raw_dt) != 8 or not raw_dt.isdigit():
            continue
        sym = parts[2].strip().upper()
        cid = ticker_to_cid.get(sym)
        if cid is None:
            continue
        cusip = parts[1].strip().upper()[:16]
        try:
            qty = int(parts[3].strip())
        except ValueError:
            continue
        if qty <= 0:
            continue
        try:
            px = float(parts[5].strip())
        except ValueError:
            px = None
        val = round(qty * px, 2) if (px is not None and px > 0) else None
        iso_dt = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}"
        rows.append((cid, iso_dt, sym, cusip, qty, px, val))
    return rows


def ingest_recent_sec_ftds(
    settings: Settings,
    db: Database,
    *,
    archives_to_load: int = 3,
) -> dict[str, Any]:
    """Downloads up to `archives_to_load` recent SEC FTD archives and upserts matched rows."""
    with db.connection() as conn:
        ticker_to_cid = {
            str(r["ticker"]).upper(): int(r["id"])
            for r in conn.execute("SELECT id, ticker FROM companies WHERE is_active = TRUE").fetchall()
        }

    headers = {
        "User-Agent": settings.sec_edgar_user_agent,
        "Accept-Encoding": "gzip, deflate",
    }
    loaded_files: list[str] = []
    rows_saved = 0

    with httpx.Client(headers=headers, timeout=30.0, follow_redirects=True) as client:
        for fname in recent_ftd_filenames(count=archives_to_load + 3):
            if len(loaded_files) >= archives_to_load:
                break
            url = f"{FTD_BASE_URL}/{fname}"
            try:
                resp = client.get(url)
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                    member = zf.namelist()[0]
                    raw_txt = zf.read(member).decode("latin-1", errors="ignore")
                matched = parse_ftd_pipe_lines(raw_txt, ticker_to_cid)
                if matched:
                    # Deduplicate by (cid, date) keeping highest qty in case of duplicate CUSIP lines
                    dedup: dict[tuple[int, str], tuple[Any, ...]] = {}
                    for r in matched:
                        k = (r[0], r[1])
                        if k not in dedup or r[4] > dedup[k][4]:
                            dedup[k] = r
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO sec_fails_to_deliver (
                                    company_id, settlement_date, ticker, cusip,
                                    quantity, price, dollar_value_usd
                                ) VALUES (%s, %s::date, %s, %s, %s, %s, %s)
                                ON CONFLICT (company_id, settlement_date) DO UPDATE SET
                                    quantity = GREATEST(sec_fails_to_deliver.quantity, EXCLUDED.quantity),
                                    price = COALESCE(EXCLUDED.price, sec_fails_to_deliver.price),
                                    dollar_value_usd = COALESCE(EXCLUDED.dollar_value_usd, sec_fails_to_deliver.dollar_value_usd)
                                """,
                                list(dedup.values()),
                            )
                        conn.commit()
                    rows_saved += len(dedup)
                loaded_files.append(fname)
                time.sleep(0.25)
            except Exception as exc:  # noqa: BLE001
                log.warning("SEC FTD skip %s: %s", fname, exc)

    z_updated = compute_ftd_zscores(db)
    return {"archives_loaded": loaded_files, "archives_count": len(loaded_files), "rows_saved": rows_saved, "zscores_updated": z_updated}


def compute_ftd_zscores(db: Database) -> int:
    """Computes trailing 60-observation FTD quantity z-scores per company in SQL."""
    with db.connection() as conn:
        res = conn.execute(
            """
            WITH stats AS (
                SELECT company_id, settlement_date, quantity,
                       AVG(quantity::float8) OVER w AS avg_q,
                       STDDEV_SAMP(quantity::float8) OVER w AS std_q,
                       COUNT(*) OVER w AS cnt_q
                FROM sec_fails_to_deliver
                WINDOW w AS (
                    PARTITION BY company_id
                    ORDER BY settlement_date ASC
                    ROWS BETWEEN 60 PRECEDING AND 1 PRECEDING
                )
            )
            UPDATE sec_fails_to_deliver f
            SET ftd_zscore_60d = CASE
                WHEN s.cnt_q >= 8 AND s.std_q > 0
                    THEN LEAST(25.0, GREATEST(-10.0, ROUND(((f.quantity - s.avg_q) / s.std_q)::numeric, 2)))
                ELSE NULL
            END
            FROM stats s
            WHERE f.company_id = s.company_id
              AND f.settlement_date = s.settlement_date
              AND s.cnt_q >= 8
            """
        )
        conn.commit()
        return int(res.rowcount or 0)
