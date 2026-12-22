"""FREE ClinicalTrials.gov API v2 ingestor for the conditional Biotech Catalyst desk.

Fetches active Phase 2 / Phase 3 trials for Healthcare & Biotechnology companies,
writes upcoming binary `clinical_readout` events into `corporate_events`, and
persists immutable `evidence_snapshots` for agent citation.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from bfc.db import Database


class ClinicalTrialsIngestor:
    BASE = "https://clinicaltrials.gov/api/v2/studies"

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _normalize_date(raw: str | None) -> str | None:
        if not raw:
            return None
        parts = raw.split("-")
        if len(parts) == 2:
            return f"{parts[0]}-{parts[1]}-01"
        if len(parts) == 3:
            return raw
        return None

    def ingest_company_trials(self, company_id: int, ticker: str, company_name: str, max_studies: int = 25) -> int:
        """Queries ClinicalTrials.gov v2 for active Phase 2/3 trials by sponsor name."""
        params = {
            "query.spons": company_name,
            "filter.overallStatus": "RECRUITING,ACTIVE_NOT_RECRUITING,ENROLLING_BY_INVITATION",
            "pageSize": max_studies,
            "format": "json",
        }
        studies: list[dict[str, Any]] = []
        with httpx.Client(timeout=25.0) as client:
            for attempt in range(4):
                resp = client.get(self.BASE, params=params)
                if resp.status_code == 429:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                studies = resp.json().get("studies", [])
                time.sleep(0.5)
                break

        parsed: list[dict[str, Any]] = []
        inserted = 0

        with self._db.connection() as conn:
            for st in studies:
                proto = st.get("protocolSection", {})
                ident = proto.get("identificationModule", {})
                design = proto.get("designModule", {})
                status = proto.get("statusModule", {})
                phases = design.get("phases", [])

                # Focus on market-moving Phase 2 / Phase 3 catalysts
                if not any(p in ("PHASE2", "PHASE3") for p in phases):
                    continue

                nct_id = ident.get("nctId")
                title = ident.get("briefTitle") or nct_id or "Clinical Trial"
                p_comp = self._normalize_date(status.get("primaryCompletionDateStruct", {}).get("date"))
                enrollment = design.get("enrollmentInfo", {}).get("count")

                record = {
                    "nct_id": nct_id,
                    "title": title,
                    "phases": phases,
                    "overall_status": status.get("overallStatus"),
                    "primary_completion_date": p_comp,
                    "enrollment": enrollment,
                }
                parsed.append(record)

                if nct_id:
                    cur = conn.execute(
                        """
                        INSERT INTO corporate_events
                            (company_id, event_type, title, event_date, is_binary, external_id, payload)
                        VALUES (%s, 'clinical_readout', %s, %s, true, %s, %s::jsonb)
                        ON CONFLICT (company_id, event_type, external_id) DO UPDATE
                        SET event_date = COALESCE(EXCLUDED.event_date, corporate_events.event_date),
                            payload = EXCLUDED.payload
                        """,
                        (
                            company_id,
                            f"{ticker} {'/'.join(phases)}: {title[:180]}",
                            p_comp,
                            nct_id,
                            httpx.Response(200, json=record).text,
                        ),
                    )
                    inserted += cur.rowcount
            conn.commit()

        self._db.save_evidence_snapshot(
            company_id=company_id,
            source_vendor="clinicaltrials",
            snapshot_kind="trial_record",
            payload={"ticker": ticker, "sponsor_query": company_name, "active_p2_p3_count": len(parsed), "trials": parsed},
        )
        return inserted
