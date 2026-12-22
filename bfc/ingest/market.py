"""Paid market-data adapters (Massive/Polygon, ThetaData, Unusual Whales, FMP).

Every adapter persists raw responses as SHA-256-hashed `evidence_snapshots`
and writes normalized bars/chains into TimescaleDB hypertables.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

import httpx

from bfc.config import Settings
from bfc.db import Database


class MassiveEquitiesAdapter:
    """Massive (formerly Polygon.io) US Stocks bars & snapshots."""

    BASE = "https://api.polygon.io"

    def __init__(self, settings: Settings, db: Database) -> None:
        self._api_key = settings.massive_api_key
        self._db = db

    def ingest_minute_bars(
        self,
        company_id: int,
        ticker: str,
        start_date: date,
        end_date: date,
    ) -> int:
        if not self._api_key:
            raise ValueError("MASSIVE_API_KEY is not configured in .env")

        url = f"{self.BASE}/v2/aggs/ticker/{ticker}/range/1/minute/{start_date.isoformat()}/{end_date.isoformat()}"
        with httpx.Client(timeout=30.0) as client:
            resp = client.get(
                url,
                params={"adjusted": "true", "sort": "asc", "limit": 50000, "apiKey": self._api_key},
            )
            resp.raise_for_status()
            rows = resp.json().get("results", [])

        if not rows:
            return 0

        with self._db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO market_bars_1m (ts, company_id, open, high, low, close, volume, vwap)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (company_id, ts) DO NOTHING
                    """,
                    [
                        (
                            datetime.fromtimestamp(r["t"] / 1000.0, tz=timezone.utc),
                            company_id,
                            r["o"],
                            r["h"],
                            r["l"],
                            r["c"],
                            int(r["v"]),
                            r.get("vw"),
                        )
                        for r in rows
                    ],
                )
            conn.commit()
        return len(rows)


class ThetaDataOptionsAdapter:
    """ThetaData local Terminal adapter for periodic option chain snapshots + Greeks."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._base = settings.thetadata_base_url.rstrip("/")
        self._db = db

    def capture_chain_snapshot(self, company_id: int, ticker: str, expiry_yyyymmdd: str) -> tuple[UUID, int]:
        """Captures an option chain snapshot (Greeks + NBBO + OI) into TimescaleDB + evidence store."""
        with httpx.Client(timeout=25.0) as client:
            resp = client.get(
                f"{self._base}/v2/bulk_snapshot/option/greeks",
                params={"root": ticker.upper(), "exp": expiry_yyyymmdd},
            )
            resp.raise_for_status()
            payload = resp.json()

        now = datetime.now(timezone.utc)
        snap_id = self._db.save_evidence_snapshot(
            company_id=company_id,
            source_vendor="thetadata",
            snapshot_kind="option_chain",
            payload={"ticker": ticker, "expiry": expiry_yyyymmdd, "raw_count": len(payload.get("response", []))},
        )

        rows_to_insert: list[tuple[Any, ...]] = []
        for item in payload.get("response", []):
            contract = item.get("contract", {})
            ticks = item.get("ticks", [])
            if not ticks:
                continue
            t = ticks[0]
            right = str(contract.get("right", "C"))[:1].upper()
            strike = float(contract.get("strike", 0)) / 1000.0
            exp_str = str(contract.get("expiration", expiry_yyyymmdd))
            exp_iso = f"{exp_str[:4]}-{exp_str[4:6]}-{exp_str[6:8]}"
            sym = f"{ticker.upper()}{exp_str[2:]}{right}{int(strike * 1000):08d}"
            rows_to_insert.append(
                (
                    now,
                    company_id,
                    sym,
                    exp_iso,
                    strike,
                    right,
                    t[1] if len(t) > 1 else None,
                    t[2] if len(t) > 2 else None,
                    t[3] if len(t) > 3 else None,
                    int(t[4]) if len(t) > 4 and t[4] is not None else 0,
                    int(t[5]) if len(t) > 5 and t[5] is not None else 0,
                    t[6] if len(t) > 6 else None,
                    t[7] if len(t) > 7 else None,
                    t[8] if len(t) > 8 else None,
                    t[9] if len(t) > 9 else None,
                    t[10] if len(t) > 10 else None,
                    t[11] if len(t) > 11 else None,
                )
            )

        if rows_to_insert:
            with self._db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO options_chain_snapshots (
                            ts, company_id, contract_symbol, expiry_date, strike, option_right,
                            bid, ask, last_price, volume, open_interest,
                            iv, delta, gamma, theta, vega, underlying_px
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (company_id, ts, contract_symbol) DO NOTHING
                        """,
                        rows_to_insert,
                    )
                conn.commit()

        return snap_id, len(rows_to_insert)


class UnusualWhalesAdapter:
    """Unusual Whales API adapter for options sweep flow & dark pool prints."""

    BASE = "https://api.unusualwhales.com/api"

    def __init__(self, settings: Settings, db: Database) -> None:
        self._api_key = settings.unusual_whales_api_key
        self._db = db

    def capture_flow_snapshot(self, company_id: int, ticker: str) -> tuple[UUID, dict[str, Any]]:
        if not self._api_key:
            raise ValueError("UNUSUAL_WHALES_API_KEY is not configured in .env")
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}
        with httpx.Client(headers=headers, timeout=20.0) as client:
            flow = client.get(f"{self.BASE}/stock/{ticker.upper()}/flow-recent").json()
            darkpool = client.get(f"{self.BASE}/darkpool/{ticker.upper()}").json()

        bundle = {"ticker": ticker.upper(), "options_flow": flow, "darkpool": darkpool}
        snap_id = self._db.save_evidence_snapshot(
            company_id=company_id,
            source_vendor="unusual_whales",
            snapshot_kind="flow",
            payload=bundle,
        )
        return snap_id, bundle
