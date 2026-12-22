"""FREE Elite Specialist & Institutional Fund 13F-HR Ingestor (SEC EDGAR).

Tracks quarterly 13F-HR equity/options holdings of top biotech specialist funds
(Baker Bros, RA Capital, Perceptive, OrbiMed, RTW, Boxer) and flagship macro/tech
funds (Berkshire, Coatue, Tiger Global, Appaloosa, Duquesne, Viking) and matches
positions directly onto Bud Fox Capital's 695-company Security Master.
"""

from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.13f")

ELITE_13F_FUNDS: list[tuple[str, str, str]] = [
    # --- Healthcare & Biotech Specialists (18) ---
    ("0001263508", "Baker Bros. Advisors LP", "biotech_specialist"),
    ("0001684255", "RA Capital Management, L.P.", "biotech_specialist"),
    ("0001224962", "Perceptive Advisors LLC", "biotech_specialist"),
    ("0001055951", "OrbiMed Advisors LLC", "biotech_specialist"),
    ("0001493215", "RTW Investments, LP", "biotech_specialist"),
    ("0001425251", "Boxer Capital, LLC", "biotech_specialist"),
    ("0001583977", "EcoR1 Capital, LLC", "biotech_specialist"),
    ("0001595082", "Cormorant Asset Management, LP", "biotech_specialist"),
    ("0001009258", "Deerfield Management Company, L.P.", "biotech_specialist"),
    ("0001478099", "Venrock Healthcare Capital Partners", "biotech_specialist"),
    ("0001347185", "Tang Capital Management, LLC", "biotech_specialist"),
    ("0001633313", "Avoro Capital Advisors LLC", "biotech_specialist"),
    ("0001491072", "Frazier Life Sciences Management", "biotech_specialist"),
    ("0001009207", "BVF Inc.", "biotech_specialist"),
    ("0001425738", "Redmile Group, LLC", "biotech_specialist"),
    ("0001854794", "Deep Track Capital, LP", "biotech_specialist"),
    ("0001536411", "Duquesne Family Office LLC", "value_macro"),
    ("0001610520", "Casdin Capital, LLC", "biotech_specialist"),
    # --- Tech, Growth & Tiger Cubs (14) ---
    ("0001135730", "Coatue Management, L.L.C.", "tech_growth"),
    ("0001167483", "Tiger Global Management LLC", "tech_growth"),
    ("0001103804", "Viking Global Investors LP", "tech_growth"),
    ("0001061165", "Lone Pine Capital LLC", "tech_growth"),
    ("0000934639", "Maverick Capital Ltd", "tech_growth"),
    ("0001602189", "Dragoneer Investment Group, LLC", "tech_growth"),
    ("0001587114", "Whale Rock Capital Management LLC", "tech_growth"),
    ("0001541617", "Altimeter Capital Management, LP", "tech_growth"),
    ("0001747057", "D1 Capital Partners L.P.", "tech_growth"),
    ("0001020066", "Sands Capital Management, LLC", "tech_growth"),
    ("0001697748", "ARK Investment Management LLC", "tech_growth"),
    ("0001510387", "Light Street Capital Management", "tech_growth"),
    ("0001569205", "Atreides Management, LP", "tech_growth"),
    ("0001766908", "Situational Awareness LP", "tech_growth"),
    # --- Value, Activist & Macro Legends (13) ---
    ("0001067983", "Berkshire Hathaway Inc.", "value_macro"),
    ("0001656456", "Appaloosa LP", "value_macro"),
    ("0001336528", "Pershing Square Capital Management", "activist_value"),
    ("0001040273", "Third Point LLC", "activist_value"),
    ("0001079114", "Greenlight Capital Inc", "activist_value"),
    ("0001061768", "Baupost Group LLC", "value_macro"),
    ("0001791786", "Elliott Investment Management L.P.", "activist_value"),
    ("0001517137", "Starboard Value LP", "activist_value"),
    ("0001418814", "ValueAct Holdings, L.P.", "activist_value"),
    ("0001647251", "TCI Fund Management Ltd", "activist_value"),
    ("0001506213", "Akre Capital Management, LLC", "value_macro"),
    ("0001029160", "Soros Fund Management LLC", "value_macro"),
    ("0001350694", "Bridgewater Associates, LP", "value_macro"),
    # --- Multi-Manager & Quant Titans (5) ---
    ("0001037389", "Renaissance Technologies LLC", "quant_pod"),
    ("0001423053", "Citadel Advisors LLC", "quant_pod"),
    ("0001273087", "Millennium Management LLC", "quant_pod"),
    ("0001603466", "Point72 Asset Management, L.P.", "quant_pod"),
    ("0001179392", "Two Sigma Advisers, LP", "quant_pod"),
]

_STOP_WORDS = {
    "inc", "corp", "corporation", "co", "company", "ltd", "limited", "plc",
    "holdings", "holding", "group", "therapeutics", "pharmaceuticals", "pharma",
    "biosciences", "biopharmaceuticals", "biotechnology", "sciences", "labs",
    "laboratories", "technologies", "technology", "systems", "international",
    "class", "com", "common", "stock", "new", "del", "nv", "sa", "ag", "lp",
}


def _norm_company_key(name: str) -> str:
    clean = re.sub(r"[^a-z0-9\s]+", " ", (name or "").lower())
    tokens = [t for t in clean.split() if t not in _STOP_WORDS and len(t) > 1]
    return " ".join(tokens[:3])


def parse_13f_infotable_xml(xml_text: str) -> list[dict[str, Any]]:
    """Parses SEC 13F XML information table (namespace-agnostic) into holdings rows."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    def _local(tag: str) -> str:
        return tag.split("}", 1)[-1].lower()

    holdings: list[dict[str, Any]] = []
    for elem in root.iter():
        if _local(elem.tag) != "infotable":
            continue
        issuer = cusip = put_call = ""
        val_raw = shrs_raw = ""
        for child in elem:
            lt = _local(child.tag)
            txt = (child.text or "").strip()
            if lt == "nameofissuer":
                issuer = txt
            elif lt == "cusip":
                cusip = txt.upper()
            elif lt == "value":
                val_raw = txt
            elif lt == "putcall":
                put_call = txt.upper()
            elif lt == "shrsorprnamt":
                for sub in child:
                    if _local(sub.tag) == "sshprnamt":
                        shrs_raw = (sub.text or "").strip()
        if not cusip or not issuer:
            continue
        try:
            # Post-2023 SEC 13F XML reports value in exact dollars (pre-2023 was thousands)
            val_usd = int(float(val_raw)) if val_raw else 0
        except ValueError:
            val_usd = 0
        try:
            shares = int(float(shrs_raw)) if shrs_raw else 0
        except ValueError:
            shares = 0
        holdings.append(
            {
                "issuer_name": issuer[:140],
                "cusip": cusip[:12],
                "value_usd": val_usd,
                "shares": shares,
                "put_call": put_call if put_call in ("CALL", "PUT") else "",
            }
        )
    return holdings


class Funds13FIngestor:
    """Ingests quarterly 13F-HR holdings for elite biotech & institutional funds."""

    DATA_BASE = "https://data.sec.gov"
    ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"

    def __init__(self, settings: Settings, db: Database) -> None:
        self._db = db
        self._headers = {
            "User-Agent": settings.sec_edgar_user_agent,
            "Accept-Encoding": "gzip, deflate",
        }

    def ingest_elite_funds(self, quarters_per_fund: int = 2) -> dict[str, int]:
        """Pulls the latest 13F-HR filings for all configured elite funds and matches our universe."""
        with self._db.connection() as conn:
            comps = conn.execute("SELECT id, ticker, name FROM companies WHERE is_active AND NOT is_etf").fetchall()

        name_to_id: dict[str, int] = {}
        ticker_to_id: dict[str, int] = {}
        for c in comps:
            ticker_to_id[c["ticker"].upper()] = c["id"]
            k = _norm_company_key(c["name"])
            if k:
                name_to_id.setdefault(k, c["id"])
            # Also index first word for distinctive names (e.g. "regeneron", "nvidia", "sarepta")
            first = k.split(" ", 1)[0] if k else ""
            if len(first) >= 6:
                name_to_id.setdefault(first, c["id"])

        funds_ok, filings_ok, total_rows, matched_rows = 0, 0, 0, 0

        with httpx.Client(headers=self._headers, timeout=35.0, follow_redirects=True) as client:
            for fund_cik, fund_name, fund_style in ELITE_13F_FUNDS:
                cik_pad = fund_cik.zfill(10)
                cik_int = str(int(cik_pad))
                try:
                    subs = client.get(f"{self.DATA_BASE}/submissions/CIK{cik_pad}.json")
                    subs.raise_for_status()
                    recent = subs.json().get("filings", {}).get("recent", {})
                    time.sleep(0.15)

                    found: list[tuple[str, str, str]] = []
                    for f, fd, rd, acc in zip(
                        recent.get("form", []),
                        recent.get("filingDate", []),
                        recent.get("reportDate", []),
                        recent.get("accessionNumber", []),
                    ):
                        if f == "13F-HR" and acc and rd:
                            found.append((fd, rd, acc))
                            if len(found) >= quarters_per_fund:
                                break

                    # Process oldest quarter first so QoQ share deltas compute cleanly
                    prev_by_key: dict[tuple[str, str | None], int] = {}
                    for fd, rd, acc in reversed(found):
                        acc_nodash = acc.replace("-", "")
                        idx_resp = client.get(f"{self.ARCHIVES_BASE}/{cik_int}/{acc_nodash}/index.json")
                        idx_resp.raise_for_status()
                        items = idx_resp.json().get("directory", {}).get("item", [])
                        time.sleep(0.14)

                        # Find the XML information table file (largest non-primary_doc XML)
                        xml_candidates = [
                            it
                            for it in items
                            if str(it.get("name", "")).lower().endswith(".xml")
                            and "primary_doc" not in str(it.get("name", "")).lower()
                        ]
                        if not xml_candidates:
                            continue
                        xml_candidates.sort(key=lambda it: int(it.get("size") or 0), reverse=True)
                        infotable_name = xml_candidates[0]["name"]

                        xml_resp = client.get(f"{self.ARCHIVES_BASE}/{cik_int}/{acc_nodash}/{infotable_name}")
                        xml_resp.raise_for_status()
                        raw_holdings = parse_13f_infotable_xml(xml_resp.text)
                        time.sleep(0.14)
                        if not raw_holdings:
                            continue

                        # Aggregate split manager rows by (cusip, put_call)
                        agg: dict[tuple[str, str | None], dict[str, Any]] = {}
                        for h in raw_holdings:
                            k = (h["cusip"], h["put_call"])
                            if k not in agg:
                                agg[k] = dict(h)
                            else:
                                agg[k]["value_usd"] += h["value_usd"]
                                agg[k]["shares"] += h["shares"]

                        total_fund_val = sum(v["value_usd"] for v in agg.values()) or 1
                        rows_to_insert: list[tuple[Any, ...]] = []
                        curr_by_key: dict[tuple[str, str | None], int] = {}

                        for (cusip, pc), h in agg.items():
                            curr_by_key[(cusip, pc)] = h["shares"]
                            nk = _norm_company_key(h["issuer_name"])
                            first = nk.split(" ", 1)[0] if nk else ""
                            comp_id = name_to_id.get(nk) or (name_to_id.get(first) if len(first) >= 6 else None)
                            if comp_id:
                                matched_rows += 1
                            pct_fund = round(100.0 * h["value_usd"] / total_fund_val, 3)

                            qoq_pct = None
                            action = None
                            if prev_by_key:
                                prev_sh = prev_by_key.get((cusip, pc), 0)
                                if prev_sh == 0 and h["shares"] > 0:
                                    action = "NEW"
                                    qoq_pct = 100.0
                                elif prev_sh > 0:
                                    qoq_pct = round(((h["shares"] / prev_sh) - 1.0) * 100.0, 2)
                                    if qoq_pct > 2.0:
                                        action = "INCREASED"
                                    elif qoq_pct < -2.0:
                                        action = "TRIMMED"
                                    else:
                                        action = "UNCHANGED"

                            rows_to_insert.append(
                                (
                                    cik_pad,
                                    fund_name,
                                    fund_style,
                                    acc,
                                    rd,
                                    fd,
                                    cusip,
                                    h["issuer_name"],
                                    comp_id,
                                    h["value_usd"],
                                    h["shares"],
                                    pc,
                                    pct_fund,
                                    qoq_pct,
                                    action,
                                )
                            )

                        with self._db.connection() as conn:
                            with conn.cursor() as cur:
                                cur.executemany(
                                    """
                                    INSERT INTO institutional_holdings_13f (
                                        fund_cik, fund_name, fund_style, accession_number,
                                        report_date, filing_date, cusip, issuer_name, company_id,
                                        value_usd, shares, put_call, pct_of_fund, qoq_shares_pct, position_action
                                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                    ON CONFLICT (fund_cik, report_date, cusip, put_call) DO UPDATE SET
                                        company_id = COALESCE(EXCLUDED.company_id, institutional_holdings_13f.company_id),
                                        value_usd = EXCLUDED.value_usd,
                                        shares = EXCLUDED.shares,
                                        pct_of_fund = EXCLUDED.pct_of_fund,
                                        qoq_shares_pct = COALESCE(EXCLUDED.qoq_shares_pct, institutional_holdings_13f.qoq_shares_pct),
                                        position_action = COALESCE(EXCLUDED.position_action, institutional_holdings_13f.position_action)
                                    """,
                                    rows_to_insert,
                                )
                            conn.commit()
                        prev_by_key = curr_by_key
                        filings_ok += 1
                        total_rows += len(rows_to_insert)

                    funds_ok += 1
                    log.info("13F synced %s (%s)", fund_name, fund_style)
                except Exception as exc:  # noqa: BLE001
                    log.warning("13F skip %s: %s", fund_name, exc)

        return {
            "funds_ok": funds_ok,
            "filings_ok": filings_ok,
            "positions_saved": total_rows,
            "matched_to_universe": matched_rows,
        }
