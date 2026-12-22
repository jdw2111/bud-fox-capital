"""Institutional SEC EDGAR Warehouse Ingestor ($0 API cost).

Builds three deep persistent datasets on top of official SEC EDGAR endpoints:
  1. `company_financials`  : 5+ years of quarterly & annual GAAP statements (XBRL companyfacts)
  2. `sec_filings`         : Full-text 10-K, 10-Q & 8-K filings with extracted institutional sections
  3. `insider_transactions`: Parsed Form 4 XML open-market insider buys & sells with $ values

Complies strictly with SEC fair-access rules (declared User-Agent + <= 6 req/sec).
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.sec_warehouse")

# Ordered GAAP + IFRS concept aliases per financial line item
XBRL_CONCEPT_MAP: dict[str, tuple[str, list[str]]] = {
    "revenue_usd": (
        "USD",
        [
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "Revenues",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
            "HealthCareOrganizationRevenue",
            "Revenue",
        ],
    ),
    "gross_profit_usd": ("USD", ["GrossProfit"]),
    "operating_income_usd": ("USD", ["OperatingIncomeLoss", "ProfitLossFromOperatingActivities"]),
    "rd_expense_usd": ("USD", ["ResearchAndDevelopmentExpense", "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost", "ResearchAndDevelopmentExpenseRecognisedAsExpense"]),
    "net_income_usd": ("USD", ["NetIncomeLoss", "ProfitLoss", "ProfitLossAttributableToOwnersOfParent"]),
    "eps_diluted": ("USD/shares", ["EarningsPerShareDiluted", "EarningsPerShareBasic", "DilutedEarningsLossPerShare", "BasicEarningsLossPerShare"]),
    "cash_usd": (
        "USD",
        [
            "CashCashEquivalentsAndShortTermInvestments",
            "CashAndCashEquivalentsAtCarryingValue",
            "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            "CashAndCashEquivalents",
        ],
    ),
    "total_debt_usd": (
        "USD",
        [
            "LongTermDebtAndCapitalLeaseObligations",
            "LongTermDebt",
            "LongTermDebtNoncurrent",
            "DebtCurrent",
            "NoncurrentBorrowings",
            "Borrowings",
        ],
    ),
    "shareholders_equity_usd": (
        "USD",
        [
            "StockholdersEquity",
            "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "Equity",
            "EquityAttributableToOwnersOfParent",
        ],
    ),
    "operating_cf_usd": ("USD", ["NetCashProvidedByUsedInOperatingActivities", "CashFlowsFromUsedInOperatingActivities"]),
    "capex_usd": (
        "USD",
        [
            "PaymentsToAcquirePropertyPlantAndEquipment",
            "CapitalExpendituresIncurredButNotYetPaid",
            "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        ],
    ),
    "shares_diluted": (
        "shares",
        [
            "WeightedAverageNumberOfDilutedSharesOutstanding",
            "CommonStockSharesOutstanding",
            "AdjustedWeightedAverageShares",
            "WeightedAverageShares",
        ],
    ),
    "goodwill_usd": (
        "USD",
        [
            "Goodwill",
            "GoodwillGross",
        ],
    ),
    "acquisitions_cash_usd": (
        "USD",
        [
            "PaymentsToAcquireBusinessesNetOfCashAcquired",
            "PaymentsToAcquireBusinessesGross",
            "PaymentsToAcquireBusinessesAndInterestInAffiliates",
            "CashFlowsUsedInObtainingControlOfSubsidiariesOrOtherBusinessesClassifiedAsInvestingActivities",
        ],
    ),
}

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style|ix:header)[^>]*>.*?</\1>", flags=re.I | re.S)
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n{3,}")


def clean_sec_html_to_text(raw_html: str) -> str:
    """Strips HTML/iXBRL tags and normalizes whitespace into clean searchable text."""
    text = _SCRIPT_STYLE_RE.sub(" ", raw_html)
    text = re.sub(r"</?(p|div|tr|li|h[1-6]|br)[^>]*>", "\n", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    text = _WS_RE.sub(" ", text)
    lines = [ln.strip() for ln in text.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln)
    return _NL_RE.sub("\n\n", cleaned)


def extract_filing_sections(text: str, form_type: str) -> dict[str, str]:
    """Extracts high-signal institutional excerpts from 10-K, 10-Q, or 8-K text."""
    sections: dict[str, str] = {}
    if not text:
        return sections

    if form_type.startswith("8-K") or form_type.startswith("6-K"):
        # Capture the opening items & body of 8-K / foreign 6-K announcements
        m = re.search(r"Item\s+\d+\.\d+", text, flags=re.I)
        start = m.start() if m else 0
        sections["headline_items"] = text[start : start + 4500].strip()
        return sections

    if form_type in ("S-3", "S-3ASR", "424B5", "424B3", "S-1"):
        sections["offering_summary"] = text[:4500].strip()
        return sections

    def _find_best_slice(pattern: str, length: int = 3800) -> str | None:
        # Skip Table-of-Contents matches (often within first 12% of doc) by preferring the 2nd match if present
        matches = list(re.finditer(pattern, text, flags=re.I))
        if not matches:
            return None
        chosen = matches[1] if len(matches) >= 2 and matches[0].start() < len(text) * 0.15 else matches[0]
        return text[chosen.start() : chosen.start() + length].strip()

    if form_type.startswith("10-K"):
        for key, pat in (
            ("risk_factors", r"Item\s+1A\.?\s+Risk\s+Factors"),
            ("mda", r"Item\s+7\.?\s+Management['’]s\s+Discussion"),
            ("liquidity_debt", r"Liquidity\s+and\s+Capital\s+Resources"),
            ("customer_concentration", r"(major\s+customers?|customer\s+concentration|significant\s+customers?)"),
        ):
            sl = _find_best_slice(pat, 3500)
            if sl:
                sections[key] = sl
    elif form_type.startswith("20-F") or form_type.startswith("40-F"):
        for key, pat in (
            ("risk_factors", r"(?:Item\s+3\.?D\.?\s*Risk\s+Factors|Risk\s+Factors)"),
            ("mda", r"(?:Item\s+5\.?\s+Operating\s+and\s+Financial\s+Review|Management['’]s\s+Discussion)"),
            ("liquidity_debt", r"Liquidity\s+and\s+Capital\s+Resources"),
        ):
            sl = _find_best_slice(pat, 3500)
            if sl:
                sections[key] = sl
    elif form_type.startswith("10-Q"):
        for key, pat in (
            ("mda", r"Item\s+2\.?\s+Management['’]s\s+Discussion"),
            ("liquidity_debt", r"Liquidity\s+and\s+Capital\s+Resources"),
            ("risk_factors", r"Item\s+1A\.?\s+Risk\s+Factors"),
        ):
            sl = _find_best_slice(pat, 3500)
            if sl:
                sections[key] = sl

    if not sections:
        sections["excerpt"] = text[:4000].strip()
    return sections


def parse_form4_xml(xml_text: str) -> list[dict[str, Any]]:
    """Parses raw SEC Form 4 XML into structured insider buy/sell transactions."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    def _txt(node: ET.Element | None, path: str) -> str:
        if node is None:
            return ""
        el = node.find(path)
        return (el.text or "").strip() if el is not None else ""

    owner = root.find("reportingOwner")
    insider_name = _txt(owner, "reportingOwnerId/rptOwnerName") or "Unknown Insider"
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    insider_title = _txt(rel, "officerTitle")
    is_officer = _txt(rel, "isOfficer").lower() in ("1", "true")
    is_director = _txt(rel, "isDirector").lower() in ("1", "true")
    is_ten_pct = _txt(rel, "isTenPercentOwner").lower() in ("1", "true")

    # Detect 10b5-1 trading plan mention in footnotes or header flag
    full_lower = xml_text.lower()
    is_10b5_1 = ("10b5-1" in full_lower) or (_txt(root, "aff10b5One").lower() in ("1", "true"))

    out: list[dict[str, Any]] = []
    for tx in root.findall(".//nonDerivativeTransaction"):
        tx_date = _txt(tx, "transactionDate/value")
        code = _txt(tx, "transactionCoding/transactionCode").upper()
        if not code:
            continue
        ad = _txt(tx, "transactionAmounts/transactionAcquiredDisposedCode/value").upper()
        shares_raw = _txt(tx, "transactionAmounts/transactionShares/value")
        price_raw = _txt(tx, "transactionAmounts/transactionPricePerShare/value")
        after_raw = _txt(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")

        try:
            shares = float(shares_raw) if shares_raw else 0.0
        except ValueError:
            shares = 0.0
        try:
            price = float(price_raw) if price_raw else None
        except ValueError:
            price = None
        try:
            shares_after = float(after_raw) if after_raw else None
        except ValueError:
            shares_after = None

        dollar_val = round(shares * price, 2) if (shares > 0 and price is not None and price > 0) else None
        out.append(
            {
                "transaction_date": tx_date[:10] if tx_date else None,
                "insider_name": insider_name[:120],
                "insider_title": insider_title[:120],
                "is_officer": is_officer,
                "is_director": is_director,
                "is_ten_pct_owner": is_ten_pct,
                "tx_code": code[:6],
                "acquired_disposed": ad[:4],
                "shares": shares,
                "price_usd": price,
                "dollar_value_usd": dollar_val,
                "shares_after": shares_after,
                "is_10b5_1": is_10b5_1,
            }
        )
    return out


class SecWarehouseIngestor:
    """Resumable multi-year XBRL, full-text 10-K/10-Q/8-K, and Form 4 XML ingestor."""

    DATA_BASE = "https://data.sec.gov"
    ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"

    def __init__(self, settings: Settings, db: Database) -> None:
        self._db = db
        self._headers = {
            "User-Agent": settings.sec_edgar_user_agent,
            "Accept-Encoding": "gzip, deflate",
        }

    def _get(self, client: httpx.Client, url: str) -> httpx.Response:
        for attempt in range(3):
            resp = client.get(url)
            if resp.status_code in (429, 503):
                time.sleep(1.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp
        resp.raise_for_status()
        return resp

    def backfill_quarterly_financials(self, limit: int = 700, years: int = 6) -> dict[str, int]:
        """Extracts 5+ years of quarterly & annual GAAP statements from XBRL companyfacts."""
        cutoff = (date.today() - timedelta(days=years * 366)).isoformat()

        with self._db.connection() as conn:
            targets = conn.execute(
                """
                SELECT c.id, c.ticker, c.cik
                FROM companies c
                LEFT JOIN LATERAL (
                    SELECT count(*) AS cnt FROM company_financials cf WHERE cf.company_id = c.id
                ) f ON true
                WHERE c.is_active AND NOT c.is_etf AND c.cik IS NOT NULL
                ORDER BY (f.cnt = 0) DESC, COALESCE(c.adv_usd_20d, 0) DESC, c.id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()

        ok, err, total_periods = 0, 0, 0
        with httpx.Client(headers=self._headers, timeout=30.0) as client:
            for idx, row in enumerate(targets, 1):
                cid, ticker, cik = row["id"], row["ticker"], row["cik"].zfill(10)
                try:
                    resp = self._get(client, f"{self.DATA_BASE}/api/xbrl/companyfacts/CIK{cik}.json")
                    facts = resp.json().get("facts", {})
                    us_gaap = facts.get("us-gaap", {})
                    ifrs = facts.get("ifrs-full", {})
                    dei = facts.get("dei", {})

                    # Map (period_end, form_type) -> metric dict
                    periods: dict[tuple[str, str], dict[str, Any]] = {}

                    for col, (unit_key, concepts) in XBRL_CONCEPT_MAP.items():
                        for concept in concepts:
                            src = us_gaap.get(concept) or ifrs.get(concept) or dei.get(concept)
                            if not src:
                                continue
                            units_map = src.get("units", {})
                            units = units_map.get(unit_key, [])
                            if not units and unit_key == "USD":
                                # Foreign 20-F filers sometimes report in EUR/TWD/DKK/CNY; only fall back if no USD
                                for alt_u, alt_vals in units_map.items():
                                    if alt_u in ("USD", "EUR", "GBP", "CAD", "CHF") and alt_vals:
                                        units = alt_vals
                                        break
                            if not units:
                                continue
                            for u in units:
                                form = str(u.get("form") or "").strip()
                                if form not in ("10-Q", "10-K", "20-F", "40-F"):
                                    continue
                                end_dt = str(u.get("end") or "")[:10]
                                if not end_dt or end_dt < cutoff:
                                    continue
                                val = u.get("val")
                                if val is None:
                                    continue
                                # For 10-Q flow metrics (with a start date), prefer single-quarter (~75-110d) over YTD
                                start_dt = str(u.get("start") or "")[:10]
                                span_days = None
                                if start_dt:
                                    try:
                                        span_days = (date.fromisoformat(end_dt) - date.fromisoformat(start_dt)).days
                                    except ValueError:
                                        span_days = None
                                if form == "10-Q" and span_days is not None and span_days > 120:
                                    continue
                                if form in ("10-K", "20-F", "40-F") and span_days is not None and span_days < 300:
                                    continue

                                key = (end_dt, form)
                                rec = periods.setdefault(
                                    key,
                                    {
                                        "fiscal_period": str(u.get("fp") or ("FY" if form in ("10-K", "20-F", "40-F") else "Q"))[:6],
                                        "filed_date": str(u.get("filed") or "")[:10] or None,
                                    },
                                )
                                # Keep the first matching preferred concept alias, updating if newer filing
                                if col not in rec:
                                    rec[col] = float(val)
                                if u.get("filed") and (not rec["filed_date"] or str(u["filed"])[:10] > rec["filed_date"]):
                                    rec["filed_date"] = str(u["filed"])[:10]

                    rows_to_upsert: list[tuple[Any, ...]] = []
                    core_fields = (
                        "revenue_usd",
                        "gross_profit_usd",
                        "operating_income_usd",
                        "net_income_usd",
                        "eps_diluted",
                        "cash_usd",
                        "total_debt_usd",
                        "operating_cf_usd",
                    )
                    for (end_dt, form), rec in periods.items():
                        # Skip cover-page/share-only ghost dates that have no financial statement figures
                        if not any(rec.get(k) is not None for k in core_fields):
                            continue
                        ocf = rec.get("operating_cf_usd")
                        capex = rec.get("capex_usd")
                        fcf = (ocf - abs(capex)) if (ocf is not None and capex is not None) else None
                        rows_to_upsert.append(
                            (
                                cid,
                                end_dt,
                                rec["fiscal_period"],
                                form,
                                rec["filed_date"],
                                rec.get("revenue_usd"),
                                rec.get("gross_profit_usd"),
                                rec.get("operating_income_usd"),
                                rec.get("rd_expense_usd"),
                                rec.get("net_income_usd"),
                                rec.get("eps_diluted"),
                                rec.get("cash_usd"),
                                rec.get("total_debt_usd"),
                                rec.get("shareholders_equity_usd"),
                                ocf,
                                capex,
                                fcf,
                                rec.get("shares_diluted"),
                                rec.get("goodwill_usd"),
                                rec.get("acquisitions_cash_usd"),
                            )
                        )

                    if rows_to_upsert:
                        with self._db.connection() as conn:
                            with conn.cursor() as cur:
                                cur.executemany(
                                    """
                                    INSERT INTO company_financials (
                                        company_id, period_end, fiscal_period, form_type, filed_date,
                                        revenue_usd, gross_profit_usd, operating_income_usd, rd_expense_usd,
                                        net_income_usd, eps_diluted, cash_usd, total_debt_usd,
                                        shareholders_equity_usd, operating_cf_usd, capex_usd,
                                        free_cash_flow_usd, shares_diluted,
                                        goodwill_usd, acquisitions_cash_usd
                                    ) VALUES (
                                        %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                                    )
                                    ON CONFLICT (company_id, period_end, form_type) DO UPDATE SET
                                        filed_date = COALESCE(EXCLUDED.filed_date, company_financials.filed_date),
                                        revenue_usd = COALESCE(EXCLUDED.revenue_usd, company_financials.revenue_usd),
                                        gross_profit_usd = COALESCE(EXCLUDED.gross_profit_usd, company_financials.gross_profit_usd),
                                        operating_income_usd = COALESCE(EXCLUDED.operating_income_usd, company_financials.operating_income_usd),
                                        rd_expense_usd = COALESCE(EXCLUDED.rd_expense_usd, company_financials.rd_expense_usd),
                                        net_income_usd = COALESCE(EXCLUDED.net_income_usd, company_financials.net_income_usd),
                                        eps_diluted = COALESCE(EXCLUDED.eps_diluted, company_financials.eps_diluted),
                                        cash_usd = COALESCE(EXCLUDED.cash_usd, company_financials.cash_usd),
                                        total_debt_usd = COALESCE(EXCLUDED.total_debt_usd, company_financials.total_debt_usd),
                                        shareholders_equity_usd = COALESCE(EXCLUDED.shareholders_equity_usd, company_financials.shareholders_equity_usd),
                                        operating_cf_usd = COALESCE(EXCLUDED.operating_cf_usd, company_financials.operating_cf_usd),
                                        capex_usd = COALESCE(EXCLUDED.capex_usd, company_financials.capex_usd),
                                        free_cash_flow_usd = COALESCE(EXCLUDED.free_cash_flow_usd, company_financials.free_cash_flow_usd),
                                        shares_diluted = COALESCE(EXCLUDED.shares_diluted, company_financials.shares_diluted),
                                        goodwill_usd = COALESCE(EXCLUDED.goodwill_usd, company_financials.goodwill_usd),
                                        acquisitions_cash_usd = COALESCE(EXCLUDED.acquisitions_cash_usd, company_financials.acquisitions_cash_usd),
                                        updated_at = now()
                                    """,
                                    rows_to_upsert,
                                )
                            conn.commit()
                        total_periods += len(rows_to_upsert)
                    ok += 1
                    if idx % 50 == 0 or idx == len(targets):
                        log.info("Financials progress: %d/%d (ok=%d, periods=%d, err=%d)", idx, len(targets), ok, total_periods, err)
                    time.sleep(0.14)
                except Exception as exc:  # noqa: BLE001
                    err += 1
                    log.warning("Financials skip %s: %s", ticker, exc)

        return {"companies_ok": ok, "periods_saved": total_periods, "errors": err}

    def enrich_company_ma_xbrl(self, company_id: int, cik: str, *, years: int = 10) -> int:
        """Fast single-company SEC XBRL fetch populating goodwill_usd & acquisitions_cash_usd in company_financials."""
        cik_pad = str(cik or "").strip().zfill(10)
        if not cik_pad or cik_pad == "0000000000":
            return 0
        cutoff_iso = str(date.today() - timedelta(days=int(years) * 365 + 120))
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik_pad}.json"
        with httpx.Client(headers=self._headers, timeout=15.0, follow_redirects=True) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return 0
            facts = resp.json().get("facts") or {}
        gaap = facts.get("us-gaap") or {}
        ifrs = facts.get("ifrs-full") or {}
        taxonomies = [gaap, ifrs]

        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for col in ("goodwill_usd", "acquisitions_cash_usd"):
            unit_pref, concepts = XBRL_CONCEPT_MAP[col]
            is_duration = col == "acquisitions_cash_usd"
            for concept in concepts:
                cnode = None
                for tax in taxonomies:
                    if concept in tax:
                        cnode = tax[concept]
                        break
                if not cnode:
                    continue
                units = cnode.get("units") or {}
                items = units.get(unit_pref) or []
                for it in items:
                    form = str(it.get("form") or "").upper()
                    if form not in ("10-K", "10-Q", "20-F", "40-F"):
                        continue
                    end_s = str(it.get("end") or "")
                    if not end_s or end_s < cutoff_iso:
                        continue
                    fp = str(it.get("fp") or ("FY" if form in ("10-K", "20-F", "40-F") else "")).upper()
                    if is_duration and it.get("start"):
                        try:
                            dur = (date.fromisoformat(end_s) - date.fromisoformat(str(it["start"]))).days
                        except ValueError:
                            dur = 90
                        if form in ("10-K", "20-F", "40-F") and dur < 300:
                            continue
                        if form == "10-Q" and dur > 120:
                            continue
                    val = it.get("val")
                    if val is None:
                        continue
                    key = (end_s, form)
                    rec = by_key.setdefault(key, {"fp": fp or ("FY" if form in ("10-K", "20-F", "40-F") else "Q1")})
                    if col not in rec:
                        rec[col] = float(val)

        if not by_key:
            return 0
        updates = [
            (rec.get("goodwill_usd"), rec.get("acquisitions_cash_usd"), company_id, end_s, form)
            for (end_s, form), rec in by_key.items()
            if rec.get("goodwill_usd") is not None or rec.get("acquisitions_cash_usd") is not None
        ]
        if not updates:
            return 0
        with self._db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    UPDATE company_financials
                    SET goodwill_usd = COALESCE(%s, goodwill_usd),
                        acquisitions_cash_usd = COALESCE(%s, acquisitions_cash_usd),
                        updated_at = now()
                    WHERE company_id = %s AND period_end = %s::date AND form_type = %s
                    """,
                    updates,
                )
            conn.commit()
        return len(updates)

    def _iter_submission_filings(
        self,
        client: httpx.Client,
        subs: dict[str, Any],
        *,
        max_archive_files: int = 4,
    ):
        """Yields (form, filingDate, reportDate, accessionNumber, primaryDocument) across recent + archive JSONs."""
        recent = subs.get("filings", {}).get("recent", {})
        for rec in zip(
            recent.get("form", []),
            recent.get("filingDate", []),
            recent.get("reportDate", []),
            recent.get("accessionNumber", []),
            recent.get("primaryDocument", []),
        ):
            yield rec

        files = subs.get("filings", {}).get("files", []) or []
        for fmeta in files[:max_archive_files]:
            fname = fmeta.get("name")
            if not fname:
                continue
            try:
                time.sleep(0.13)
                arch = self._get(client, f"{self.DATA_BASE}/submissions/{fname}").json()
                for rec in zip(
                    arch.get("form", []),
                    arch.get("filingDate", []),
                    arch.get("reportDate", []),
                    arch.get("accessionNumber", []),
                    arch.get("primaryDocument", []),
                ):
                    yield rec
            except Exception as exc:  # noqa: BLE001
                log.debug("SEC archive file skip %s: %s", fname, exc)

    def backfill_fulltext_filings_and_form4(
        self,
        limit: int = 700,
        max_10k: int = 10,
        max_10q: int = 30,
        max_8k: int = 3,
        max_dilution: int = 3,
        max_form4: int = 5,
    ) -> dict[str, int]:
        """Downloads up to 10 years of full-text 10-K/10-Q + 8-K/S-3/424B5 filings & Form 4 XML."""
        with self._db.connection() as conn:
            targets = conn.execute(
                """
                SELECT c.id, c.ticker, c.cik
                FROM companies c
                LEFT JOIN LATERAL (
                    SELECT count(*) AS fcnt FROM sec_filings sf
                    WHERE sf.company_id = c.id AND sf.form_type IN ('10-K', '10-Q', '20-F', '40-F')
                ) s ON true
                WHERE c.is_active AND NOT c.is_etf AND c.cik IS NOT NULL
                ORDER BY
                    (s.fcnt < 20) DESC,
                    COALESCE(s.fcnt, 0) ASC,
                    COALESCE(c.adv_usd_20d, 0) DESC,
                    c.id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
            existing_acc = {
                r["accession_number"]
                for r in conn.execute("SELECT accession_number FROM sec_filings").fetchall()
            }
            existing_f4_acc = {
                r["accession_number"]
                for r in conn.execute("SELECT DISTINCT accession_number FROM insider_transactions").fetchall()
            }

        ok, err, filings_saved, f4_saved = 0, 0, 0, 0
        with httpx.Client(headers=self._headers, timeout=35.0, follow_redirects=True) as client:
            for idx, row in enumerate(targets, 1):
                cid, ticker, cik = row["id"], row["ticker"], row["cik"].zfill(10)
                cik_int = str(int(cik))
                try:
                    subs = self._get(client, f"{self.DATA_BASE}/submissions/CIK{cik}.json").json()
                    time.sleep(0.13)

                    wanted_filings: list[tuple[str, str, str | None, str, str]] = []
                    wanted_form4: list[tuple[str, str, str]] = []
                    counts = {"10-K": 0, "10-Q": 0, "8-K": 0, "DIL": 0, "4": 0}

                    for f, fd, rd, acc, pdoc in self._iter_submission_filings(client, subs):
                        if not acc or not pdoc:
                            continue
                        if f in ("10-K", "20-F", "40-F") and counts["10-K"] < max_10k:
                            counts["10-K"] += 1
                            if acc not in existing_acc:
                                wanted_filings.append((f, fd, rd or None, acc, pdoc))
                        elif f == "10-Q" and counts["10-Q"] < max_10q:
                            counts["10-Q"] += 1
                            if acc not in existing_acc:
                                wanted_filings.append((f, fd, rd or None, acc, pdoc))
                        elif f in ("8-K", "6-K") and counts["8-K"] < max_8k:
                            counts["8-K"] += 1
                            if acc not in existing_acc:
                                wanted_filings.append((f, fd, rd or None, acc, pdoc))
                        elif f in ("S-3", "S-3ASR", "424B5", "S-1") and counts["DIL"] < max_dilution:
                            counts["DIL"] += 1
                            if acc not in existing_acc:
                                wanted_filings.append((f, fd, rd or None, acc, pdoc))
                        elif f == "4" and counts["4"] < max_form4:
                            counts["4"] += 1
                            if acc not in existing_f4_acc:
                                wanted_form4.append((fd, acc, pdoc))
                        if (
                            counts["10-K"] >= max_10k
                            and counts["10-Q"] >= max_10q
                            and counts["8-K"] >= max_8k
                            and counts["DIL"] >= max_dilution
                            and counts["4"] >= max_form4
                        ):
                            break

                    # 1. Download & clean full-text 10-K / 10-Q / 8-K
                    for ftype, fd, rd, acc, pdoc in wanted_filings:
                        acc_nodash = acc.replace("-", "")
                        url = f"{self.ARCHIVES_BASE}/{cik_int}/{acc_nodash}/{pdoc}"
                        try:
                            doc_resp = self._get(client, url)
                            raw_bytes = doc_resp.content[:12_000_000]  # cap giant exhibit blobs at 12MB raw HTML
                            raw_str = raw_bytes.decode("utf-8", errors="ignore")
                            cleaned = clean_sec_html_to_text(raw_str)[:600_000]  # store up to 600k chars clean text
                            if len(cleaned) < 200:
                                continue
                            sha = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
                            sections = extract_filing_sections(cleaned, ftype)
                            with self._db.connection() as conn:
                                conn.execute(
                                    """
                                    INSERT INTO sec_filings (
                                        company_id, form_type, accession_number, filing_date, report_date,
                                        primary_doc, source_url, sha256, char_count, sections, full_text
                                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                                    ON CONFLICT (accession_number) DO NOTHING
                                    """,
                                    (
                                        cid,
                                        ftype,
                                        acc,
                                        fd,
                                        rd if rd else None,
                                        pdoc,
                                        url,
                                        sha,
                                        len(cleaned),
                                        json.dumps(sections),
                                        cleaned,
                                    ),
                                )
                                conn.commit()
                            existing_acc.add(acc)
                            filings_saved += 1
                            time.sleep(0.14)
                        except Exception as f_exc:  # noqa: BLE001
                            log.debug("Filing download skip %s %s: %s", ticker, acc, f_exc)

                    # 2. Download & parse raw Form 4 XML (strip XSLT prefix like xslF345X05/ to fetch raw XML)
                    for fd, acc, pdoc in wanted_form4:
                        acc_nodash = acc.replace("-", "")
                        raw_xml_name = pdoc.split("/")[-1]
                        if not raw_xml_name.lower().endswith(".xml"):
                            continue
                        url = f"{self.ARCHIVES_BASE}/{cik_int}/{acc_nodash}/{raw_xml_name}"
                        try:
                            xml_resp = self._get(client, url)
                            txs = parse_form4_xml(xml_resp.text)
                            if txs:
                                with self._db.connection() as conn:
                                    with conn.cursor() as cur:
                                        cur.executemany(
                                            """
                                            INSERT INTO insider_transactions (
                                                company_id, accession_number, filing_date, transaction_date,
                                                insider_name, insider_title, is_officer, is_director,
                                                is_ten_pct_owner, tx_code, acquired_disposed, shares,
                                                price_usd, dollar_value_usd, shares_after, is_10b5_1
                                            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                            ON CONFLICT (company_id, accession_number, insider_name, transaction_date, tx_code, shares)
                                            DO NOTHING
                                            """,
                                            [
                                                (
                                                    cid,
                                                    acc,
                                                    fd,
                                                    t["transaction_date"],
                                                    t["insider_name"],
                                                    t["insider_title"],
                                                    t["is_officer"],
                                                    t["is_director"],
                                                    t["is_ten_pct_owner"],
                                                    t["tx_code"],
                                                    t["acquired_disposed"],
                                                    t["shares"],
                                                    t["price_usd"],
                                                    t["dollar_value_usd"],
                                                    t["shares_after"],
                                                    t["is_10b5_1"],
                                                )
                                                for t in txs
                                            ],
                                        )
                                    conn.commit()
                                f4_saved += len(txs)
                            existing_f4_acc.add(acc)
                            time.sleep(0.13)
                        except Exception as x_exc:  # noqa: BLE001
                            log.debug("Form 4 skip %s %s: %s", ticker, acc, x_exc)

                    ok += 1
                    if idx % 25 == 0 or idx == len(targets):
                        log.info(
                            "SEC Corpus progress: %d/%d (ok=%d, filings=%d, form4_txs=%d, err=%d)",
                            idx,
                            len(targets),
                            ok,
                            filings_saved,
                            f4_saved,
                            err,
                        )
                except Exception as exc:  # noqa: BLE001
                    err += 1
                    log.warning("SEC Corpus skip %s: %s", ticker, exc)

        return {"companies_ok": ok, "filings_saved": filings_saved, "form4_txs_saved": f4_saved, "errors": err}
