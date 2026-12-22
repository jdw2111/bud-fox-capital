"""FREE Official SEC Schedule 13D / 13G Activist & >5% Stake Ingestor.

Scans SEC EDGAR submissions across the Security Master for recent SC 13D / SC 13D/A
(activist stakes >5%) and SC 13G / SC 13G/A (passive institutional >5% stakes),
extracting filer name and ownership % from the cover page.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database
from bfc.ingest.sec_warehouse import clean_sec_html_to_text

log = logging.getLogger("bfc.ingest.activist_13dg")

TARGET_13DG_FORMS = {"SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A", "SCHEDULE 13D", "SCHEDULE 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A"}

_PCT_RE = re.compile(
    r"(?:percent\s+of\s+class\s+represented\s+by\s+amount[^\n]{0,60}?|"
    r"beneficially\s+owns?\s+approximately\s+|"
    r"percentage\s+of\s+class[^\n]{0,50}?)"
    r"(?<![0-9])([0-9]{1,2}(?:\.[0-9]{1,2})?)\s*%",
    flags=re.I,
)
_FILER_RE = re.compile(
    r"(?:names?\s+of\s+reporting\s+persons?[^\nA-Za-z]{0,40})([A-Z][A-Za-z0-9\.,&\-\s']{2,75})",
    flags=re.I,
)


def parse_13dg_cover_text(form_type: str, text: str) -> dict[str, Any]:
    """Extracts filer name, ownership %, and activist flag from a cleaned 13D/13G cover page."""
    head = (text or "")[:14_000]
    ft = (form_type or "").upper()
    is_activist = "13D" in ft

    pct: float | None = None
    m_pct = _PCT_RE.search(head)
    if m_pct:
        try:
            v = float(m_pct.group(1))
            if 0.5 <= v <= 99.9:
                pct = round(v, 2)
        except ValueError:
            pct = None

    filer: str | None = None
    m_fil = _FILER_RE.search(head)
    if m_fil:
        cand = " ".join(m_fil.group(1).split()).strip(" .,-:;()0123456789")
        if len(cand) >= 3 and "i.r.s." not in cand.lower() and "check the" not in cand.lower():
            filer = cand[:80]

    summary = " ".join(head[:450].split())[:260]
    return {
        "filer_name": filer,
        "ownership_pct": pct,
        "is_activist": is_activist,
        "headline_summary": summary,
    }


def ingest_activist_13dg(
    settings: Settings,
    db: Database,
    *,
    limit: int = 350,
    lookback_days: int = 540,
    max_per_company: int = 3,
) -> dict[str, int]:
    """Scans SEC EDGAR submissions for recent SC 13D / 13G >5% stake filings."""
    cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
    with db.connection() as conn:
        targets = conn.execute(
            """
            SELECT c.id, c.ticker, c.cik
            FROM companies c
            LEFT JOIN LATERAL (
                SELECT count(*) AS cnt FROM activist_filings_13dg a WHERE a.company_id = c.id
            ) f ON TRUE
            WHERE c.is_active = TRUE AND NOT c.is_etf AND c.cik IS NOT NULL
            ORDER BY (f.cnt = 0) DESC, c.is_clinical_stage DESC, COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT %s
            """,
            (int(limit),),
        ).fetchall()
        existing_acc = {
            r["accession_number"]
            for r in conn.execute("SELECT accession_number FROM activist_filings_13dg").fetchall()
        }

    headers = {
        "User-Agent": settings.sec_edgar_user_agent,
        "Accept-Encoding": "gzip, deflate",
    }
    saved = activist_cnt = err = 0

    with httpx.Client(headers=headers, timeout=25.0, follow_redirects=True) as client:
        for idx, row in enumerate(targets, 1):
            cid, ticker, cik = int(row["id"]), str(row["ticker"]), str(row["cik"]).zfill(10)
            cik_int = str(int(cik))
            try:
                resp = client.get(f"https://data.sec.gov/submissions/CIK{cik}.json")
                if resp.status_code == 429:
                    time.sleep(1.5)
                    resp = client.get(f"https://data.sec.gov/submissions/CIK{cik}.json")
                resp.raise_for_status()
                recent = resp.json().get("filings", {}).get("recent", {})
                forms = recent.get("form", [])
                fdates = recent.get("filingDate", [])
                accs = recent.get("accessionNumber", [])
                pdocs = recent.get("primaryDocument", [])

                found = 0
                for f, fd, acc, pdoc in zip(forms, fdates, accs, pdocs):
                    if not acc or not pdoc or not fd or fd < cutoff:
                        continue
                    f_up = str(f).upper().strip()
                    if f_up not in TARGET_13DG_FORMS:
                        continue
                    found += 1
                    if acc in existing_acc:
                        if found >= max_per_company:
                            break
                        continue

                    acc_nodash = acc.replace("-", "")
                    url = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{pdoc}"
                    try:
                        d_resp = client.get(url)
                        d_resp.raise_for_status()
                        clean_txt = clean_sec_html_to_text(d_resp.content[:120_000].decode("utf-8", errors="ignore"))
                        meta = parse_13dg_cover_text(f_up, clean_txt)
                    except Exception:  # noqa: BLE001
                        meta = {
                            "filer_name": None,
                            "ownership_pct": None,
                            "is_activist": "13D" in f_up,
                            "headline_summary": f"{f_up} filed on {fd}",
                        }

                    with db.connection() as conn:
                        conn.execute(
                            """
                            INSERT INTO activist_filings_13dg (
                                company_id, accession_number, form_type, filing_date,
                                filer_name, ownership_pct, is_activist, headline_summary, source_url
                            ) VALUES (%s,%s,%s,%s::date,%s,%s,%s,%s,%s)
                            ON CONFLICT (accession_number) DO NOTHING
                            """,
                            (
                                cid,
                                acc,
                                f_up,
                                fd,
                                meta["filer_name"],
                                meta["ownership_pct"],
                                meta["is_activist"],
                                meta["headline_summary"],
                                url,
                            ),
                        )
                        conn.commit()
                    existing_acc.add(acc)
                    saved += 1
                    if meta["is_activist"]:
                        activist_cnt += 1
                    time.sleep(0.12)
                    if found >= max_per_company:
                        break
                time.sleep(0.12)
            except Exception as exc:  # noqa: BLE001
                err += 1
                log.debug("13D/G skip %s: %s", ticker, exc)

    return {"filings_saved": saved, "activist_13d_saved": activist_cnt, "companies_scanned": len(targets), "errors": err}
