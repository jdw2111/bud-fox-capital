"""Full-Universe Multi-Desk Sweeper (Option A / Full Hybrid Coverage).

Resumable, batch-paced orchestrator that sweeps uncovered active non-ETF stocks
in the Bud Fox Capital universe through all eligible specialist desks (including
the mandatory Bear Critic), settles each exploration, and evaluates Tier-3
consensus after every batch so new signals and trade approvals stream live into
https://budfox.capital while the sweep runs.
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Sequence

from bfc.agents.consensus import ConsensusEvaluator
from bfc.agents.planner import Planner
from bfc.agents.worker import SpecialistWorker
from bfc.config import Settings
from bfc.db import Database
from bfc.llm.router import LLMRouter

log = logging.getLogger("bfc.sweeper")


@dataclass(frozen=True)
class SweepTarget:
    company_id: int
    ticker: str
    sector: str
    bucket: str  # 'core' | 'biotech' | 'crypto' | 'targeted'
    adv_usd_20d: int
    fresh_desks: int
    high_priority: bool = False


def interleave_sweep_targets(
    core: Sequence[SweepTarget],
    biotech: Sequence[SweepTarget],
    *,
    core_per_biotech: int = 2,
) -> list[SweepTarget]:
    """Interleaves core Big-3 and Healthcare/Biotech targets in a steady ratio."""
    ratio = max(1, int(core_per_biotech))
    out: list[SweepTarget] = []
    i, j = 0, 0
    while i < len(core) or j < len(biotech):
        for _ in range(ratio):
            if i < len(core):
                out.append(core[i])
                i += 1
        if j < len(biotech):
            out.append(biotech[j])
            j += 1
    return out


def order_desk_queue_lpt(
    desk_counts: dict[str, int],
    reasoning_desks: set[str],
) -> list[str]:
    """Builds a Longest-Processing-Time-first work list (reasoning desks first, interleaved)."""
    slow_desks = sorted([d for d, cnt in desk_counts.items() if cnt > 0 and d in reasoning_desks])
    fast_desks = sorted([d for d, cnt in desk_counts.items() if cnt > 0 and d not in reasoning_desks])

    queue: list[str] = []
    for group in (slow_desks, fast_desks):
        remaining = {d: desk_counts[d] for d in group}
        while any(v > 0 for v in remaining.values()):
            for d in group:
                if remaining[d] > 0:
                    queue.append(d)
                    remaining[d] -= 1
    return queue


class UniverseSweeper:
    """Batch-paced, resumable full-universe multi-desk research sweeper."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        workers: int = 24,
        batch_size: int = 15,
        min_desks: int = 10,
    ) -> None:
        self._settings = settings
        self._db = db
        self._workers = max(1, workers)
        self._batch_size = max(1, batch_size)
        self._min_desks = max(1, min_desks)
        self._router = LLMRouter(settings)
        self._planner = Planner(settings, db)
        self._consensus = ConsensusEvaluator(db)

    def select_uncovered_targets(self, limit: int = 0) -> list[SweepTarget]:
        """Returns uncovered active non-ETF stocks ordered by liquidity, interleaving Core & Biotech."""
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                WITH fresh AS (
                    SELECT company_id, count(DISTINCT desk_code) AS fresh_desks
                    FROM v_latest_fresh_verdicts
                    GROUP BY company_id
                )
                SELECT c.id AS company_id,
                       c.ticker,
                       COALESCE(c.sector, 'Unknown') AS sector,
                       COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) AS adv_score,
                       COALESCE(f.fresh_desks, 0) AS fresh_desks,
                       EXISTS (
                           SELECT 1 FROM universe_pack_members pm
                           WHERE pm.company_id = c.id AND pm.pack_code = 'healthcare_biotech_200'
                       ) AS in_biotech
                FROM companies c
                LEFT JOIN fresh f ON f.company_id = c.id
                WHERE c.is_active AND NOT c.is_etf
                  AND COALESCE(f.fresh_desks, 0) < %s
                ORDER BY adv_score DESC, c.ticker ASC
                """,
                (self._min_desks,),
            ).fetchall()

        core: list[SweepTarget] = []
        biotech: list[SweepTarget] = []
        for r in rows:
            is_bio = bool(r["in_biotech"]) or r["sector"] in ("Healthcare", "Biotechnology")
            t = SweepTarget(
                company_id=int(r["company_id"]),
                ticker=str(r["ticker"]),
                sector=str(r["sector"]),
                bucket="biotech" if is_bio else "core",
                adv_usd_20d=int(r["adv_score"] or 0),
                fresh_desks=int(r["fresh_desks"] or 0),
            )
            if is_bio:
                biotech.append(t)
            else:
                core.append(t)

        ordered = interleave_sweep_targets(core, biotech, core_per_biotech=2)
        if limit > 0:
            return ordered[:limit]
        return ordered

    def select_stale_targets(self, *, limit: int = 75) -> list[SweepTarget]:
        """Selects active non-ETF companies with >= 1 expired desk for low-cost rolling staleness refresh.

        Priority order:
          1. Open portfolio positions & watchlisted names with any expired desk
          2. Under-covered names (< 4 fresh desks)
          3. Most expired desks / oldest verdict timestamp (strict rolling rotation across all ~940 names)
        Always sets `high_priority=False` so cheap Tri-Lab models (Gemini Flash-Lite / GPT-5.4-Mini /
        Claude Haiku 5.5) handle routine staleness refreshes while Opus stays reserved for Tier-1 catalysts.
        """
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                WITH fresh AS (
                    SELECT company_id,
                           COUNT(DISTINCT desk_code) AS fresh_desks,
                           MIN(as_of_ts) AS oldest_fresh_ts
                    FROM v_latest_fresh_verdicts
                    GROUP BY company_id
                ),
                held AS (
                    SELECT DISTINCT company_id FROM model_portfolio_positions WHERE status = 'open'
                    UNION
                    SELECT DISTINCT company_id FROM user_trades WHERE status = 'open'
                    UNION
                    SELECT DISTINCT company_id FROM user_watchlist_items
                ),
                eligible AS (
                    SELECT c.id AS company_id,
                           COUNT(dr.code) AS eligible_desks
                    FROM companies c
                    JOIN desk_registry dr
                      ON dr.enabled = TRUE
                     AND dr.code <> 'trade_structurer'
                     AND (dr.sector_filter IS NULL OR COALESCE(c.sector, 'Unknown') = ANY(dr.sector_filter))
                     AND (dr.exclude_sectors IS NULL OR NOT (COALESCE(c.sector, 'Unknown') = ANY(dr.exclude_sectors)))
                     AND (dr.industry_filter IS NULL OR COALESCE(c.industry, '') = ANY(dr.industry_filter))
                    WHERE c.is_active AND NOT c.is_etf
                    GROUP BY c.id
                )
                SELECT c.id AS company_id,
                       c.ticker,
                       COALESCE(c.sector, 'Unknown') AS sector,
                       COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) AS adv_score,
                       COALESCE(f.fresh_desks, 0) AS fresh_desks,
                       GREATEST(0, COALESCE(el.eligible_desks, 7) - COALESCE(f.fresh_desks, 0)) AS expired_desks,
                       (h.company_id IS NOT NULL) AS is_held_or_watched,
                       f.oldest_fresh_ts
                FROM companies c
                JOIN eligible el ON el.company_id = c.id
                LEFT JOIN fresh f ON f.company_id = c.id
                LEFT JOIN held h ON h.company_id = c.id
                WHERE c.is_active AND NOT c.is_etf
                  AND GREATEST(0, COALESCE(el.eligible_desks, 7) - COALESCE(f.fresh_desks, 0)) >= 1
                ORDER BY
                    (h.company_id IS NOT NULL) DESC,
                    (COALESCE(f.fresh_desks, 0) < 4) DESC,
                    GREATEST(0, COALESCE(el.eligible_desks, 7) - COALESCE(f.fresh_desks, 0)) DESC,
                    f.oldest_fresh_ts ASC NULLS FIRST,
                    COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) DESC,
                    c.ticker ASC
                LIMIT %s
                """,
                (max(1, int(limit)),),
            ).fetchall()

        return [
            SweepTarget(
                company_id=int(r["company_id"]),
                ticker=str(r["ticker"]),
                sector=str(r["sector"]),
                bucket="watched" if r["is_held_or_watched"] else ("crypto" if r["sector"] == "Crypto" else "rolling"),
                adv_usd_20d=int(r["adv_score"] or 0),
                fresh_desks=int(r["fresh_desks"] or 0),
                high_priority=False,
            )
            for r in rows
        ]

    def _settle_prior_explorations_only(self, batch: Sequence[SweepTarget]) -> None:
        """Settles prior open explorations WITHOUT expiring fresh verdicts, so Planner dispatches ONLY expired desks."""
        cids = [t.company_id for t in batch]
        if not cids:
            return
        with self._db.connection() as conn:
            conn.execute(
                "UPDATE explorations SET status = 'settled' WHERE company_id = ANY(%s) AND status IN ('open','running')",
                (cids,),
            )
            conn.commit()

    def select_targets_by_tickers(self, tickers: Sequence[str]) -> list[SweepTarget]:
        """Selects specific active tickers (including Crypto or ETFs) for targeted multi-desk sweeps."""
        norm = [t.strip().upper() for t in tickers if t.strip()]
        if not norm:
            return []
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                WITH fresh AS (
                    SELECT company_id, count(DISTINCT desk_code) AS fresh_desks
                    FROM v_latest_fresh_verdicts
                    GROUP BY company_id
                )
                SELECT c.id AS company_id,
                       c.ticker,
                       COALESCE(c.sector, 'Unknown') AS sector,
                       COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) AS adv_score,
                       COALESCE(f.fresh_desks, 0) AS fresh_desks
                FROM companies c
                LEFT JOIN fresh f ON f.company_id = c.id
                WHERE c.is_active AND UPPER(c.ticker) = ANY(%s)
                ORDER BY array_position(%s::text[], UPPER(c.ticker))
                """,
                (norm, norm),
            ).fetchall()
        return [
            SweepTarget(
                company_id=int(r["company_id"]),
                ticker=str(r["ticker"]),
                sector=str(r["sector"]),
                bucket="crypto" if r["sector"] == "Crypto" else "targeted",
                adv_usd_20d=int(r["adv_score"] or 0),
                fresh_desks=int(r["fresh_desks"] or 0),
            )
            for r in rows
        ]

    def select_all_active_targets(self, *, limit: int = 0, opus_top_n: int = 150) -> list[SweepTarget]:
        """Selects ALL active non-ETF symbols (Core + Biotech + Crypto) for a full-population refresh.

        Marks the top `opus_top_n` most liquid symbols as `high_priority=True` so Claude Opus 5.5
        runs their Adversarial Thesis Challenger & FDA Clinical Catalyst desks.
        """
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.id AS company_id,
                       c.ticker,
                       COALESCE(c.sector, 'Unknown') AS sector,
                       COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) AS adv_score,
                       EXISTS (
                           SELECT 1 FROM universe_pack_members pm
                           WHERE pm.company_id = c.id AND pm.pack_code = 'healthcare_biotech_200'
                       ) AS in_biotech
                FROM companies c
                WHERE c.is_active AND NOT c.is_etf
                ORDER BY adv_score DESC, c.ticker ASC
                """
            ).fetchall()

        core: list[SweepTarget] = []
        biotech: list[SweepTarget] = []
        for idx, r in enumerate(rows):
            is_bio = bool(r["in_biotech"]) or r["sector"] in ("Healthcare", "Biotechnology")
            is_cry = r["sector"] == "Crypto"
            t = SweepTarget(
                company_id=int(r["company_id"]),
                ticker=str(r["ticker"]),
                sector=str(r["sector"]),
                bucket="crypto" if is_cry else ("biotech" if is_bio else "core"),
                adv_usd_20d=int(r["adv_score"] or 0),
                fresh_desks=0,
                high_priority=(idx < int(opus_top_n)),
            )
            if is_bio:
                biotech.append(t)
            else:
                core.append(t)

        ordered = interleave_sweep_targets(core, biotech, core_per_biotech=2)
        if limit > 0:
            return ordered[:limit]
        return ordered

    def select_stale_targets(self, *, limit: int = 75) -> list[SweepTarget]:
        """Selects active non-ETF companies with >= 1 expired desk for low-cost rolling staleness refresh.

        Priority order:
          1. Open portfolio positions & watchlisted names with any expired desk
          2. Under-covered names (< 4 fresh desks)
          3. Most expired desks / oldest verdict timestamp (strict rolling rotation across all ~940 names)
        Always sets `high_priority=False` so cheap Tri-Lab models (Gemini Flash-Lite / GPT-5.4-Mini /
        Claude Haiku 5.5) handle routine staleness refreshes while Opus stays reserved for Tier-1 catalysts.
        """
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                WITH fresh AS (
                    SELECT company_id,
                           COUNT(DISTINCT desk_code) AS fresh_desks,
                           MIN(as_of_ts) AS oldest_fresh_ts
                    FROM v_latest_fresh_verdicts
                    GROUP BY company_id
                ),
                held AS (
                    SELECT DISTINCT company_id FROM model_portfolio_positions WHERE status = 'open'
                    UNION
                    SELECT DISTINCT company_id FROM user_trades WHERE status = 'open'
                    UNION
                    SELECT DISTINCT company_id FROM user_watchlist_items
                ),
                eligible AS (
                    SELECT c.id AS company_id,
                           COUNT(dr.code) AS eligible_desks
                    FROM companies c
                    JOIN desk_registry dr
                      ON dr.enabled = TRUE
                     AND dr.code <> 'trade_structurer'
                     AND (dr.sector_filter IS NULL OR COALESCE(c.sector, 'Unknown') = ANY(dr.sector_filter))
                     AND (dr.exclude_sectors IS NULL OR NOT (COALESCE(c.sector, 'Unknown') = ANY(dr.exclude_sectors)))
                     AND (dr.industry_filter IS NULL OR COALESCE(c.industry, '') = ANY(dr.industry_filter))
                    WHERE c.is_active AND NOT c.is_etf
                    GROUP BY c.id
                )
                SELECT c.id AS company_id,
                       c.ticker,
                       COALESCE(c.sector, 'Unknown') AS sector,
                       COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) AS adv_score,
                       COALESCE(f.fresh_desks, 0) AS fresh_desks,
                       GREATEST(0, COALESCE(el.eligible_desks, 7) - COALESCE(f.fresh_desks, 0)) AS expired_desks,
                       (h.company_id IS NOT NULL) AS is_held_or_watched,
                       f.oldest_fresh_ts
                FROM companies c
                JOIN eligible el ON el.company_id = c.id
                LEFT JOIN fresh f ON f.company_id = c.id
                LEFT JOIN held h ON h.company_id = c.id
                WHERE c.is_active AND NOT c.is_etf
                  AND GREATEST(0, COALESCE(el.eligible_desks, 7) - COALESCE(f.fresh_desks, 0)) >= 1
                ORDER BY
                    (h.company_id IS NOT NULL) DESC,
                    (COALESCE(f.fresh_desks, 0) < 4) DESC,
                    GREATEST(0, COALESCE(el.eligible_desks, 7) - COALESCE(f.fresh_desks, 0)) DESC,
                    f.oldest_fresh_ts ASC NULLS FIRST,
                    COALESCE(c.adv_usd_20d, c.market_cap_usd / 250, 0) DESC,
                    c.ticker ASC
                LIMIT %s
                """,
                (max(1, int(limit)),),
            ).fetchall()

        return [
            SweepTarget(
                company_id=int(r["company_id"]),
                ticker=str(r["ticker"]),
                sector=str(r["sector"]),
                bucket="watched" if r["is_held_or_watched"] else ("crypto" if r["sector"] == "Crypto" else "rolling"),
                adv_usd_20d=int(r["adv_score"] or 0),
                fresh_desks=int(r["fresh_desks"] or 0),
                high_priority=False,
            )
            for r in rows
        ]

    def _settle_prior_explorations_only(self, batch: Sequence[SweepTarget]) -> None:
        """Settles prior open explorations WITHOUT expiring fresh verdicts, so Planner dispatches ONLY expired desks."""
        cids = [t.company_id for t in batch]
        if not cids:
            return
        with self._db.connection() as conn:
            conn.execute(
                "UPDATE explorations SET status = 'settled' WHERE company_id = ANY(%s) AND status IN ('open','running')",
                (cids,),
            )
            conn.commit()

    def _expire_batch_verdicts_for_refresh(self, batch: Sequence[SweepTarget]) -> None:
        """Marks prior verdicts stale ONLY for the active batch right before re-sweeping (no blank UI)."""
        cids = [t.company_id for t in batch]
        if not cids:
            return
        with self._db.connection() as conn:
            conn.execute(
                "UPDATE desk_verdicts SET is_stale = TRUE WHERE company_id = ANY(%s) AND NOT is_stale",
                (cids,),
            )
            conn.execute(
                "UPDATE explorations SET status = 'settled' WHERE company_id = ANY(%s) AND status IN ('open','running')",
                (cids,),
            )
            conn.commit()

    def _ensure_explorations(self, batch: Sequence[SweepTarget]) -> list[int]:
        """Reuses existing open/running exploration or creates a fresh universe_sweep exploration."""
        exp_ids: list[int] = []
        with self._db.connection() as conn:
            for t in batch:
                existing = conn.execute(
                    """
                    SELECT id FROM explorations
                    WHERE company_id = %s AND status IN ('open','running')
                    ORDER BY id DESC LIMIT 1
                    """,
                    (t.company_id,),
                ).fetchone()
                if existing:
                    exp_ids.append(int(existing["id"]))
                    continue

                mandate = (
                    f"Full multi-desk baseline research sweep for {t.ticker} ({t.sector}) "
                    f"across all eligible specialist desks and mandatory Adversarial Challenger."
                )
                row = conn.execute(
                    """
                    INSERT INTO explorations (company_id, title, mandate, trigger_source, status, token_budget)
                    VALUES (%s, %s, %s, 'universe_sweep', 'open', %s)
                    RETURNING id
                    """,
                    (
                        t.company_id,
                        f"{t.ticker} Tri-Lab Multi-Desk Sweep",
                        mandate,
                        self._settings.ticker_budget_tokens,
                    ),
                ).fetchone()
                assert row is not None
                exp_id = int(row["id"])

                node = conn.execute(
                    """
                    INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
                    VALUES (%s, 'mandate', 'open', 'universe_sweep', %s::jsonb)
                    RETURNING id
                    """,
                    (
                        exp_id,
                        json.dumps(
                            {
                                "ticker": t.ticker,
                                "bucket": t.bucket,
                                "sweep": "trilab_refresh",
                                "high_priority": bool(t.high_priority),
                            }
                        ),
                    ),
                ).fetchone()
                assert node is not None
                conn.execute(
                    "INSERT INTO exploration_anchors (node_id, company_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (node["id"], t.company_id),
                )
                exp_ids.append(exp_id)
            conn.commit()
        return exp_ids

    def _reasoning_desk_codes(self) -> set[str]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT code FROM desk_registry WHERE enabled = true AND model_tier = 'reasoning'"
            ).fetchall()
        return {str(r["code"]) for r in rows}

    def _drain_batch_intents(self, exp_ids: list[int], reasoning_desks: set[str], phase_label: str) -> int:
        """Drains all open intents for `exp_ids` concurrently using LPT desk scheduling."""
        total_executed = 0
        wait_loops = 0

        while True:
            with self._db.connection() as conn:
                open_rows = conn.execute(
                    """
                    SELECT desk_code, count(*) AS cnt
                    FROM exploration_nodes
                    WHERE exploration_id = ANY(%s)
                      AND kind = 'intent'
                      AND state = 'open'
                      AND desk_code IS NOT NULL
                    GROUP BY desk_code
                    """,
                    (exp_ids,),
                ).fetchall()
                running_row = conn.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM exploration_nodes
                    WHERE exploration_id = ANY(%s)
                      AND kind = 'intent'
                      AND state = 'running'
                    """,
                    (exp_ids,),
                ).fetchone()

            desk_counts = {str(r["desk_code"]): int(r["cnt"]) for r in open_rows}
            running_cnt = int(running_row["cnt"]) if running_row else 0

            if not desk_counts:
                if running_cnt == 0 or wait_loops >= 30:
                    if running_cnt > 0:
                        log.warning(
                            "Phase %s proceeding with %s still-running intent(s) held by another worker.",
                            phase_label,
                            running_cnt,
                        )
                    break
                wait_loops += 1
                time.sleep(3.0)
                continue

            wait_loops = 0
            work_queue = order_desk_queue_lpt(desk_counts, reasoning_desks)

            def _run_one(idx_desk: tuple[int, str]) -> int | None:
                idx, desk_code = idx_desk
                worker = SpecialistWorker(desk_code, f"sweep-{desk_code}-{idx % self._workers}", self._db, self._router)
                return worker.run_once()

            with ThreadPoolExecutor(max_workers=self._workers) as pool:
                futures = [pool.submit(_run_one, (i, d)) for i, d in enumerate(work_queue)]
                for fut in as_completed(futures):
                    try:
                        if fut.result() is not None:
                            total_executed += 1
                    except Exception:  # noqa: BLE001
                        log.exception("Unexpected error in sweep worker thread")

        return total_executed

    def _count_credit_errors(self, exp_ids: list[int], since: datetime | None = None) -> int:
        with self._db.connection() as conn:
            if since is not None:
                row = conn.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM activity_log
                    WHERE exploration_id = ANY(%s)
                      AND kind = 'error'
                      AND created_at >= %s
                      AND (summary ILIKE '%%402%%' OR summary ILIKE '%%insufficient credits%%')
                    """,
                    (exp_ids, since),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM activity_log
                    WHERE exploration_id = ANY(%s)
                      AND kind = 'error'
                      AND (summary ILIKE '%%402%%' OR summary ILIKE '%%insufficient credits%%')
                    """,
                    (exp_ids,),
                ).fetchone()
        return int(row["cnt"]) if row else 0

    def run(
        self,
        *,
        limit: int = 0,
        tickers: Sequence[str] | None = None,
        refresh_all: bool = False,
        stale_rolling: bool = False,
        opus_top_n: int = 150,
        skip_price_preflight: bool = False,
    ) -> dict[str, int | bool]:
        """Executes the full-universe, targeted-tickers, rolling-staleness, or tri-lab full-refresh sweep."""
        if tickers:
            raw_t = self.select_targets_by_tickers(tickers)
            top_ids = {
                t.company_id
                for t in sorted(raw_t, key=lambda x: x.adv_usd_20d, reverse=True)[: max(0, int(opus_top_n))]
            }
            targets = [
                SweepTarget(
                    company_id=t.company_id,
                    ticker=t.ticker,
                    sector=t.sector,
                    bucket=t.bucket,
                    adv_usd_20d=t.adv_usd_20d,
                    fresh_desks=t.fresh_desks,
                    high_priority=(t.company_id in top_ids),
                )
                for t in raw_t
            ]
        elif stale_rolling:
            targets = self.select_stale_targets(limit=limit or 75)
        elif refresh_all:
            targets = self.select_all_active_targets(limit=limit, opus_top_n=opus_top_n)
        else:
            targets = self.select_uncovered_targets(limit=limit)
        total_targets = len(targets)
        if total_targets == 0:
            log.info("All active non-ETF stocks already meet >= %s fresh desks. Nothing to sweep.", self._min_desks)
            return {"targets": 0, "companies_swept": 0, "intents_executed": 0, "approvals_enqueued": 0, "halted_402": False}

        reasoning_desks = self._reasoning_desk_codes()
        num_batches = (total_targets + self._batch_size - 1) // self._batch_size
        started_at = time.monotonic()

        # Price-Preflight Budget Gate: validate primary + failover OpenRouter pricing BEFORE burning a dollar
        if not skip_price_preflight:
            has_hp = any(t.high_priority for t in targets)
            pf = self._router.preflight_pricing_check(
                desk_codes=reasoning_desks,
                include_high_priority=has_hp,
                enforce=True,
            )
            log.info(
                "Price-Preflight Budget Gate PASSED (%s routes verified, priority=%s).",
                pf.get("checked_count", 0),
                has_hp,
            )

        log.info(
            "Starting Option A Full-Universe Sweep: %s uncovered stocks (%s batches of %s, %s concurrent workers).",
            total_targets,
            num_batches,
            self._batch_size,
            self._workers,
        )

        companies_swept = 0
        total_intents = 0
        total_approvals = 0
        halted_402 = False

        for b_idx in range(num_batches):
            batch = targets[b_idx * self._batch_size : (b_idx + 1) * self._batch_size]
            tickers = [t.ticker for t in batch]
            b_start = time.monotonic()
            b_started_utc = datetime.now(timezone.utc)
            log.info(
                "Batch %s/%s starting (%s stocks): %s",
                b_idx + 1,
                num_batches,
                len(batch),
                ", ".join(tickers),
            )

            if refresh_all:
                self._expire_batch_verdicts_for_refresh(batch)
            elif stale_rolling:
                self._settle_prior_explorations_only(batch)

            exp_ids = self._ensure_explorations(batch)

            # Pass 1: Plan all normal + conditional specialist desks, then drain in parallel (LPT order)
            for eid in exp_ids:
                self._planner.plan_exploration(eid)
            n1 = self._drain_batch_intents(exp_ids, reasoning_desks, f"batch-{b_idx + 1}-desks")

            # Pass 2: Plan mandatory Bear Critic across all stocks with >= 5 peer verdicts, then drain in parallel
            for eid in exp_ids:
                self._planner.plan_exploration(eid)
            n2 = self._drain_batch_intents(exp_ids, reasoning_desks, f"batch-{b_idx + 1}-bear")

            # Pass 3: Final planner pass to cleanly settle completed explorations
            for eid in exp_ids:
                self._planner.plan_exploration(eid)

            # Live-stream new consensus signals & trade approvals after every batch
            approvals = self._consensus.evaluate_and_enqueue_approvals()

            # Record structured thesis baseline snapshots & auto-resolve any completed premise revocations
            try:
                from bfc.ops.thesis_drift import auto_resolve_completed_revocations, record_thesis_snapshot

                with self._db.connection() as conn:
                    batch_cids = [t.company_id for t in batch]
                    for cid in batch_cids:
                        record_thesis_snapshot(conn, cid, snapshot_kind="sweep")
                    auto_resolve_completed_revocations(conn, batch_cids)
                    conn.commit()
            except Exception as exc:  # noqa: BLE001
                log.debug("Post-batch thesis snapshot skipped: %s", exc)

            companies_swept += len(batch)
            total_intents += n1 + n2
            total_approvals += len(approvals)

            batch_sec = time.monotonic() - b_start
            elapsed_sec = time.monotonic() - started_at
            rate = companies_swept / max(elapsed_sec, 1.0)
            eta_min = (total_targets - companies_swept) / max(rate, 1e-6) / 60.0

            log.info(
                "Batch %s/%s DONE in %.1fs: %s/%s stocks swept (+%s desk calls, +%s approvals) | elapsed=%.1fm ETA=%.1fm",
                b_idx + 1,
                num_batches,
                batch_sec,
                companies_swept,
                total_targets,
                n1 + n2,
                len(approvals),
                elapsed_sec / 60.0,
                eta_min,
            )

            # Safety guard: halt gracefully if OpenRouter credits are exhausted (HTTP 402)
            credit_errs = self._count_credit_errors(exp_ids, since=b_started_utc)
            if credit_errs >= 5:
                log.error(
                    "HALTING SWEEP: Detected %s OpenRouter HTTP 402 (credits exhausted) errors in batch %s. "
                    "Top up credits and re-run `bfc sweep-universe` to resume seamlessly.",
                    credit_errs,
                    b_idx + 1,
                )
                halted_402 = True
                break

        summary: dict[str, int | bool] = {
            "targets": total_targets,
            "companies_swept": companies_swept,
            "intents_executed": total_intents,
            "approvals_enqueued": total_approvals,
            "halted_402": halted_402,
        }
        log.info("Full-Universe Sweep finished: %s", summary)
        return summary


def backfill_missing_bear_critics(
    db: Database,
    settings: Settings,
    *,
    min_peer_desks: int = 4,
    workers: int = 10,
    limit: int = 200,
    opus_top_n: int = 20,
) -> dict[str, int]:
    """Finds active non-ETF companies with >= min_peer_desks verified peer verdicts
    but NO fresh verified `bear_critic`, and runs `bear_critic` in parallel so no
    covered company is gated out of consensus."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            WITH fresh AS (
                SELECT company_id,
                       count(DISTINCT desk_code) FILTER (WHERE desk_code <> 'bear_critic' AND verified_provenance) AS spec_verified,
                       bool_or(desk_code = 'bear_critic' AND verified_provenance) AS has_verified_bear
                FROM v_latest_fresh_verdicts
                GROUP BY company_id
            )
            SELECT c.id AS company_id, c.ticker, COALESCE(c.adv_usd_20d, 0) AS adv_usd_20d,
                   COALESCE(f.spec_verified, 0) AS spec_verified
            FROM companies c
            JOIN fresh f ON f.company_id = c.id
            WHERE c.is_active = TRUE
              AND NOT c.is_etf
              AND f.spec_verified >= %s
              AND NOT COALESCE(f.has_verified_bear, FALSE)
            ORDER BY COALESCE(c.adv_usd_20d, 0) DESC, c.id ASC
            LIMIT %s
            """,
            (int(min_peer_desks), int(limit)),
        ).fetchall()

    if not rows:
        return {"missing_found": 0, "intents_dispatched": 0, "verified_after": 0}

    top_ids = {int(r["company_id"]) for r in rows[: max(0, int(opus_top_n))]}
    router = LLMRouter(settings)
    intent_count = 0

    with db.connection() as conn:
        for r in rows:
            cid = int(r["company_id"])
            tkr = str(r["ticker"])
            exp = conn.execute(
                """
                SELECT id FROM explorations
                WHERE company_id = %s
                ORDER BY created_at DESC LIMIT 1
                """,
                (cid,),
            ).fetchone()
            if exp:
                eid = int(exp["id"])
                conn.execute("UPDATE explorations SET status = 'running' WHERE id = %s", (eid,))
            else:
                exp_row = conn.execute(
                    """
                    INSERT INTO explorations (company_id, trigger_source, trigger_reason, status)
                    VALUES (%s, 'bear_critic_backfill', 'Ensure mandatory adversarial challenger coverage', 'running')
                    RETURNING id
                    """,
                    (cid,),
                ).fetchone()
                assert exp_row is not None
                eid = int(exp_row["id"])

            # Clear any stuck open/running bear_critic intent and enqueue one clean open intent
            conn.execute(
                """
                UPDATE exploration_nodes
                SET state = 'blocked', unclaim_token = NULL
                WHERE exploration_id = %s AND kind = 'intent' AND desk_code = 'bear_critic'
                  AND state IN ('open','running','paused')
                """,
                (eid,),
            )
            payload = {
                "ticker": tkr,
                "company_id": cid,
                "desk_code": "bear_critic",
                "round_no": 1,
                "high_priority": (cid in top_ids),
            }
            conn.execute(
                """
                INSERT INTO exploration_nodes (exploration_id, kind, desk_code, state, origin, priority, payload)
                VALUES (%s, 'intent', 'bear_critic', 'open', 'bear_critic_backfill', 95, %s::jsonb)
                """,
                (eid, json.dumps(payload)),
            )
            intent_count += 1
        conn.commit()

    def _run_one(worker_idx: int) -> int:
        w = SpecialistWorker("bear_critic", f"bear-backfill-{worker_idx}", db, router)
        done = 0
        while w.run_once() is not None:
            done += 1
        return done

    executed = 0
    with ThreadPoolExecutor(max_workers=min(workers, max(1, intent_count))) as pool:
        futs = [pool.submit(_run_one, i) for i in range(min(workers, max(1, intent_count)))]
        for fut in as_completed(futs):
            try:
                executed += int(fut.result() or 0)
            except Exception:  # noqa: BLE001
                log.exception("bear_critic backfill worker error")

    cids = [int(r["company_id"]) for r in rows]
    with db.connection() as conn:
        after_row = conn.execute(
            """
            SELECT count(DISTINCT company_id) AS cnt
            FROM v_latest_fresh_verdicts
            WHERE company_id = ANY(%s) AND desk_code = 'bear_critic' AND verified_provenance = TRUE
            """,
            (cids,),
        ).fetchone()
        verified_after = int(after_row["cnt"]) if after_row else 0

    return {
        "missing_found": len(rows),
        "intents_dispatched": intent_count,
        "intents_executed": executed,
        "verified_after": verified_after,
    }
