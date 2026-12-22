"""FREE FRED API ingestor for Macro, Treasury Curve & IG/HY Credit OAS Spreads.

Gives the Fixed Income & Macro desks institutional credit-cycle visibility for
$0/month (avoiding $1,500+/mo direct FINRA TRACE feeds during MVP/Tier B).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import httpx

from bfc.config import Settings
from bfc.db import Database

CORE_FRED_SERIES: dict[str, str] = {
    "DGS2": "2-Year Treasury Constant Maturity Rate",
    "DGS10": "10-Year Treasury Constant Maturity Rate",
    "T10Y2Y": "10Y minus 2Y Treasury Yield Curve Spread",
    "DFF": "Effective Federal Funds Rate",
    "BAMLC0A0CM": "ICE BofA US Corporate Investment Grade OAS",
    "BAMLH0A0HYM2": "ICE BofA US High Yield Index OAS",
    "VIXCLS": "CBOE Volatility Index (VIX)",
}


class FredIngestor:
    BASE = "https://api.stlouisfed.org/fred/series/observations"

    def __init__(self, settings: Settings, db: Database) -> None:
        self._api_key = settings.fred_api_key
        self._db = db

    def fetch_macro_credit_snapshot(self, lookback_obs: int = 1500) -> tuple[UUID, dict[str, Any]]:
        """Pulls up to ~6 years of daily observations for Treasury/OAS/VIX series and computes 5Y regimes."""
        if not self._api_key:
            raise ValueError("FRED_API_KEY is not configured in .env")

        results: dict[str, Any] = {}
        with httpx.Client(timeout=30.0) as client:
            for series_id, label in CORE_FRED_SERIES.items():
                resp = client.get(
                    self.BASE,
                    params={
                        "series_id": series_id,
                        "api_key": self._api_key,
                        "file_type": "json",
                        "sort_order": "desc",
                        "limit": lookback_obs,
                    },
                )
                resp.raise_for_status()
                obs = [
                    {"date": o["date"], "value": float(o["value"])}
                    for o in resp.json().get("observations", [])
                    if o.get("value") not in (None, "", ".")
                ]
                latest = obs[0] if obs else None
                prev = obs[1] if len(obs) > 1 else None
                vals = [o["value"] for o in obs]
                sorted_vals = sorted(vals)
                delta_1 = round(latest["value"] - prev["value"], 4) if (latest and prev) else None
                delta_20 = round(latest["value"] - obs[min(20, len(obs) - 1)]["value"], 4) if len(obs) > 2 else None
                delta_252 = round(latest["value"] - obs[min(252, len(obs) - 1)]["value"], 4) if len(obs) > 20 else None
                pct_rank = (
                    round(100.0 * sum(1 for v in vals if v <= latest["value"]) / len(vals), 1)
                    if (latest and vals)
                    else None
                )
                results[series_id] = {
                    "label": label,
                    "latest": latest,
                    "delta_1obs": delta_1,
                    "delta_20d": delta_20,
                    "delta_252d": delta_252,
                    "min_5y": round(sorted_vals[0], 4) if sorted_vals else None,
                    "median_5y": round(sorted_vals[len(sorted_vals) // 2], 4) if sorted_vals else None,
                    "max_5y": round(sorted_vals[-1], 4) if sorted_vals else None,
                    "percentile_5y": pct_rank,
                    "obs_count": len(vals),
                    "history_start": obs[-1]["date"] if obs else None,
                }

        snap_id = self._db.save_evidence_snapshot(
            company_id=None,
            source_vendor="fred",
            snapshot_kind="macro_credit",
            payload=results,
        )
        return snap_id, results
