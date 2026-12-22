"""Example Third-Party Paid Data Connector (Template).

Demonstrates how to plug any external paid data source (e.g., Ortex, Unusual Whales,
Polygon/Massive, Quartr, Glassnode, or internal research feeds) into Bud Fox Capital's
Graph 1 `evidence_snapshots` table in ~40 lines of Python.
"""

from __future__ import annotations

import os
from typing import Sequence

import httpx

from bfc.db import Database
from bfc.plugins.base import ConnectorReceipt, DataConnector


class ExampleVendorConnector(DataConnector):
    name = "example_paid_vendor"
    required_env_vars = ("EXAMPLE_VENDOR_API_KEY",)
    provides_domains = ("short_interest_snap",)

    def sync(self, db: Database, tickers: Sequence[str]) -> ConnectorReceipt:
        if not self.is_configured():
            return ConnectorReceipt(
                connector_name=self.name,
                tickers_processed=0,
                snapshots_written=0,
                skipped_reason="Set EXAMPLE_VENDOR_API_KEY in .env to enable",
            )

        api_key = os.environ["EXAMPLE_VENDOR_API_KEY"].strip()
        written = 0
        with db.connection() as conn, httpx.Client(timeout=15.0) as client:
            for tkr in tickers:
                row = conn.execute("SELECT id FROM companies WHERE ticker = %s", (tkr.upper(),)).fetchone()
                if not row:
                    continue
                # Replace URL with your vendor's real REST endpoint
                resp = client.get(
                    f"https://api.example-vendor.com/v1/short-interest/{tkr.upper()}",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                if resp.status_code != 200:
                    continue
                self.write_evidence_snapshot(
                    conn,
                    company_id=int(row["id"]),
                    snapshot_kind="vendor_short_interest",
                    payload=resp.json(),
                    source_url=str(resp.url),
                )
                written += 1
            conn.commit()
        return ConnectorReceipt(
            connector_name=self.name,
            tickers_processed=len(tickers),
            snapshots_written=written,
        )
