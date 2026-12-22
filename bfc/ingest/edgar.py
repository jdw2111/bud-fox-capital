"""FREE SEC EDGAR ingestor: CIK mapping, XBRL cash/burn/debt runway & S-3/8-K events.

Complies with SEC fair-access rules by sending a declared User-Agent header and
throttling requests below 10 req/sec.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database


@dataclass(frozen=True)
class RunwaySnapshot:
    ticker: str
    cik: str
    cash_usd: float | None
    quarterly_burn_usd: float | None
    runway_months: float | None
    total_debt_usd: float | None
    recent_s3_filings: list[dict[str, str]]


class EdgarIngestor:
    BASE = "https://data.sec.gov"

    def __init__(self, settings: Settings, db: Database) -> None:
        self._settings = settings
        self._db = db
        self._headers = {
            "User-Agent": settings.sec_edgar_user_agent,
            "Accept-Encoding": "gzip, deflate",
        }

    def sync_ciks(self) -> int:
        """Downloads SEC's official ticker->CIK map and updates matching companies."""
        with httpx.Client(headers=self._headers, timeout=30.0) as client:
            resp = client.get("https://www.sec.gov/files/company_tickers.json")
            resp.raise_for_status()
            data = resp.json()

        updated = 0
        with self._db.connection() as conn:
            for item in data.values():
                ticker = str(item.get("ticker", "")).upper().strip()
                cik = str(item.get("cik_str", "")).zfill(10)
                if not ticker or not cik:
                    continue
                cur = conn.execute(
                    "UPDATE companies SET cik = %s WHERE ticker = %s AND (cik IS NULL OR cik <> %s)",
                    (cik, ticker, cik),
                )
                updated += cur.rowcount
            conn.commit()
        return updated

    @staticmethod
    def _latest_usd_fact(facts: dict[str, Any], concepts: list[str]) -> float | None:
        us_gaap = facts.get("facts", {}).get("us-gaap", {})
        for concept in concepts:
            units = us_gaap.get(concept, {}).get("units", {}).get("USD", [])
            if not units:
                continue
            # Sort by end date descending, prefer 10-Q/10-K
            valid = [u for u in units if u.get("form") in ("10-Q", "10-K") and u.get("val") is not None]
            if not valid:
                continue
            valid.sort(key=lambda u: (u.get("end", ""), u.get("filed", "")), reverse=True)
            return float(valid[0]["val"])
        return None

    def ingest_company_fundamentals_and_filings(self, company_id: int, ticker: str, cik: str) -> RunwaySnapshot:
        """Fetches XBRL cash/burn/debt metrics + recent S-3/8-K filings with snapshot receipt."""
        cik_padded = cik.zfill(10)
        with httpx.Client(headers=self._headers, timeout=30.0) as client:
            facts_resp = client.get(f"{self.BASE}/api/xbrl/companyfacts/CIK{cik_padded}.json")
            facts_resp.raise_for_status()
            facts = facts_resp.json()
            time.sleep(0.15)
            sub_resp = client.get(f"{self.BASE}/submissions/CIK{cik_padded}.json")
            sub_resp.raise_for_status()
            subs = sub_resp.json()

        cash = self._latest_usd_fact(
            facts,
            [
                "CashCashEquivalentsAndShortTermInvestments",
                "CashAndCashEquivalentsAtCarryingValue",
            ],
        )
        op_cf = self._latest_usd_fact(facts, ["NetCashProvidedByUsedInOperatingActivities"])
        debt = self._latest_usd_fact(facts, ["LongTermDebt", "LongTermDebtNoncurrent", "DebtCurrent"])
        revenue = self._latest_usd_fact(
            facts,
            [
                "RevenueFromContractWithCustomerExcludingAssessedTax",
                "Revenues",
                "SalesRevenueNet",
            ],
        )
        net_income = self._latest_usd_fact(facts, ["NetIncomeLoss"])

        quarterly_burn = abs(op_cf) / 4.0 if (op_cf is not None and op_cf < 0) else None
        runway_months = round((cash / quarterly_burn) * 3.0, 1) if (cash and quarterly_burn and quarterly_burn > 0) else None

        recent = subs.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        descs = recent.get("primaryDocDescription", [])
        s3_filings: list[dict[str, str]] = []
        form4_filings: list[dict[str, str]] = []
        activist_13dg: list[dict[str, str]] = []
        recent_8k: list[dict[str, str]] = []

        with self._db.connection() as conn:
            for idx, (form, fdate, acc) in enumerate(zip(forms[:120], dates[:120], accessions[:120])):
                desc = str(descs[idx]) if idx < len(descs) and descs[idx] else ""
                if form in ("S-3", "S-3ASR", "424B5"):
                    s3_filings.append({"form": form, "filed": fdate, "accession": acc})
                    conn.execute(
                        """
                        INSERT INTO corporate_events (company_id, event_type, title, event_date, is_binary, external_id, payload)
                        VALUES (%s, 's3_shelf', %s, %s, false, %s, %s::jsonb)
                        ON CONFLICT (company_id, event_type, external_id) DO NOTHING
                        """,
                        (
                            company_id,
                            f"{ticker} SEC {form} shelf/offering filing",
                            fdate,
                            acc,
                            f'{{"form":"{form}","accession":"{acc}"}}',
                        ),
                    )
                elif form in ("4", "4/A"):
                    form4_filings.append({"form": form, "filed": fdate, "accession": acc})
                elif form.startswith("SC 13D") or form.startswith("SC 13G") or form.startswith("SCHEDULE 13"):
                    activist_13dg.append({"form": form, "filed": fdate, "accession": acc})
                elif form in ("8-K", "8-K/A") and len(recent_8k) < 8:
                    recent_8k.append({"form": form, "filed": fdate, "desc": desc[:80], "accession": acc})
            conn.commit()

        snapshot_payload = {
            "ticker": ticker,
            "cik": cik_padded,
            "cash_usd": cash,
            "operating_cash_flow_usd": op_cf,
            "revenue_usd": revenue,
            "net_income_usd": net_income,
            "quarterly_burn_usd": quarterly_burn,
            "runway_months": runway_months,
            "total_debt_usd": debt,
            "recent_s3_count": len(s3_filings),
            "recent_s3_filings": s3_filings[:5],
            "recent_form4_insider_count": len(form4_filings),
            "recent_form4_dates": [f["filed"] for f in form4_filings[:10]],
            "recent_13d_13g_count": len(activist_13dg),
            "recent_13d_13g_filings": activist_13dg[:6],
            "recent_8k_filings": recent_8k[:6],
        }
        self._db.save_evidence_snapshot(
            company_id=company_id,
            source_vendor="edgar",
            snapshot_kind="filing_excerpt",
            payload=snapshot_payload,
        )

        return RunwaySnapshot(
            ticker=ticker,
            cik=cik_padded,
            cash_usd=cash,
            quarterly_burn_usd=quarterly_burn,
            runway_months=runway_months,
            total_debt_usd=debt,
            recent_s3_filings=s3_filings[:5],
        )
