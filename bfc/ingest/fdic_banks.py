"""Official FDIC BankFind / FFIEC Call Report Ingestor & Regional Bank Alpha Scorer.

Pulls verified quarterly regulatory Call Report filings directly from the free official
US FDIC BankFind API (`https://api.fdic.gov/banks/institutions` & `/banks/financials`)
for US Regional, Community, and Diversified Banks:
  - Assets, Deposits, Uninsured Deposits (`DEPUNA` / `DEP`), Loan-to-Deposit Ratio
  - Tangible Common Equity (`TCE = EQTOT - INTAN`), CET1 (`IDT1CER`), Tier 1 Leverage (`RBC1AAJ`)
  - Net Interest Margin (`NIMY`), ROA, ROE, ROTCE, Efficiency Ratio (`EEFFR`)
  - Credit Quality: Non-Current Loans % (`NCLNLSR`), Net Charge-Offs % (`NTLNLSR`), Reserve Coverage (`LNRESNCR`)
  - Commercial Real Estate Concentration (`LNRECONS + LNREMULT + LNRENRES`) as % of Tier 1 Capital (`RBCT1J`)
    vs the Fed/FDIC 300% regulatory guidance threshold.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any, Mapping

import httpx

from bfc.db import Database

log = logging.getLogger("bfc.ingest.fdic_banks")

FDIC_INSTITUTIONS_URL = "https://api.fdic.gov/banks/institutions"
FDIC_FINANCIALS_URL = "https://api.fdic.gov/banks/financials"

FDIC_FIN_FIELDS = (
    "CERT,REPDTE,NAME,ASSET,DEP,DEPDOM,DEPUNA,EQ,EQTOT,INTAN,NIMY,ROA,ROE,EEFFR,"
    "RBCT1J,IDT1CER,RBC1AAJ,NCLNLSR,NTLNLSR,LNLSNET,LNATRES,LNRESNCR,"
    "LNRE,LNRECONS,LNREMULT,LNRENRES,LNCI,SC,SCAGE,EQV,NETINC"
)

# Curated ~76 liquid US Regional & Community Banks (KRE / KBW Regional core)
# Format: (ticker, company_name, search_hint_for_fdic_matching)
US_REGIONAL_BANKS_UNIVERSE: list[tuple[str, str, str]] = [
    # Super-Regionals & Large Regionals (already in S&P 500 / MidCap, also tagged into us_regional_banks)
    ("USB", "U.S. Bancorp", "U.S. BANK NATIONAL ASSOCIATION"),
    ("PNC", "The PNC Financial Services Group, Inc.", "PNC BANK"),
    ("TFC", "Truist Financial Corporation", "TRUIST BANK"),
    ("FITB", "Fifth Third Bancorp", "FIFTH THIRD BANK"),
    ("MTB", "M&T Bank Corporation", "MANUFACTURERS AND TRADERS TRUST"),
    ("HBAN", "Huntington Bancshares Incorporated", "HUNTINGTON NATIONAL BANK"),
    ("CFG", "Citizens Financial Group, Inc.", "CITIZENS BANK"),
    ("RF", "Regions Financial Corporation", "REGIONS BANK"),
    ("KEY", "KeyCorp", "KEYBANK NATIONAL ASSOCIATION"),
    ("FCNCA", "First Citizens BancShares, Inc.", "FIRST-CITIZENS BANK"),
    ("ZION", "Zions Bancorporation, N.A.", "ZIONS BANCORPORATION"),
    ("FHN", "First Horizon Corporation", "FIRST HORIZON BANK"),
    ("WAL", "Western Alliance Bancorporation", "WESTERN ALLIANCE BANK"),
    ("BOKF", "BOK Financial Corporation", "BOKF"),
    ("CFR", "Cullen/Frost Bankers, Inc.", "FROST BANK"),
    ("WTFC", "Wintrust Financial Corporation", "WINTRUST BANK"),
    ("COLB", "Columbia Banking System, Inc.", "UMPQUA BANK"),
    ("VLY", "Valley National Bancorp", "VALLEY NATIONAL BANK"),
    # Premier Liquid KRE / KBW Regional & Community Banks (high-dispersion alpha universe)
    ("EWBC", "East West Bancorp, Inc.", "EAST WEST BANK"),
    ("CMA", "Comerica Incorporated", "COMERICA BANK"),
    ("PB", "Prosperity Bancshares, Inc.", "PROSPERITY BANK"),
    ("PNFP", "Pinnacle Financial Partners, Inc.", "PINNACLE BANK"),
    ("SNV", "Synovus Financial Corp.", "SYNOVUS BANK"),
    ("CBSH", "Commerce Bancshares, Inc.", "COMMERCE BANK"),
    ("UBSI", "United Bankshares, Inc.", "UNITED BANK"),
    ("OZK", "Bank OZK", "BANK OZK"),
    ("ONB", "Old National Bancorp", "OLD NATIONAL BANK"),
    ("FNB", "F.N.B. Corporation", "FIRST NATIONAL BANK OF PENNSYLVANIA"),
    ("HOMB", "Home BancShares, Inc.", "CENTENNIAL BANK"),
    ("GBCI", "Glacier Bancorp, Inc.", "GLACIER BANK"),
    ("FFIN", "First Financial Bankshares, Inc.", "FIRST FINANCIAL BANK"),
    ("CADE", "Cadence Bank", "CADENCE BANK"),
    ("UMBF", "UMB Financial Corporation", "UMB BANK"),
    ("SBCF", "Seacoast Banking Corporation of Florida", "SEACOAST NATIONAL BANK"),
    ("SFBS", "ServisFirst Bancshares, Inc.", "SERVISFIRST BANK"),
    ("BKU", "BankUnited, Inc.", "BANKUNITED"),
    ("BPOP", "Popular, Inc.", "BANCO POPULAR DE PUERTO RICO"),
    ("BOH", "Bank of Hawaii Corporation", "BANK OF HAWAII"),
    ("FHB", "First Hawaiian, Inc.", "FIRST HAWAIIAN BANK"),
    ("HWC", "Hancock Whitney Corporation", "HANCOCK WHITNEY BANK"),
    ("SSB", "SouthState Corporation", "SOUTHSTATE BANK"),
    ("TCBI", "Texas Capital Bancshares, Inc.", "TEXAS CAPITAL BANK"),
    ("WBS", "Webster Financial Corporation", "WEBSTER BANK"),
    ("ABCB", "Ameris Bancorp", "AMERIS BANK"),
    ("AX", "Axos Financial, Inc.", "AXOS BANK"),
    ("BANF", "BancFirst Corporation", "BANCFIRST"),
    ("BANR", "Banner Corporation", "BANNER BANK"),
    ("CBU", "Community Financial System, Inc.", "COMMUNITY BANK"),
    ("CHCO", "City Holding Company", "CITY NATIONAL BANK OF WEST VIRGINIA"),
    ("CVBF", "CVB Financial Corp.", "CITIZENS BUSINESS BANK"),
    ("DCOM", "Dime Community Bancshares, Inc.", "DIME COMMUNITY BANK"),
    ("EBC", "Eastern Bankshares, Inc.", "EASTERN BANK"),
    ("EFSC", "Enterprise Financial Services Corp", "ENTERPRISE BANK & TRUST"),
    ("FBK", "FB Financial Corporation", "FIRSTBANK"),
    ("FBNC", "First Bancorp", "FIRST BANK"),
    ("FFBC", "First Financial Bancorp.", "FIRST FINANCIAL BANK"),
    ("FIBK", "First Interstate BancSystem, Inc.", "FIRST INTERSTATE BANK"),
    ("FULT", "Fulton Financial Corporation", "FULTON BANK"),
    ("HTH", "Hilltop Holdings Inc.", "PLAINSCAPITAL BANK"),
    ("IBOC", "International Bancshares Corporation", "INTERNATIONAL BANK OF COMMERCE"),
    ("INDB", "Independent Bank Corp.", "ROCKLAND TRUST COMPANY"),
    ("LKFN", "Lakeland Financial Corporation", "LAKE CITY BANK"),
    ("NBHC", "National Bank Holdings Corporation", "NBH BANK"),
    ("NBTB", "NBT Bancorp Inc.", "NBT BANK"),
    ("NWBI", "Northwest Bancshares, Inc.", "NORTHWEST BANK"),
    ("OFG", "OFG Bancorp", "ORIENTAL BANK"),
    ("PPBI", "Pacific Premier Bancorp, Inc.", "PACIFIC PREMIER BANK"),
    ("PRK", "Park National Corporation", "PARK NATIONAL BANK"),
    ("RNST", "Renasant Corporation", "RENASANT BANK"),
    ("SFNC", "Simmons First National Corporation", "SIMMONS BANK"),
    ("STBA", "S&T Bancorp, Inc.", "S&T BANK"),
    ("TBBK", "The Bancorp, Inc.", "THE BANCORP BANK"),
    ("TOWN", "TowneBank", "TOWNEBANK"),
    ("TRMK", "Trustmark Corporation", "TRUSTMARK NATIONAL BANK"),
    ("UCB", "United Community Banks, Inc.", "UNITED COMMUNITY BANK"),
    ("WSBC", "WesBanco, Inc.", "WESBANCO BANK"),
    ("WSFS", "WSFS Financial Corporation", "WILMINGTON SAVINGS FUND SOCIETY"),
    ("ASB", "Associated Banc-Corp", "ASSOCIATED BANK"),
    ("CATY", "Cathay General Bancorp", "CATHAY BANK"),
    ("HOPE", "Hope Bancorp, Inc.", "BANK OF HOPE"),
    ("HAFC", "Hanmi Financial Corporation", "HANMI BANK"),
    ("FLG", "Flagstar Financial, Inc.", "FLAGSTAR BANK"),
]

# Verified FDIC CERT numbers for major diversified & regional banks (prevents any name-collision ambiguity)
VERIFIED_FDIC_CERTS: dict[str, int] = {
    "JPM": 628,
    "BAC": 3510,
    "WFC": 3511,
    "C": 7213,
    "GS": 33124,
    "MS": 32992,
    "USB": 6548,
    "PNC": 6384,
    "TFC": 9846,
    "FITB": 6672,
    "MTB": 588,
    "HBAN": 6560,
    "CFG": 57957,
    "RF": 12368,
    "KEY": 17534,
    "FCNCA": 11063,
    "ZION": 2270,
    "FHN": 4977,
    "WAL": 57512,
    "BOKF": 4214,
    "CFR": 5510,
    "WTFC": 33935,
    "COLB": 17266,
    "VLY": 9396,
    "EWBC": 31628,
    "CMA": 983,
    "PB": 16835,
    "PNFP": 35583,
    "SNV": 873,
    "CBSH": 24998,
    "UBSI": 22858,
    "OZK": 110,
    "ONB": 3832,
    "FNB": 7888,
    "HOMB": 11241,
    "GBCI": 30788,
    "FFIN": 3095,
    "CADE": 11813,
    "UMBF": 8273,
    "SBCF": 131,
    "SFBS": 57993,
    "BKU": 58979,
    "BPOP": 34968,
    "BOH": 10603,
    "FHB": 17985,
    "HWC": 12441,
    "SSB": 33555,
    "TCBI": 34383,
    "WBS": 18221,
    "ABCB": 20504,
    "AX": 35546,
    "BANF": 416,
    "BANR": 28489,
    "CBU": 6989,
    "CHCO": 6782,
    "CVBF": 21676,
    "DCOM": 16012,
    "EBC": 90196,
    "EFSC": 27237,
    "FBK": 20568,
    "FBNC": 15019,
    "FFBC": 6596,
    "FIBK": 1105,
    "FULT": 7551,
    "HTH": 17491,
    "IBOC": 19629,
    "INDB": 9712,
    "LKFN": 13197,
    "NBHC": 58978,
    "NBTB": 7230,
    "NWBI": 28178,
    "OFG": 31995,
    "PPBI": 32172,
    "PRK": 6653,
    "RNST": 12491,
    "SFNC": 3890,
    "STBA": 13163,
    "TBBK": 35444,
    "TOWN": 35095,
    "TRMK": 16184,
    "UCB": 16889,
    "WSBC": 803,
    "WSFS": 17838,
    "ASB": 5296,
    "CATY": 18503,
    "HOPE": 26610,
    "HAFC": 24170,
    "FLG": 32541,
    "BNY": 639,
    "STT": 14,
    "NTRS": 913,
    "SCHW": 57450,
    "ALLY": 57803,
    "SYF": 27314,
    "SOFI": 26881,
}


def _norm_bank_name(s: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]+", " ", (s or "").upper())
    stop = {"INC", "CORP", "CORPORATION", "COMPANY", "CO", "HOLDINGS", "GROUP", "BANCORP", "BANCSHARES", "FINANCIAL", "THE", "OF", "N", "A", "NA", "NATIONAL", "ASSOCIATION"}
    toks = [t for t in s.split() if t and t not in stop]
    return " ".join(toks)


def _safe_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_fdic_date(repdte: str) -> date | None:
    s = re.sub(r"[^0-9]", "", str(repdte or ""))
    if len(s) != 8:
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def seed_regional_bank_universe(db: Database) -> dict[str, int]:
    """Upserts the curated US Regional & Community Bank universe into `companies` and `us_regional_banks` pack."""
    upserted = 0
    linked = 0
    with db.connection() as conn:
        for tkr, name, _hint in US_REGIONAL_BANKS_UNIVERSE:
            row = conn.execute(
                """
                INSERT INTO companies (ticker, name, sector, industry, is_etf, is_active)
                VALUES (%s, %s, 'Financials', 'Regional Banks', FALSE, TRUE)
                ON CONFLICT (ticker) DO UPDATE SET
                    is_active = TRUE,
                    sector = COALESCE(NULLIF(companies.sector, ''), 'Financials'),
                    industry = CASE
                        WHEN companies.industry IS NULL OR companies.industry = '' OR companies.industry = 'Financials'
                        THEN 'Regional Banks'
                        ELSE companies.industry
                    END
                RETURNING id
                """,
                (tkr.upper(), name),
            ).fetchone()
            if row:
                upserted += 1
                cid = int(row["id"])
                ins = conn.execute(
                    """
                    INSERT INTO universe_pack_members (pack_code, company_id)
                    VALUES ('us_regional_banks', %s)
                    ON CONFLICT DO NOTHING
                    RETURNING company_id
                    """,
                    (cid,),
                ).fetchone()
                if ins:
                    linked += 1
        conn.commit()
    return {"banks_upserted": upserted, "pack_members_added": linked}


def fetch_active_fdic_institutions(min_assets_k: int = 500_000) -> list[dict[str, Any]]:
    """Fetches active US FDIC-insured banks with >= $500M assets from official FDIC BankFind API."""
    out: list[dict[str, Any]] = []
    offset = 0
    page_size = 500
    with httpx.Client(timeout=25.0, follow_redirects=True) as client:
        while True:
            r = client.get(
                FDIC_INSTITUTIONS_URL,
                params={
                    "filters": f"ACTIVE:1 AND ASSET:[{int(min_assets_k)} TO *]",
                    "fields": "CERT,NAME,NAMEHCR,CITY,STALP,ASSET,DEP,EQ,BKCLASS",
                    "sort_by": "ASSET",
                    "sort_order": "DESC",
                    "limit": page_size,
                    "offset": offset,
                },
            )
            r.raise_for_status()
            rows = (r.json() or {}).get("data") or []
            if not rows:
                break
            for item in rows:
                if isinstance(item, dict) and isinstance(item.get("data"), dict):
                    out.append(item["data"])
            if len(rows) < page_size:
                break
            offset += page_size
            if offset >= 3000:
                break
    return out


def match_banks_to_fdic_certs(
    db: Database,
    institutions: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Maps every US bank in `companies` to its official FDIC `CERT` in `bank_fdic_mapping`."""
    insts = institutions if institutions is not None else fetch_active_fdic_institutions()
    by_cert: dict[int, dict[str, Any]] = {}
    by_norm_name: dict[str, list[dict[str, Any]]] = {}
    for inst in insts:
        cert = int(inst.get("CERT") or 0)
        if cert <= 0:
            continue
        by_cert[cert] = inst
        for fld in ("NAME", "NAMEHCR"):
            nk = _norm_bank_name(str(inst.get(fld) or ""))
            if nk:
                by_norm_name.setdefault(nk, []).append(inst)

    hint_map = {tkr.upper(): hint for tkr, _, hint in US_REGIONAL_BANKS_UNIVERSE}

    with db.connection() as conn:
        banks = conn.execute(
            """
            SELECT id, ticker, name, industry
            FROM companies
            WHERE is_active = TRUE AND NOT is_etf
              AND (
                  ticker = ANY(%s)
                  OR industry ILIKE '%%bank%%'
                  OR id IN (SELECT company_id FROM universe_pack_members WHERE pack_code = 'us_regional_banks')
              )
            ORDER BY id
            """,
            (list(VERIFIED_FDIC_CERTS.keys()),),
        ).fetchall()

        matched = 0
        unmatched = 0
        for b in banks:
            cid = int(b["id"])
            tkr = str(b["ticker"]).upper()
            chosen: dict[str, Any] | None = None
            method = "verified_seed"

            # 1. Exact verified CERT table first (zero ambiguity!)
            v_cert = VERIFIED_FDIC_CERTS.get(tkr)
            if v_cert and v_cert in by_cert:
                chosen = by_cert[v_cert]
            elif v_cert:
                # Even if below min_assets_k or merged under another filter, verify directly later
                chosen = {"CERT": v_cert, "NAME": b["name"], "NAMEHCR": b["name"], "STALP": None, "BKCLASS": None}

            # 2. Fuzzy fallback on hint or normalized company name (pick largest-asset charter)
            if not chosen:
                for cand_str in (hint_map.get(tkr, ""), str(b["name"] or "")):
                    nk = _norm_bank_name(cand_str)
                    if nk and nk in by_norm_name:
                        chosen = max(by_norm_name[nk], key=lambda x: float(x.get("ASSET") or 0))
                        method = "fdic_name_match"
                        break

            if not chosen:
                unmatched += 1
                continue

            conn.execute(
                """
                INSERT INTO bank_fdic_mapping (
                    company_id, fdic_cert, institution_name, holding_company,
                    state_code, bkclass, match_method, matched_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (company_id) DO UPDATE SET
                    fdic_cert = EXCLUDED.fdic_cert,
                    institution_name = EXCLUDED.institution_name,
                    holding_company = EXCLUDED.holding_company,
                    state_code = EXCLUDED.state_code,
                    bkclass = EXCLUDED.bkclass,
                    match_method = EXCLUDED.match_method,
                    matched_at = now()
                """,
                (
                    cid,
                    int(chosen["CERT"]),
                    str(chosen.get("NAME") or b["name"])[:180],
                    str(chosen.get("NAMEHCR") or "")[:180] or None,
                    str(chosen.get("STALP") or "")[:8] or None,
                    str(chosen.get("BKCLASS") or "")[:16] or None,
                    method,
                ),
            )
            matched += 1
        conn.commit()
    return {"matched": matched, "unmatched": unmatched}


def ingest_fdic_call_reports(
    db: Database,
    *,
    quarters: int = 8,
) -> dict[str, int]:
    """Pulls the latest `quarters` of official FDIC Call Reports for every mapped bank in batched calls."""
    with db.connection() as conn:
        mappings = conn.execute(
            """
            SELECT m.company_id, m.fdic_cert, c.ticker
            FROM bank_fdic_mapping m
            JOIN companies c ON c.id = m.company_id
            WHERE c.is_active = TRUE
            ORDER BY m.company_id
            """
        ).fetchall()

    if not mappings:
        return {"banks_queried": 0, "rows_upserted": 0}

    cert_to_cids: dict[int, list[int]] = {}
    for r in mappings:
        cert_to_cids.setdefault(int(r["fdic_cert"]), []).append(int(r["company_id"]))

    certs = sorted(cert_to_cids.keys())
    rows_upserted = 0
    banks_with_data: set[int] = set()

    # Fetch in chunks of 18 CERTs per HTTP request (~5 calls for ~95 banks!)
    chunk_size = 18
    with httpx.Client(timeout=30.0, follow_redirects=True) as client:
        for i in range(0, len(certs), chunk_size):
            batch = certs[i : i + chunk_size]
            flt = " OR ".join(f"CERT:{c}" for c in batch)
            try:
                resp = client.get(
                    FDIC_FINANCIALS_URL,
                    params={
                        "filters": f"({flt})",
                        "fields": FDIC_FIN_FIELDS,
                        "sort_by": "REPDTE",
                        "sort_order": "DESC",
                        "limit": len(batch) * max(4, int(quarters)) + 20,
                    },
                )
                resp.raise_for_status()
                data_rows = (resp.json() or {}).get("data") or []
            except Exception as exc:  # noqa: BLE001
                log.warning("FDIC financials batch %d error: %s", i // chunk_size, exc)
                continue

            # Keep latest `quarters` per CERT
            per_cert: dict[int, list[dict[str, Any]]] = {}
            for item in data_rows:
                d = item.get("data") if isinstance(item, dict) else None
                if not isinstance(d, dict):
                    continue
                cert = int(d.get("CERT") or 0)
                if cert in cert_to_cids:
                    lst = per_cert.setdefault(cert, [])
                    if len(lst) < quarters:
                        lst.append(d)

            with db.connection() as conn:
                for cert, qrows in per_cert.items():
                    for d in qrows:
                        rdate = _parse_fdic_date(str(d.get("REPDTE") or ""))
                        if not rdate:
                            continue
                        # FDIC reports dollar figures in THOUSANDS ($K) -> convert to USD
                        asset_k = _safe_float(d.get("ASSET"))
                        dep_k = _safe_float(d.get("DEP"))
                        depuna_k = _safe_float(d.get("DEPUNA"))
                        loans_k = _safe_float(d.get("LNLSNET"))
                        eq_k = _safe_float(d.get("EQTOT")) or _safe_float(d.get("EQ"))
                        intan_k = _safe_float(d.get("INTAN")) or 0.0
                        t1_k = _safe_float(d.get("RBCT1J"))
                        sc_k = _safe_float(d.get("SC"))
                        netinc_k = _safe_float(d.get("NETINC"))

                        tce_k = (eq_k - intan_k) if (eq_k is not None) else None
                        cre_parts = [
                            _safe_float(d.get("LNRECONS")) or 0.0,
                            _safe_float(d.get("LNREMULT")) or 0.0,
                            _safe_float(d.get("LNRENRES")) or 0.0,
                        ]
                        cre_k = sum(cre_parts) if any(x > 0 for x in cre_parts) else None

                        unins_pct = round(100.0 * depuna_k / dep_k, 2) if (depuna_k is not None and dep_k and dep_k > 0) else None
                        ltd_pct = round(100.0 * loans_k / dep_k, 2) if (loans_k is not None and dep_k and dep_k > 0) else None
                        cre_t1_pct = round(100.0 * cre_k / t1_k, 2) if (cre_k is not None and t1_k and t1_k > 0) else None
                        cre_ln_pct = round(100.0 * cre_k / loans_k, 2) if (cre_k is not None and loans_k and loans_k > 0) else None
                        sc_asset_pct = round(100.0 * sc_k / asset_k, 2) if (sc_k is not None and asset_k and asset_k > 0) else None

                        # Approximate annualized ROTCE from FDIC ROE * (EQ / TCE) when TCE > 0
                        roe = _safe_float(d.get("ROE"))
                        rotce = (
                            round(roe * (eq_k / tce_k), 3)
                            if (roe is not None and eq_k and tce_k and tce_k > 0 and (eq_k / tce_k) <= 4.0)
                            else roe
                        )

                        for cid in cert_to_cids[cert]:
                            conn.execute(
                                """
                                INSERT INTO bank_call_report_quarterly (
                                    company_id, fdic_cert, report_date,
                                    assets_usd, deposits_usd, uninsured_deposits_usd, uninsured_dep_pct,
                                    loans_net_usd, loan_to_dep_pct, equity_usd, intangibles_usd, tce_usd, tier1_capital_usd,
                                    nim_pct, roa_pct, roe_pct, rotce_pct, efficiency_ratio_pct,
                                    cet1_pct, tier1_leverage_pct, npl_pct, nco_pct, reserve_coverage_pct,
                                    cre_loans_usd, cre_to_tier1_pct, cre_to_loans_pct,
                                    securities_usd, securities_to_assets_pct, net_income_usd, raw_json, ingested_at
                                ) VALUES (
                                    %s, %s, %s,
                                    %s, %s, %s, %s,
                                    %s, %s, %s, %s, %s, %s,
                                    %s, %s, %s, %s, %s,
                                    %s, %s, %s, %s, %s,
                                    %s, %s, %s,
                                    %s, %s, %s, %s::jsonb, now()
                                )
                                ON CONFLICT (company_id, report_date) DO UPDATE SET
                                    fdic_cert = EXCLUDED.fdic_cert,
                                    assets_usd = EXCLUDED.assets_usd,
                                    deposits_usd = EXCLUDED.deposits_usd,
                                    uninsured_deposits_usd = EXCLUDED.uninsured_deposits_usd,
                                    uninsured_dep_pct = EXCLUDED.uninsured_dep_pct,
                                    loans_net_usd = EXCLUDED.loans_net_usd,
                                    loan_to_dep_pct = EXCLUDED.loan_to_dep_pct,
                                    equity_usd = EXCLUDED.equity_usd,
                                    intangibles_usd = EXCLUDED.intangibles_usd,
                                    tce_usd = EXCLUDED.tce_usd,
                                    tier1_capital_usd = EXCLUDED.tier1_capital_usd,
                                    nim_pct = EXCLUDED.nim_pct,
                                    roa_pct = EXCLUDED.roa_pct,
                                    roe_pct = EXCLUDED.roe_pct,
                                    rotce_pct = EXCLUDED.rotce_pct,
                                    efficiency_ratio_pct = EXCLUDED.efficiency_ratio_pct,
                                    cet1_pct = EXCLUDED.cet1_pct,
                                    tier1_leverage_pct = EXCLUDED.tier1_leverage_pct,
                                    npl_pct = EXCLUDED.npl_pct,
                                    nco_pct = EXCLUDED.nco_pct,
                                    reserve_coverage_pct = EXCLUDED.reserve_coverage_pct,
                                    cre_loans_usd = EXCLUDED.cre_loans_usd,
                                    cre_to_tier1_pct = EXCLUDED.cre_to_tier1_pct,
                                    cre_to_loans_pct = EXCLUDED.cre_to_loans_pct,
                                    securities_usd = EXCLUDED.securities_usd,
                                    securities_to_assets_pct = EXCLUDED.securities_to_assets_pct,
                                    net_income_usd = EXCLUDED.net_income_usd,
                                    raw_json = EXCLUDED.raw_json,
                                    ingested_at = now()
                                """,
                                (
                                    cid,
                                    cert,
                                    rdate,
                                    int(round(asset_k * 1000)) if asset_k is not None else None,
                                    int(round(dep_k * 1000)) if dep_k is not None else None,
                                    int(round(depuna_k * 1000)) if depuna_k is not None else None,
                                    unins_pct,
                                    int(round(loans_k * 1000)) if loans_k is not None else None,
                                    ltd_pct,
                                    int(round(eq_k * 1000)) if eq_k is not None else None,
                                    int(round(intan_k * 1000)) if intan_k is not None else None,
                                    int(round(tce_k * 1000)) if tce_k is not None else None,
                                    int(round(t1_k * 1000)) if t1_k is not None else None,
                                    _safe_float(d.get("NIMY")),
                                    _safe_float(d.get("ROA")),
                                    roe,
                                    rotce,
                                    _safe_float(d.get("EEFFR")),
                                    _safe_float(d.get("IDT1CER")),
                                    _safe_float(d.get("RBC1AAJ")),
                                    _safe_float(d.get("NCLNLSR")),
                                    _safe_float(d.get("NTLNLSR")),
                                    _safe_float(d.get("LNRESNCR")),
                                    int(round(cre_k * 1000)) if cre_k is not None else None,
                                    cre_t1_pct,
                                    cre_ln_pct,
                                    int(round(sc_k * 1000)) if sc_k is not None else None,
                                    sc_asset_pct,
                                    int(round(netinc_k * 1000)) if netinc_k is not None else None,
                                    json.dumps(d),
                                ),
                            )
                            rows_upserted += 1
                            banks_with_data.add(cid)
                conn.commit()

    return {
        "banks_queried": len(mappings),
        "banks_with_data": len(banks_with_data),
        "rows_upserted": rows_upserted,
    }


def score_bank_call_report(
    latest: Mapping[str, Any],
    prev_q: Mapping[str, Any] | None = None,
    *,
    market_cap_usd: float | None = None,
) -> dict[str, Any]:
    """Deterministic institutional Bank Credit, NIM, Deposit & Valuation scorer (-1.0 .. +1.0).

    Scores 5 orthogonal bank-alpha pillars strictly from official FDIC Call Report figures:
      1. Valuation vs Profitability (`P/TBV` vs `ROTCE` — Gordon Growth Bank Fair-Value spread)
      2. NIM & Operating Leverage (`NIM %`, QoQ bps inflection, Efficiency Ratio)
      3. Credit Quality & Velocity (`NPL %`, `NCO %`, QoQ NPL deterioration, Reserve Coverage)
      4. CRE Concentration Risk (`CRE / Tier 1 Capital` vs 300% Fed/FDIC regulatory threshold)
      5. Capital & Deposit Franchise (`CET1 %`, `Uninsured Deposits %`, `Loan-to-Deposit %`)
    """
    nim = _safe_float(latest.get("nim_pct"))
    prev_nim = _safe_float(prev_q.get("nim_pct")) if prev_q else None
    nim_qoq_bps = round((nim - prev_nim) * 100.0, 1) if (nim is not None and prev_nim is not None) else None

    rotce = _safe_float(latest.get("rotce_pct")) or _safe_float(latest.get("roe_pct"))
    eff = _safe_float(latest.get("efficiency_ratio_pct"))
    cet1 = _safe_float(latest.get("cet1_pct"))
    npl = _safe_float(latest.get("npl_pct"))
    prev_npl = _safe_float(prev_q.get("npl_pct")) if prev_q else None
    npl_qoq_bps = round((npl - prev_npl) * 100.0, 1) if (npl is not None and prev_npl is not None) else None

    nco = _safe_float(latest.get("nco_pct"))
    res_cov = _safe_float(latest.get("reserve_coverage_pct"))
    cre_t1 = _safe_float(latest.get("cre_to_tier1_pct"))
    unins = _safe_float(latest.get("uninsured_dep_pct"))
    ltd = _safe_float(latest.get("loan_to_dep_pct"))
    tce_usd = _safe_float(latest.get("tce_usd"))

    p_tbv: float | None = None
    if market_cap_usd and tce_usd and tce_usd > 0:
        raw_ptbv = float(market_cap_usd) / float(tce_usd)
        if 0.20 <= raw_ptbv <= 8.0:
            p_tbv = round(raw_ptbv, 2)

    pts = 0.0
    flags: list[str] = []

    # Pillar 1: P/TBV vs ROTCE fair-value spread (fair P/TBV ~ ROTCE / 10.5%)
    if p_tbv is not None and rotce is not None:
        fair_ptbv = max(0.55, min(2.60, rotce / 10.5))
        val_gap = (fair_ptbv - p_tbv) / max(0.5, fair_ptbv)
        if val_gap >= 0.18:
            pts += 0.28
        elif val_gap >= 0.06:
            pts += 0.14
        elif val_gap <= -0.25:
            pts -= 0.26
            flags.append(f"Rich P/TBV {p_tbv:.2f}x vs {rotce:.1f}% ROTCE")
        elif val_gap <= -0.10:
            pts -= 0.12
    elif rotce is not None:
        if rotce >= 15.0:
            pts += 0.16
        elif rotce < 8.5:
            pts -= 0.18

    # Pillar 2: NIM level, QoQ momentum & Efficiency
    if nim is not None:
        if nim >= 3.60:
            pts += 0.14
        elif nim >= 3.20:
            pts += 0.06
        elif nim < 2.65:
            pts -= 0.16
    if nim_qoq_bps is not None:
        if nim_qoq_bps >= 6.0:
            pts += 0.12
        elif nim_qoq_bps <= -6.0:
            pts -= 0.12
    if eff is not None:
        if eff <= 54.0:
            pts += 0.10
        elif eff >= 68.0:
            pts -= 0.12

    # Pillar 3: Credit Quality (NPL, NCO, QoQ trend & Reserve Coverage)
    if npl is not None:
        if npl <= 0.40:
            pts += 0.14
        elif npl >= 1.15:
            pts -= 0.24
            flags.append(f"Elevated NPL {npl:.2f}%")
        elif npl >= 0.80:
            pts -= 0.10
    if npl_qoq_bps is not None:
        if npl_qoq_bps >= 12.0:
            pts -= 0.12
            flags.append(f"NPL +{npl_qoq_bps:.0f}bps QoQ")
        elif npl_qoq_bps <= -8.0:
            pts += 0.08
    if nco is not None and nco >= 0.55:
        pts -= 0.14
    if res_cov is not None:
        if res_cov >= 200.0:
            pts += 0.08
        elif res_cov < 100.0:
            pts -= 0.14
            flags.append(f"Thin Reserves {res_cov:.0f}%")

    # Pillar 4: CRE Concentration vs 300% Fed/FDIC Guidance Line
    if cre_t1 is not None:
        if cre_t1 >= 340.0:
            pts -= 0.24
            flags.append(f"High CRE/T1 {cre_t1:.0f}%")
        elif cre_t1 >= 300.0:
            pts -= 0.12
            flags.append(f"CRE/T1 >300% ({cre_t1:.0f}%)")
        elif cre_t1 <= 200.0:
            pts += 0.10

    # Pillar 5: Capital (CET1) & Deposit Franchise (Uninsured %, LTD %)
    if cet1 is not None:
        if cet1 >= 12.0:
            pts += 0.14
        elif cet1 < 10.0:
            pts -= 0.18
            flags.append(f"Tight CET1 {cet1:.1f}%")
    if unins is not None:
        if unins <= 30.0:
            pts += 0.10
        elif unins >= 50.0:
            pts -= 0.14
            flags.append(f"High Uninsured Dep {unins:.0f}%")
    if ltd is not None and ltd >= 96.0:
        pts -= 0.10

    score = round(max(-0.95, min(0.95, pts)), 4)

    # Concise institutional receipt line
    parts: list[str] = []
    if p_tbv is not None:
        parts.append(f"P/TBV {p_tbv:.2f}x")
    if rotce is not None:
        parts.append(f"ROTCE {rotce:.1f}%")
    if nim is not None:
        d_str = f" ({nim_qoq_bps:+.0f}bp)" if nim_qoq_bps is not None else ""
        parts.append(f"NIM {nim:.2f}%{d_str}")
    if cet1 is not None:
        parts.append(f"CET1 {cet1:.1f}%")
    if cre_t1 is not None:
        parts.append(f"CRE/T1 {cre_t1:.0f}%")
    if npl is not None:
        parts.append(f"NPL {npl:.2f}%")
    if unins is not None:
        parts.append(f"Unins {unins:.0f}%")

    return {
        "bank_score": score,
        "p_tbv": p_tbv,
        "rotce_pct": rotce,
        "nim_pct": nim,
        "nim_qoq_bps": nim_qoq_bps,
        "cet1_pct": cet1,
        "cre_to_tier1_pct": cre_t1,
        "npl_pct": npl,
        "npl_qoq_bps": npl_qoq_bps,
        "uninsured_dep_pct": unins,
        "risk_flags": flags,
        "bank_note": " · ".join(parts),
        "report_date": str(latest.get("report_date") or ""),
    }
