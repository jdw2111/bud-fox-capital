"""Tier-1 Deterministic Screener ($0 LLM Cost).

Screens the full ~750-symbol universe in PostgreSQL/TimescaleDB and wakes the
Tier-2 Multi-Agent Planner ONLY on the highest-scoring catalysts/dislocations,
strictly bounded by per-pack daily trigger caps.
"""

from __future__ import annotations

from dataclasses import dataclass

from bfc.config import Settings
from bfc.db import Database


@dataclass(frozen=True)
class TriggerCandidate:
    company_id: int
    ticker: str
    sector: str
    pack_bucket: str  # 'core' | 'biotech'
    score: float
    reasons: list[str]
    adv_usd_20d: float = 0.0


def apply_daily_trigger_caps(
    candidates: list[TriggerCandidate],
    *,
    max_core: int,
    max_biotech: int,
) -> list[TriggerCandidate]:
    """Selects top candidates by score (tie-breaking on liquidity ADV, not alphabetically) while honoring caps."""
    ordered = sorted(candidates, key=lambda c: (-c.score, -float(c.adv_usd_20d or 0.0), c.ticker))
    selected: list[TriggerCandidate] = []
    seen_company: set[int] = set()
    core_cnt = 0
    bio_cnt = 0

    for c in ordered:
        if c.company_id in seen_company:
            continue
        if c.pack_bucket == "biotech":
            if bio_cnt >= max_biotech:
                continue
            bio_cnt += 1
        else:
            if core_cnt >= max_core:
                continue
            core_cnt += 1
        seen_company.add(c.company_id)
        selected.append(c)

    return selected


class Tier1Screener:
    """Runs SQL anomaly & catalyst queries and spawns Tier-2 explorations."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._settings = settings
        self._db = db

    def scan_candidates(self) -> list[TriggerCandidate]:
        """Scores companies across upcoming catalysts, unusual options volume, and price moves."""
        scored: dict[int, dict] = {}

        with self._db.connection() as conn:
            # 1. Upcoming binary catalysts within 30 days (FDA PDUFA, Phase 2/3, Earnings)
            cat_rows = conn.execute(
                """
                SELECT c.id AS company_id, c.ticker, c.sector, COALESCE(c.adv_usd_20d, 0)::float8 AS adv_usd_20d,
                       EXISTS (
                           SELECT 1 FROM universe_pack_members pm
                           WHERE pm.company_id = c.id AND pm.pack_code = 'healthcare_biotech_200'
                       ) AS in_biotech,
                       ev.event_type, ev.title, ev.event_date
                FROM corporate_events ev
                JOIN companies c ON c.id = ev.company_id
                WHERE c.is_active
                  AND ev.event_date BETWEEN CURRENT_DATE AND (CURRENT_DATE + INTERVAL '30 days')
                """
            ).fetchall()

            for r in cat_rows:
                cid = r["company_id"]
                bucket = "biotech" if (r["in_biotech"] or r["sector"] in ("Healthcare", "Biotechnology")) else "core"
                entry = scored.setdefault(
                    cid,
                    {"ticker": r["ticker"], "sector": r["sector"], "bucket": bucket, "score": 0.0, "adv": float(r["adv_usd_20d"] or 0.0), "reasons": []},
                )
                weight = 3.0 if r["event_type"] in ("fda_pdufa", "fda_adcomm", "clinical_readout") else 2.0
                entry["score"] += weight
                entry["reasons"].append(f"Upcoming {r['event_type']} on {r['event_date']}: {r['title'][:80]}")

            # 2. Recent S-3 shelf / dilution filings (past 7 days)
            s3_rows = conn.execute(
                """
                SELECT c.id AS company_id, c.ticker, c.sector, COALESCE(c.adv_usd_20d, 0)::float8 AS adv_usd_20d, ev.title, ev.event_date
                FROM corporate_events ev
                JOIN companies c ON c.id = ev.company_id
                WHERE c.is_active
                  AND ev.event_type IN ('s3_shelf','atm_offering')
                  AND ev.event_date >= (CURRENT_DATE - INTERVAL '7 days')
                """
            ).fetchall()
            for r in s3_rows:
                cid = r["company_id"]
                bucket = "biotech" if r["sector"] in ("Healthcare", "Biotechnology") else "core"
                entry = scored.setdefault(
                    cid,
                    {"ticker": r["ticker"], "sector": r["sector"], "bucket": bucket, "score": 0.0, "adv": float(r["adv_usd_20d"] or 0.0), "reasons": []},
                )
                entry["score"] += 2.2
                entry["reasons"].append(f"Dilution watch ({r['event_date']}): {r['title'][:80]}")

            # 3. Unusual options volume vs open interest (latest 24h snapshots)
            opt_rows = conn.execute(
                """
                SELECT c.id AS company_id, c.ticker, c.sector, COALESCE(c.adv_usd_20d, 0)::float8 AS adv_usd_20d,
                       SUM(o.volume) AS total_vol,
                       SUM(o.open_interest) AS total_oi,
                       ROUND(SUM(o.volume)::NUMERIC / NULLIF(SUM(o.open_interest), 0), 3) AS vol_oi_ratio
                FROM options_chain_snapshots o
                JOIN companies c ON c.id = o.company_id
                WHERE o.ts = (SELECT MAX(ts) FROM options_chain_snapshots o2 WHERE o2.company_id = o.company_id)
                  AND o.ts >= now() - INTERVAL '48 hours'
                  AND c.is_active
                GROUP BY c.id, c.ticker, c.sector, c.adv_usd_20d
                HAVING SUM(o.volume) >= 5000
                   AND SUM(o.volume)::NUMERIC / NULLIF(SUM(o.open_interest), 0) >= 0.35
                ORDER BY vol_oi_ratio DESC
                LIMIT 40
                """
            ).fetchall()
            for r in opt_rows:
                cid = r["company_id"]
                bucket = "biotech" if r["sector"] in ("Healthcare", "Biotechnology") else "core"
                entry = scored.setdefault(
                    cid,
                    {"ticker": r["ticker"], "sector": r["sector"], "bucket": bucket, "score": 0.0, "adv": float(r["adv_usd_20d"] or 0.0), "reasons": []},
                )
                entry["score"] += 2.5
                entry["reasons"].append(
                    f"Unusual options activity: vol={r['total_vol']} oi={r['total_oi']} ratio={r['vol_oi_ratio']}"
                )

            # 4. Equity price breakout (>= 4% daily move) or volume surge (>= 2.2x 20D avg)
            px_rows = conn.execute(
                """
                WITH daily AS (
                    SELECT company_id,
                           date_trunc('day', ts) AS day,
                           last(close, ts) AS close,
                           SUM(volume) AS vol
                    FROM market_bars_1m
                    WHERE ts >= now() - INTERVAL '45 days'
                    GROUP BY 1, 2
                ),
                ranked AS (
                    SELECT company_id, day, close, vol,
                           LAG(close) OVER (PARTITION BY company_id ORDER BY day) AS prev_close,
                           AVG(vol) OVER (PARTITION BY company_id ORDER BY day ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING) AS avg20_vol,
                           ROW_NUMBER() OVER (PARTITION BY company_id ORDER BY day DESC) AS rn
                    FROM daily
                )
                SELECT r.company_id, c.ticker, c.sector, COALESCE(c.adv_usd_20d, 0)::float8 AS adv_usd_20d,
                       ROUND(((r.close - r.prev_close) / NULLIF(r.prev_close, 0) * 100)::NUMERIC, 2) AS pct_chg,
                       ROUND((r.vol / NULLIF(r.avg20_vol, 0))::NUMERIC, 2) AS vol_ratio
                FROM ranked r
                JOIN companies c ON c.id = r.company_id
                WHERE r.rn = 1
                  AND c.is_active AND NOT c.is_etf
                  AND r.prev_close > 0
                  AND (
                      ABS((r.close - r.prev_close) / r.prev_close) >= 0.04
                      OR (r.avg20_vol > 0 AND r.vol / r.avg20_vol >= 2.2)
                  )
                ORDER BY ABS((r.close - r.prev_close) / r.prev_close) DESC
                LIMIT 50
                """
            ).fetchall()
            for r in px_rows:
                cid = r["company_id"]
                bucket = "biotech" if r["sector"] in ("Healthcare", "Biotechnology") else "core"
                entry = scored.setdefault(
                    cid,
                    {"ticker": r["ticker"], "sector": r["sector"], "bucket": bucket, "score": 0.0, "adv": float(r["adv_usd_20d"] or 0.0), "reasons": []},
                )
                entry["score"] += 2.0
                entry["reasons"].append(f"Tape move: {r['pct_chg']}% (vol {r['vol_ratio']}x 20D avg)")

        candidates = [
            TriggerCandidate(
                company_id=cid,
                ticker=v["ticker"],
                sector=v["sector"],
                pack_bucket=v["bucket"],
                score=round(v["score"], 3),
                reasons=v["reasons"],
                adv_usd_20d=float(v.get("adv") or 0.0),
            )
            for cid, v in scored.items()
        ]
        return apply_daily_trigger_caps(
            candidates,
            max_core=self._settings.max_daily_triggers_core,
            max_biotech=self._settings.max_daily_triggers_biotech,
        )

    def spawn_triggered_explorations(self, candidates: list[TriggerCandidate]) -> list[int]:
        """Creates open Tier-2 explorations for candidates that don't already have one today."""
        created_ids: list[int] = []
        with self._db.connection() as conn:
            for c in candidates:
                existing = conn.execute(
                    """
                    SELECT id FROM explorations
                    WHERE company_id = %s
                      AND status IN ('open','running')
                      AND created_at >= CURRENT_DATE
                    LIMIT 1
                    """,
                    (c.company_id,),
                ).fetchone()
                if existing:
                    continue

                mandate = (
                    f"Full multi-desk evaluation of {c.ticker} ({c.sector}) triggered by Tier-1 screener "
                    f"(score={c.score}): " + "; ".join(c.reasons[:3])
                )
                row = conn.execute(
                    """
                    INSERT INTO explorations (company_id, title, mandate, trigger_source, status, token_budget)
                    VALUES (%s, %s, %s, 'tier1_screener', 'open', %s)
                    RETURNING id
                    """,
                    (
                        c.company_id,
                        f"{c.ticker} Multi-Desk Cycle",
                        mandate,
                        self._settings.ticker_budget_tokens,
                    ),
                ).fetchone()
                assert row is not None
                exp_id = row["id"]

                # Create root `mandate` node anchored to the company
                node = conn.execute(
                    """
                    INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
                    VALUES (%s, 'mandate', 'open', 'tier1_screener', %s::jsonb)
                    RETURNING id
                    """,
                    (
                        exp_id,
                        f'{{"ticker":"{c.ticker}","trigger_score":{c.score}}}',
                    ),
                ).fetchone()
                assert node is not None
                conn.execute(
                    """
                    INSERT INTO exploration_anchors (node_id, company_id)
                    VALUES (%s, %s) ON CONFLICT DO NOTHING
                    """,
                    (node["id"], c.company_id),
                )
                created_ids.append(exp_id)
            conn.commit()
        return created_ids
