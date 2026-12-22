"""Tier-1 Dataset #1: SEC 8-K Material Event / Executive-Turnover Feed + Official FDA Orange Book & AdComm ($0 Primary).

Sources:
  1. Primary SEC EDGAR (`data.sec.gov/submissions/CIK{cik}.json` + local `sec_filings` 8-K corpus):
     Extracts structured 8-K item codes (`5.02` CFO/CEO turnover, `1.01` material deals/licensing,
     `2.02` earnings/pre-announcements, `2.05` restructuring, `2.06` impairment, `7.01`/`8.01` FDA/offerings).
  2. Official FDA Orange Book ZIP (`https://www.fda.gov/media/76860/download`):
     Maps drug patents & exclusivity expiry dates to Healthcare/Biotech universe companies (LOE cliffs).
  3. Official Federal Register FDA Advisory Committee (AdComm) API (`federalregister.gov/api/v1/documents.json`):
     Captures upcoming public FDA AdComm meeting notices and links matching tickers to `corporate_events`.
"""

from __future__ import annotations

import io
import json
import logging
import re
import time
import zipfile
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

logger = logging.getLogger("bfc.ingest.events_8k_fda")

ORANGE_BOOK_ZIP_URL = "https://www.fda.gov/media/76860/download"
FEDREG_ADCOMM_URL = "https://www.federalregister.gov/api/v1/documents.json"

# High-signal SEC 8-K Item taxonomy (ordered by institutional alpha importance)
ITEM_TAXONOMY: list[tuple[str, str, str, str]] = [
    ("5.02", "exec_turnover", "high", "Executive / Director Departure or Appointment (Item 5.02)"),
    ("1.02", "contract_terminated", "high", "Termination of Material Agreement (Item 1.02)"),
    ("2.05", "restructuring", "high", "Exit / Restructuring / Layoff Costs (Item 2.05)"),
    ("2.06", "impairment", "high", "Material Asset Impairment (Item 2.06)"),
    ("4.01", "auditor_change", "high", "Auditor Change (Item 4.01)"),
    ("4.02", "restatement", "critical", "Non-Reliance on Prior Financials / Restatement (Item 4.02)"),
    ("1.01", "material_agreement", "medium", "Material Definitive Agreement / Deal / Financing (Item 1.01)"),
    ("2.01", "ma_acquisition", "high", "Acquisition or Disposition of Assets (Item 2.01)"),
    ("2.02", "earnings_release", "normal", "Results of Operations / Pre-Announcement (Item 2.02)"),
    ("3.02", "equity_offering", "medium", "Unregistered Equity Sale / Dilution (Item 3.02)"),
    ("7.01", "reg_fd_update", "normal", "Reg FD Disclosure / Clinical / Guidance Update (Item 7.01)"),
    ("8.01", "other_material_event", "normal", "Other Material Event — FDA / Offering / Buyback (Item 8.01)"),
]

_HIGH_SIGNAL_ITEMS = {"5.02", "1.02", "2.05", "2.06", "4.01", "4.02", "1.01", "2.01", "2.02", "3.02", "7.01", "8.01"}
_CORP_SUFFIX_RE = re.compile(
    r"\b(inc|incorporated|corp|corporation|ltd|limited|llc|plc|co|company|pharmaceuticals|pharma|therapeutics|biosciences|biotech|holdings|group|international|laboratories|labs)\b\.?",
    re.IGNORECASE,
)


def classify_8k_items(items: list[str], text_hint: str = "") -> tuple[str, str, str]:
    """Returns (event_category, severity_flag, default_headline) from SEC 8-K item codes + optional text."""
    item_set = {str(x).strip() for x in items if str(x).strip()}
    low_txt = (text_hint or "").lower()

    # Refine 5.02 CFO/CEO resignations vs routine appointments
    if "5.02" in item_set:
        if any(k in low_txt for k in ("chief financial officer", "cfo", "chief executive officer", "ceo")) and any(
            k in low_txt for k in ("resign", "depart", "terminat", "step down", "separated")
        ):
            return ("exec_turnover", "critical", "C-Suite (CEO/CFO) Departure Disclosed (Item 5.02)")
        return ("exec_turnover", "high", "Executive / Board Change Disclosed (Item 5.02)")

    # Refine 7.01 / 8.01 FDA / clinical / dilution signals
    if item_set & {"7.01", "8.01"} and not (item_set & {"4.02", "2.05", "2.06", "1.02", "2.01"}):
        if any(k in low_txt for k in ("complete response letter", "clinical hold", "fda", "pdufa", "phase 3", "phase 2", "primary endpoint")):
            sev = "critical" if ("complete response letter" in low_txt or "clinical hold" in low_txt) else "high"
            return ("fda_clinical", sev, "FDA / Clinical Trial Update Disclosed (8-K)")
        if any(k in low_txt for k in ("underwriting agreement", "public offering", "at-the-market", "convertible senior notes")):
            return ("offering_dilution", "high", "Capital Raise / Offering Disclosed (8-K)")

    for code, cat, sev, headline in ITEM_TAXONOMY:
        if code in item_set:
            return (cat, sev, headline)
    return ("general_8k", "normal", f"SEC Form 8-K ({', '.join(sorted(item_set)) or 'General'})")


def _normalize_org_name(name: str) -> str:
    cleaned = _CORP_SUFFIX_RE.sub(" ", name or "")
    cleaned = re.sub(r"[^a-zA-Z0-9 ]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _parse_fda_date(raw: str) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def ingest_sec_8k_events(
    db: Database,
    settings: Settings,
    *,
    limit_companies: int = 250,
    lookback_days: int = 180,
) -> dict[str, Any]:
    """Ingests structured SEC 8-K material events directly from SEC EDGAR submissions JSON + local 8-K excerpts."""
    cutoff = date.today() - timedelta(days=max(14, lookback_days))
    ua = getattr(settings, "sec_edgar_user_agent", None) or "BudFoxCapital/1.0 (research@budfox.capital)"

    with db.connection() as conn:
        comps = conn.execute(
            """
            SELECT c.id, c.ticker, c.cik
            FROM companies c
            WHERE c.is_active = true AND c.cik IS NOT NULL AND c.cik <> ''
            ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT %s
            """,
            (limit_companies,),
        ).fetchall()

        # Preload any local 8-K text snippets so we enrich headlines at $0 extra network calls
        local_8ks = conn.execute(
            """
            SELECT company_id, accession_number, left(full_text, 2000) AS excerpt
            FROM sec_filings
            WHERE form_type = '8-K' AND filing_date >= %s
            """,
            (cutoff,),
        ).fetchall()
        local_map = {(int(r["company_id"]), str(r["accession_number"])): str(r["excerpt"] or "") for r in local_8ks}

    upserted = 0
    exec_exits = 0
    errors = 0

    with httpx.Client(timeout=15.0, headers={"User-Agent": ua}, follow_redirects=True) as client:
        for idx, comp in enumerate(comps):
            cid = int(comp["id"])
            ticker = str(comp["ticker"])
            cik_num = re.sub(r"\D", "", str(comp["cik"]))
            if not cik_num:
                continue
            cik_pad = cik_num.zfill(10)
            url = f"https://data.sec.gov/submissions/CIK{cik_pad}.json"
            try:
                r = client.get(url)
                if r.status_code != 200:
                    errors += 1
                    continue
                recent = (r.json().get("filings") or {}).get("recent") or {}
                forms = recent.get("form") or []
                dates = recent.get("filingDate") or []
                accs = recent.get("accessionNumber") or []
                items_col = recent.get("items") or []
                prim_docs = recent.get("primaryDocument") or []

                batch: list[tuple[Any, ...]] = []
                for i, form in enumerate(forms):
                    if form not in ("8-K", "8-K/A"):
                        continue
                    fdate_str = dates[i] if i < len(dates) else ""
                    try:
                        fdate = date.fromisoformat(fdate_str)
                    except ValueError:
                        continue
                    if fdate < cutoff:
                        break
                    acc = str(accs[i]) if i < len(accs) else ""
                    raw_items = items_col[i] if i < len(items_col) else []
                    item_list = raw_items if isinstance(raw_items, list) else [str(raw_items)]
                    if not (set(item_list) & _HIGH_SIGNAL_ITEMS):
                        continue
                    doc = str(prim_docs[i]) if i < len(prim_docs) else ""
                    acc_nodash = acc.replace("-", "")
                    src_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik_num)}/{acc_nodash}/{doc}" if doc else None

                    excerpt = local_map.get((cid, acc), "")
                    cat, sev, headline = classify_8k_items(item_list, excerpt)
                    if cat == "exec_turnover":
                        exec_exits += 1
                    batch.append((cid, ticker, acc, fdate, json.dumps(item_list), cat, sev, headline, excerpt[:1200], src_url))

                if batch:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO sec_8k_events (
                                    company_id, ticker, accession_number, filing_date, items_json,
                                    event_category, severity_flag, headline, excerpt, source_url
                                )
                                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
                                ON CONFLICT (company_id, accession_number) DO UPDATE SET
                                    items_json = EXCLUDED.items_json,
                                    event_category = EXCLUDED.event_category,
                                    severity_flag = EXCLUDED.severity_flag,
                                    headline = EXCLUDED.headline,
                                    excerpt = CASE WHEN length(EXCLUDED.excerpt) > length(sec_8k_events.excerpt)
                                                   THEN EXCLUDED.excerpt ELSE sec_8k_events.excerpt END
                                """,
                                batch,
                            )
                        conn.commit()
                    upserted += len(batch)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                logger.debug("8-K fetch failed for %s: %s", ticker, exc)

            # Respect SEC EDGAR fair-access <= 8 req/sec ceiling
            time.sleep(0.13)
            if (idx + 1) % 50 == 0:
                logger.info("SEC 8-K progress: %d/%d | events=%d exec_turns=%d err=%d", idx + 1, len(comps), upserted, exec_exits, errors)

    return {"companies_scanned": len(comps), "events_upserted": upserted, "exec_turnover_events": exec_exits, "errors": errors}


def ingest_fda_orange_book_and_adcomm(db: Database) -> dict[str, Any]:
    """Downloads official FDA Orange Book patent/exclusivity cliffs + Federal Register FDA AdComm notices."""
    with db.connection() as conn:
        hc_comps = conn.execute(
            """
            SELECT id, ticker, name
            FROM companies
            WHERE is_active = true AND sector IN ('Healthcare', 'Biotechnology', 'Health Care')
            """
        ).fetchall()

    # Build clean company name matcher (skip overly short tokens < 4 chars)
    comp_lookup: list[tuple[int, str, str]] = []
    for c in hc_comps:
        norm = _normalize_org_name(str(c["name"]))
        if len(norm) >= 4:
            comp_lookup.append((int(c["id"]), str(c["ticker"]), norm))

    def _match_applicant(applicant: str) -> tuple[int, str] | None:
        anorm = _normalize_org_name(applicant)
        if len(anorm) < 4:
            return None
        first_tok = anorm.split()[0]
        for cid, tkr, cnorm in comp_lookup:
            if anorm == cnorm or anorm.startswith(cnorm + " ") or cnorm.startswith(anorm + " "):
                return (cid, tkr)
            if len(first_tok) >= 6 and cnorm.startswith(first_tok):
                return (cid, tkr)
        return None

    cliffs_upserted = 0
    matched_tickers: set[str] = set()
    adcomm_events = 0

    with httpx.Client(timeout=30.0, follow_redirects=True, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        # 1. FDA Orange Book ZIP
        r = client.get(ORANGE_BOOK_ZIP_URL)
        r.raise_for_status()
        zf = zipfile.ZipFile(io.BytesIO(r.content))

        # Parse products.txt: Appl_No -> (Trade_Name, Ingredient, Applicant_Full_Name)
        appl_meta: dict[str, tuple[str, str, str]] = {}
        with zf.open("products.txt") as fp:
            header = fp.readline().decode("latin-1").strip().split("~")
            idx_appl = header.index("Appl_No")
            idx_trade = header.index("Trade_Name")
            idx_ing = header.index("Ingredient")
            idx_app = header.index("Applicant_Full_Name")
            for raw_line in fp:
                parts = raw_line.decode("latin-1", errors="ignore").strip().split("~")
                if len(parts) <= max(idx_appl, idx_trade, idx_ing, idx_app):
                    continue
                appl_no = parts[idx_appl].strip()
                if appl_no and appl_no not in appl_meta:
                    appl_meta[appl_no] = (parts[idx_trade].strip(), parts[idx_ing].strip(), parts[idx_app].strip())

        # Parse patent.txt: Appl_No -> list of future/recent patent expiry dates
        patents_by_appl: dict[str, list[date]] = {}
        with zf.open("patent.txt") as fp:
            header = fp.readline().decode("latin-1").strip().split("~")
            idx_appl = header.index("Appl_No")
            idx_exp = header.index("Patent_Expire_Date_Text")
            for raw_line in fp:
                parts = raw_line.decode("latin-1", errors="ignore").strip().split("~")
                if len(parts) <= max(idx_appl, idx_exp):
                    continue
                dt = _parse_fda_date(parts[idx_exp])
                if dt:
                    patents_by_appl.setdefault(parts[idx_appl].strip(), []).append(dt)

        # Parse exclusivity.txt: Appl_No -> max exclusivity expiry
        excl_by_appl: dict[str, date] = {}
        with zf.open("exclusivity.txt") as fp:
            header = fp.readline().decode("latin-1").strip().split("~")
            idx_appl = header.index("Appl_No")
            idx_exp = header.index("Exclusivity_Date")
            for raw_line in fp:
                parts = raw_line.decode("latin-1", errors="ignore").strip().split("~")
                if len(parts) <= max(idx_appl, idx_exp):
                    continue
                dt = _parse_fda_date(parts[idx_exp])
                appl_no = parts[idx_appl].strip()
                if dt and (appl_no not in excl_by_appl or dt > excl_by_appl[appl_no]):
                    excl_by_appl[appl_no] = dt

        # Aggregate per (company_id, drug_name)
        by_drug: dict[tuple[int, str], dict[str, Any]] = {}
        today = date.today()
        for appl_no, (trade_name, ingredient, applicant) in appl_meta.items():
            m = _match_applicant(applicant)
            if not m:
                continue
            cid, tkr = m
            pdates = sorted(d for d in patents_by_appl.get(appl_no, []) if d >= today - timedelta(days=365))
            edate = excl_by_appl.get(appl_no)
            if not pdates and (not edate or edate < today):
                continue
            key = (cid, trade_name[:120])
            cur = by_drug.get(key)
            earliest_p = pdates[0] if pdates else None
            latest_p = pdates[-1] if pdates else None
            if cur is None:
                by_drug[key] = {
                    "company_id": cid,
                    "ticker": tkr,
                    "applicant_name": applicant[:140],
                    "drug_name": trade_name[:120],
                    "active_ingredient": ingredient[:160],
                    "earliest_patent_expiry": earliest_p,
                    "latest_patent_expiry": latest_p,
                    "exclusivity_expiry": edate,
                    "patent_count": len(pdates),
                }
            else:
                cur["patent_count"] += len(pdates)
                if earliest_p and (cur["earliest_patent_expiry"] is None or earliest_p < cur["earliest_patent_expiry"]):
                    cur["earliest_patent_expiry"] = earliest_p
                if latest_p and (cur["latest_patent_expiry"] is None or latest_p > cur["latest_patent_expiry"]):
                    cur["latest_patent_expiry"] = latest_p
                if edate and (cur["exclusivity_expiry"] is None or edate > cur["exclusivity_expiry"]):
                    cur["exclusivity_expiry"] = edate

        rows = [
            (
                v["company_id"],
                v["ticker"],
                v["applicant_name"],
                v["drug_name"],
                v["active_ingredient"],
                v["earliest_patent_expiry"],
                v["latest_patent_expiry"],
                v["exclusivity_expiry"],
                v["patent_count"],
                today,
            )
            for v in by_drug.values()
        ]
        if rows:
            with db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO fda_patent_cliffs (
                            company_id, ticker, applicant_name, drug_name, active_ingredient,
                            earliest_patent_expiry, latest_patent_expiry, exclusivity_expiry,
                            patent_count, as_of_date
                        )
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (company_id, drug_name) DO UPDATE SET
                            earliest_patent_expiry = EXCLUDED.earliest_patent_expiry,
                            latest_patent_expiry = EXCLUDED.latest_patent_expiry,
                            exclusivity_expiry = EXCLUDED.exclusivity_expiry,
                            patent_count = EXCLUDED.patent_count,
                            as_of_date = EXCLUDED.as_of_date
                        """,
                        rows,
                    )
                conn.commit()
            cliffs_upserted = len(rows)
            matched_tickers = {v["ticker"] for v in by_drug.values()}

        # 2. Federal Register FDA Advisory Committee notices (last 90 days -> link to corporate_events if ticker/company matches)
        try:
            since = (today - timedelta(days=90)).isoformat()
            fr = client.get(
                FEDREG_ADCOMM_URL,
                params={
                    "conditions[agencies][]": "food-and-drug-administration",
                    "conditions[term]": "Advisory Committee",
                    "conditions[publication_date][gte]": since,
                    "per_page": 50,
                },
            )
            if fr.status_code == 200:
                docs = fr.json().get("results") or []
                ev_rows: list[tuple[Any, ...]] = []
                for doc in docs:
                    blob = f"{doc.get('title') or ''} {doc.get('abstract') or ''}".lower()
                    doc_num = str(doc.get("document_number") or "")
                    pub_date = doc.get("publication_date") or today.isoformat()
                    for cid, tkr, cnorm in comp_lookup:
                        tok = cnorm.split()[0]
                        if len(tok) >= 6 and tok in blob:
                            ev_rows.append(
                                (
                                    cid,
                                    "clinical_readout",
                                    f"FDA AdComm Notice: {str(doc.get('title') or '')[:140]}",
                                    pub_date,
                                    True,
                                    f"fda_adcomm_{doc_num}_{tkr}",
                                )
                            )
                if ev_rows:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO corporate_events (company_id, event_type, title, event_date, is_binary, external_id)
                                VALUES (%s, %s, %s, %s::date, %s, %s)
                                ON CONFLICT (company_id, external_id) DO NOTHING
                                """,
                                ev_rows,
                            )
                        conn.commit()
                    adcomm_events = len(ev_rows)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Federal Register AdComm fetch non-fatal error: %s", exc)

    return {
        "orange_book_drugs_upserted": cliffs_upserted,
        "companies_matched": len(matched_tickers),
        "adcomm_notices_linked": adcomm_events,
    }
