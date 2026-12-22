"""Real-Time SEC EDGAR Live Filings Poller (15-Minute Cadence, $0 Primary Source).

Polls SEC EDGAR's official EFTS real-time search index (`efts.sec.gov/LATEST/search-index`)
across the entire US filing stream in just 3-5 HTTP calls (~2s total), filters by exact
10-digit CIK against all active Bud Fox covered companies, and immediately ingests:
  - Full-text `8-K`, `10-K`, `10-Q`, `S-3`, `SC 13D`, and `SC 13G` into `sec_filings`
  - Classified `8-K` material events (CEO/CFO exits, restatements, M&A, FDA updates,
    earnings releases, equity dilution) into `sec_8k_events`
  - Timeline entries into `corporate_events`
  - Instant notification bell alerts (`user_alerts`) for market-moving filings
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database
from bfc.ingest.events_8k_fda import classify_8k_items

log = logging.getLogger("bfc.ingest.sec_live_poller")

SEC_EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
LIVE_FORMS = "8-K,10-K,10-Q,S-3,SC 13D,SC 13G"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def normalize_cik_10(raw_cik: str | int | None) -> str | None:
    digits = re.sub(r"[^0-9]", "", str(raw_cik or ""))
    if not digits:
        return None
    return digits.zfill(10)


def strip_html_to_text(raw_html: str, max_chars: int = 240_000) -> str:
    """Strips HTML/XML tags and collapses whitespace for clean Postgres full-text search."""
    if not raw_html:
        return ""
    # Drop script/style blocks first
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw_html)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return cleaned[:max_chars]


def map_filing_to_corporate_event_type(form_type: str, event_category: str = "") -> tuple[str | None, bool]:
    """Maps a live SEC filing to an allowed `corporate_events.event_type` + `is_binary` flag."""
    ft = (form_type or "").upper().strip()
    cat = (event_category or "").lower().strip()
    if ft.startswith("S-3"):
        return "s3_shelf", False
    if ft in ("10-K", "10-Q") or cat == "earnings_release":
        return "earnings", False
    if cat == "fda_clinical":
        return "clinical_readout", True
    if cat == "offering_dilution" or cat == "equity_offering":
        return "atm_offering", False
    if cat in ("ma_acquisition", "material_agreement"):
        return "m_and_a", False
    return None, False


def map_filing_to_alert(
    *,
    ticker: str,
    form_type: str,
    event_category: str,
    severity_flag: str,
    headline: str,
    items: list[str],
) -> tuple[str, str, str] | None:
    """Decides whether a live SEC filing warrants an instant notification bell alert.

    Returns `(alert_type, severity, title)` or `None` for routine filings.
    """
    ft = (form_type or "").upper().strip()
    sev = (severity_flag or "normal").lower()
    if ft.startswith("S-3"):
        return ("catalyst_warning", "warn", f"{ticker}: New SEC Form {ft} Shelf Registration (Dilution Watch)")
    if ft.startswith("SC 13D"):
        return ("insider_cluster", "warn", f"{ticker}: Activist Stake Filing (SEC {ft})")
    if ft in ("10-K", "10-Q"):
        return ("catalyst_warning", "info", f"{ticker}: Fresh SEC Form {ft} Filed")
    if ft.startswith("8-K"):
        if sev == "critical":
            return ("catalyst_warning", "critical", f"{ticker}: {headline or 'Critical Form 8-K Disclosed'}")
        if sev == "high":
            return ("catalyst_warning", "warn", f"{ticker}: {headline or 'Material Form 8-K Disclosed'}")
        if sev == "medium" or (set(items) & {"1.01", "2.02", "3.02", "5.02", "7.01"}):
            return ("catalyst_warning", "info", f"{ticker}: {headline or f'Form 8-K ({', '.join(items[:3])})'}")
    return None


def _pick_primary_doc_from_index(index_json: dict[str, Any], form_type: str) -> str | None:
    """Selects the primary HTML/TXT document name from a SEC Archives `index.json` directory listing."""
    items = (index_json.get("directory") or {}).get("item") or []
    candidates: list[tuple[int, str]] = []
    ft_low = (form_type or "").lower().replace("-", "").replace(" ", "")
    for it in items:
        name = str(it.get("name") or "")
        low = name.lower()
        if not low or low.endswith((".xml", ".xsd", ".zip", ".jpg", ".png", ".gif", ".css", ".js", ".json")):
            continue
        if "index" in low or "r1.htm" in low or low.startswith("r") and low.endswith(".htm"):
            continue
        if not (low.endswith(".htm") or low.endswith(".html") or low.endswith(".txt")):
            continue
        size = int(it.get("size") or 0)
        if size < 400:
            continue
        # Prefer primary filing doc over exhibits (`ex99`, `ex10`)
        prio = 2
        if any(k in low for k in ("ex99", "ex-99", "ex10", "ex-10", "exhibit")):
            prio = 3
        elif ft_low and ft_low in low.replace("-", "").replace("_", ""):
            prio = 0
        elif low.endswith((".htm", ".html")):
            prio = 1
        candidates.append((prio, name))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], len(x[1])))
    return candidates[0][1]


def poll_sec_live_filings(
    db: Database,
    settings: Settings,
    *,
    lookback_days: int = 1,
    max_pages: int = 8,
    max_downloads: int = 35,
    emit_alerts: bool = True,
) -> dict[str, Any]:
    """Polls SEC EDGAR EFTS for fresh filings across our covered universe and ingests full text + alerts."""
    ua = getattr(settings, "sec_edgar_user_agent", None) or "BudFoxCapital/1.0 (research@bfcap.ai)"
    today = date.today()
    start_dt = (today - timedelta(days=max(0, int(lookback_days)))).isoformat()
    end_dt = today.isoformat()

    with db.connection() as conn:
        comp_rows = conn.execute(
            """
            SELECT id, ticker, cik, sector
            FROM companies
            WHERE is_active = TRUE AND NOT is_etf
              AND cik IS NOT NULL AND cik <> ''
            """
        ).fetchall()

        existing_adsh = {
            str(r["accession_number"])
            for r in conn.execute(
                "SELECT accession_number FROM sec_filings WHERE filing_date >= CURRENT_DATE - INTERVAL '14 days'"
            ).fetchall()
        }
        active_users = [
            str(r["id"])
            for r in conn.execute("SELECT id FROM users WHERE is_active = TRUE").fetchall()
        ]

    cik_map: dict[str, dict[str, Any]] = {}
    for r in comp_rows:
        norm = normalize_cik_10(r["cik"])
        if norm:
            cik_map[norm] = {"company_id": int(r["id"]), "ticker": str(r["ticker"]).upper(), "sector": str(r["sector"] or "")}

    if not cik_map:
        return {"skipped": True, "reason": "no_company_ciks"}

    hdrs = {"User-Agent": ua, "Accept": "application/json"}
    scanned_hits = 0
    matched_hits: list[dict[str, Any]] = []
    seen_adsh: set[str] = set()

    with httpx.Client(headers=hdrs, timeout=18.0, follow_redirects=True) as client:
        # 1. Scan SEC EFTS stream (100 hits per page, max ~8 pages = 800 latest filings)
        for page in range(max_pages):
            params = {
                "forms": LIVE_FORMS,
                "dateRange": "custom",
                "startdt": start_dt,
                "enddt": end_dt,
                "from": page * 100,
                "size": 100,
            }
            try:
                r = client.get(SEC_EFTS_URL, params=params)
                r.raise_for_status()
                payload = r.json() or {}
            except Exception as exc:  # noqa: BLE001
                log.warning("SEC EFTS poll page %d error: %s", page, exc)
                break

            hits = (payload.get("hits") or {}).get("hits") or []
            if not hits:
                break
            scanned_hits += len(hits)

            for h in hits:
                src = h.get("_source") or {}
                adsh = str(src.get("adsh") or "").strip()
                if not adsh or adsh in existing_adsh or adsh in seen_adsh:
                    continue
                ciks = src.get("ciks") or []
                matched_comp = None
                matched_cik = None
                for raw_c in ciks:
                    nc = normalize_cik_10(raw_c)
                    if nc and nc in cik_map:
                        matched_comp = cik_map[nc]
                        matched_cik = nc
                        break
                if not matched_comp or not matched_cik:
                    continue
                seen_adsh.add(adsh)
                matched_hits.append(
                    {
                        "company_id": matched_comp["company_id"],
                        "ticker": matched_comp["ticker"],
                        "cik10": matched_cik,
                        "adsh": adsh,
                        "form": str(src.get("form") or "").strip(),
                        "file_date": str(src.get("file_date") or today.isoformat())[:10],
                        "items": [str(x).strip() for x in (src.get("items") or []) if str(x).strip()],
                    }
                )
            if len(hits) < 100:
                break
            time.sleep(0.2)

        # 2. Download primary document text & persist new matched filings
        from bfc.ingest.sec_warehouse import extract_filing_sections

        filings_saved = 0
        events_8k_saved = 0
        corp_events_saved = 0
        alerts_created = 0
        revocations_triggered = 0
        diff_company_ids: set[int] = set()
        ingested_preview: list[dict[str, Any]] = []

        for m in matched_hits[:max_downloads]:
            cik_int = str(int(m["cik10"]))
            adsh_nodash = m["adsh"].replace("-", "")
            base_dir = f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{adsh_nodash}"
            primary_doc = ""
            source_url = f"{base_dir}/{m['adsh']}-index.htm"
            clean_text = ""

            try:
                idx_r = client.get(f"{base_dir}/index.json")
                if idx_r.status_code == 200:
                    doc = _pick_primary_doc_from_index(idx_r.json() or {}, m["form"])
                    if doc:
                        primary_doc = doc
                        source_url = f"{base_dir}/{doc}"
                        time.sleep(0.18)
                        doc_r = client.get(source_url)
                        if doc_r.status_code == 200:
                            clean_text = strip_html_to_text(doc_r.text)
                time.sleep(0.18)
            except Exception as exc:  # noqa: BLE001
                log.debug("SEC doc download fallback for %s %s: %s", m["ticker"], m["adsh"], exc)

            sha = hashlib.sha256((clean_text or m["adsh"]).encode("utf-8", errors="ignore")).hexdigest()
            is_8k = m["form"].upper().startswith("8-K")
            cat, sev, headline = (
                classify_8k_items(m["items"], clean_text[:3500])
                if is_8k
                else (m["form"].lower().replace(" ", "_"), "normal", f"SEC Form {m['form']} Filed")
            )
            excerpt = clean_text[:600] if clean_text else headline

            parsed_sections = extract_filing_sections(clean_text, m["form"]) if len(clean_text) >= 1200 else {}
            sections_payload = {"items": m["items"], "live_poller": True, **parsed_sections}

            with db.connection() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO sec_filings (
                        company_id, form_type, accession_number, filing_date, report_date,
                        primary_doc, source_url, sha256, char_count, sections, full_text
                    ) VALUES (
                        %s, %s, %s, %s::date, NULL,
                        %s, %s, %s, %s, %s::jsonb, %s
                    )
                    ON CONFLICT (accession_number) DO NOTHING
                    RETURNING id
                    """,
                    (
                        m["company_id"],
                        m["form"],
                        m["adsh"],
                        m["file_date"],
                        primary_doc or f"{m['adsh']}-index.htm",
                        source_url,
                        sha,
                        len(clean_text),
                        json.dumps(sections_payload),
                        clean_text,
                    ),
                )
                if cur.fetchone():
                    filings_saved += 1
                    if m["form"].upper() in ("10-K", "10-Q", "20-F"):
                        diff_company_ids.add(int(m["company_id"]))
                    # Transitive Fact Revocation: invalidate dependent desks on material filings
                    try:
                        from bfc.ops.thesis_drift import revoke_dependent_verdicts

                        rev_res = revoke_dependent_verdicts(
                            conn,
                            company_id=int(m["company_id"]),
                            ticker=m["ticker"],
                            form_type=m["form"],
                            accession_number=m["adsh"],
                            event_date=m["file_date"],
                            event_category=cat,
                            severity_flag=sev,
                            items=m["items"],
                            headline=headline,
                            enqueue_exploration=True,
                        )
                        if rev_res.get("revoked"):
                            revocations_triggered += 1
                    except Exception as exc:  # noqa: BLE001
                        log.warning("Premise revocation skipped for %s %s: %s", m["ticker"], m["adsh"], exc)

                if is_8k:
                    c8 = conn.execute(
                        """
                        INSERT INTO sec_8k_events (
                            company_id, ticker, accession_number, filing_date,
                            items_json, event_category, severity_flag, headline, excerpt, source_url
                        ) VALUES (
                            %s, %s, %s, %s::date,
                            %s::jsonb, %s, %s, %s, %s, %s
                        )
                        ON CONFLICT (company_id, accession_number) DO NOTHING
                        RETURNING id
                        """,
                        (
                            m["company_id"],
                            m["ticker"],
                            m["adsh"],
                            m["file_date"],
                            json.dumps(m["items"]),
                            cat,
                            sev,
                            headline,
                            excerpt,
                            source_url,
                        ),
                    )
                    if c8.fetchone():
                        events_8k_saved += 1

                ce_type, ce_bin = map_filing_to_corporate_event_type(m["form"], cat)
                if ce_type:
                    c_ev = conn.execute(
                        """
                        INSERT INTO corporate_events (
                            company_id, event_type, title, event_date, is_binary, external_id, payload
                        ) VALUES (
                            %s, %s, %s, %s::date, %s, %s, %s::jsonb
                        )
                        ON CONFLICT (company_id, event_type, external_id) DO NOTHING
                        RETURNING id
                        """,
                        (
                            m["company_id"],
                            ce_type,
                            f"SEC {m['form']}: {headline}"[:240],
                            m["file_date"],
                            ce_bin,
                            f"sec_{m['adsh']}",
                            json.dumps({"accession_number": m["adsh"], "items": m["items"], "source_url": source_url}),
                        ),
                    )
                    if c_ev.fetchone():
                        corp_events_saved += 1

                if emit_alerts and active_users:
                    alert_spec = map_filing_to_alert(
                        ticker=m["ticker"],
                        form_type=m["form"],
                        event_category=cat,
                        severity_flag=sev,
                        headline=headline,
                        items=m["items"],
                    )
                    if alert_spec:
                        a_type, a_sev, a_title = alert_spec
                        detail = f"Filed {m['file_date']} (SEC {m['form']}). {excerpt[:220]}"
                        dedupe = f"sec_live:{m['adsh']}"
                        for uid in active_users:
                            ca = conn.execute(
                                """
                                INSERT INTO user_alerts (
                                    user_id, company_id, ticker, alert_type, severity, title, detail, dedupe_key
                                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                                ON CONFLICT (user_id, dedupe_key) DO NOTHING
                                RETURNING id
                                """,
                                (uid, m["company_id"], m["ticker"], a_type, a_sev, a_title[:200], detail[:500], dedupe),
                            )
                            if ca.fetchone():
                                alerts_created += 1
                conn.commit()

            ingested_preview.append(
                {
                    "ticker": m["ticker"],
                    "form": m["form"],
                    "file_date": m["file_date"],
                    "items": m["items"],
                    "category": cat,
                    "severity": sev,
                    "headline": headline,
                    "chars": len(clean_text),
                }
            )

    diffs_computed = 0
    if diff_company_ids:
        try:
            from bfc.ingest.sec_intelligence import compute_all_sec_diffs

            diff_res = compute_all_sec_diffs(
                db, limit=len(diff_company_ids) * 3, company_ids=sorted(diff_company_ids), latest_only_per_group=True
            )
            diffs_computed = int(diff_res.get("diffs_saved") or 0)
        except Exception as exc:  # noqa: BLE001
            log.warning("Live SEC diff computation skipped: %s", exc)

    return {
        "scanned_efts_hits": scanned_hits,
        "matched_new_filings": len(matched_hits),
        "filings_saved": filings_saved,
        "diffs_computed": diffs_computed,
        "revocations_triggered": revocations_triggered,
        "events_8k_saved": events_8k_saved,
        "corporate_events_saved": corp_events_saved,
        "alerts_created": alerts_created,
        "preview": ingested_preview[:10],
        "polled_at": datetime.now(timezone.utc).isoformat(),
    }
