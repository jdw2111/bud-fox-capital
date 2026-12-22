"""Lightweight Extension Seams for Bud Fox Capital (Open-Source Edition).

Three clean, minimal protocols with zero heavy plugin-framework bloat:
  1. `DataConnector` — plug in any paid or proprietary data vendor (FMP, Polygon, Ortex,
     Unusual Whales, Quartr, Glassnode, Bloomberg, internal SQL) by writing immutable
     SHA-256 `evidence_snapshots` into Graph 1.
  2. `load_custom_desks_from_dir()` — drop YAML desk definitions into `./desks/*.yaml`
     to register new sector- or industry-scoped specialist desks with zero core edits.
  3. `PaperBrokerAdapter` — plug in any paper brokerage (Alpaca, IBKR, Tradier, Schwab,
     crypto exchanges) behind a clean 4-method interface with mandatory paper-URL guardrails.
"""

from __future__ import annotations

import hashlib
import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import yaml

from bfc.db import Database


@dataclass(frozen=True)
class ConnectorReceipt:
    connector_name: str
    tickers_processed: int
    snapshots_written: int
    skipped_reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class DataConnector(ABC):
    """Base protocol for third-party free or paid data connectors writing into Graph 1."""

    name: str = "custom_connector"
    required_env_vars: tuple[str, ...] = ()
    provides_domains: tuple[str, ...] = ()

    def is_configured(self) -> bool:
        return all(bool(os.environ.get(k, "").strip()) for k in self.required_env_vars)

    def write_evidence_snapshot(
        self,
        conn,
        *,
        company_id: int,
        snapshot_kind: str,
        payload: dict[str, Any],
        source_url: str = "",
    ) -> str:
        """Persists an immutable SHA-256 Graph-1 evidence snapshot usable by specialist desks."""
        raw = json.dumps(payload, default=str, sort_keys=True)
        sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        row = conn.execute(
            """
            INSERT INTO evidence_snapshots (
                company_id, source_vendor, snapshot_kind, source_url, sha256, payload
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
            RETURNING id
            """,
            (company_id, self.name, snapshot_kind, source_url, sha, raw),
        ).fetchone()
        return str(row["id"]) if row else ""

    @abstractmethod
    def sync(self, db: Database, tickers: Sequence[str]) -> ConnectorReceipt:
        """Fetches vendor data for `tickers` and writes verified snapshots into Graph 1."""


class PaperBrokerAdapter(ABC):
    """Minimal 4-method adapter for paper-trading execution backends."""

    name: str = "custom_paper_broker"

    @abstractmethod
    def is_configured(self) -> bool:
        """Returns True if paper API credentials are present and verified as paper-only."""

    @abstractmethod
    def get_account_summary(self) -> dict[str, Any]:
        """Returns equity, cash, buying power, open positions & open orders."""

    @abstractmethod
    def submit_equity_order(
        self,
        *,
        ticker: str,
        side: str,
        notional_usd: float,
        spot_px: float,
    ) -> dict[str, Any]:
        """Submits a paper equity order (buy/sell) sized by risk-budget notional."""

    @abstractmethod
    def close_position(self, ticker: str) -> dict[str, Any]:
        """Closes an open paper position cleanly."""


def load_custom_desks_from_dir(
    db: Database,
    desks_dir: Path | str = Path("desks"),
) -> dict[str, Any]:
    """Loads declarative YAML specialist desk files from `desks/*.yaml` into `desk_registry`."""
    root = Path(desks_dir)
    if not root.exists():
        return {"loaded": 0, "desks": []}

    loaded: list[str] = []
    files = sorted(list(root.glob("*.yaml")) + list(root.glob("*.yml")))
    with db.connection() as conn:
        for fp in files:
            data = yaml.safe_load(fp.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict) or not data.get("code") or not data.get("system_prompt"):
                continue
            if data.get("enabled", False) is False:
                continue
            code = str(data["code"]).strip().lower()
            conn.execute(
                """
                INSERT INTO desk_registry (
                    code, name, category, desk_family, sector_filter, industry_filter,
                    exclude_sectors, model_tier, default_weight, default_ttl_hrs,
                    is_mandatory, enabled, system_prompt
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, TRUE, %s)
                ON CONFLICT (code) DO UPDATE SET
                    name = EXCLUDED.name,
                    category = EXCLUDED.category,
                    desk_family = EXCLUDED.desk_family,
                    sector_filter = EXCLUDED.sector_filter,
                    industry_filter = EXCLUDED.industry_filter,
                    exclude_sectors = EXCLUDED.exclude_sectors,
                    model_tier = EXCLUDED.model_tier,
                    default_weight = EXCLUDED.default_weight,
                    default_ttl_hrs = EXCLUDED.default_ttl_hrs,
                    enabled = TRUE,
                    system_prompt = EXCLUDED.system_prompt
                """,
                (
                    code,
                    str(data.get("name") or code),
                    str(data.get("category") or "domain_conditional"),
                    str(data.get("desk_family") or "fundamentals_credit"),
                    data.get("sector_filter"),
                    data.get("industry_filter"),
                    data.get("exclude_sectors"),
                    str(data.get("model_tier") or "reasoning"),
                    float(data.get("default_weight") or 1.25),
                    int(data.get("default_ttl_hrs") or 168),
                    str(data["system_prompt"]).strip(),
                ),
            )
            loaded.append(code)
        conn.commit()
    return {"loaded": len(loaded), "desks": loaded}
