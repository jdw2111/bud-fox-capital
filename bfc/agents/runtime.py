"""Multi-Desk Orchestrator Runtime: Planner + Parallel Desk Pools + Tier-3 Consensus."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from bfc.agents.consensus import ConsensusEvaluator
from bfc.agents.planner import Planner
from bfc.agents.worker import SpecialistWorker
from bfc.config import Settings
from bfc.db import Database
from bfc.llm.router import LLMRouter

log = logging.getLogger("bfc.runtime")


class EngineRuntime:
    """Drives closed-loop Planning -> Parallel Specialist Workers -> Tier-3 Consensus."""

    def __init__(self, settings: Settings, db: Database, max_workers: int = 8) -> None:
        self._settings = settings
        self._db = db
        self._router = LLMRouter(settings)
        self._planner = Planner(settings, db)
        self._consensus = ConsensusEvaluator(db)
        self._max_workers = max_workers

    def run_one_cycle(self) -> dict[str, int]:
        """Executes one complete Planner -> Workers -> Consensus pass across open explorations."""
        with self._db.connection() as conn:
            open_exps = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM explorations WHERE status IN ('open','running') ORDER BY id ASC"
                ).fetchall()
            ]
            active_desks = [
                r["code"]
                for r in conn.execute(
                    "SELECT code FROM desk_registry WHERE enabled = true AND category <> 'structuring'"
                ).fetchall()
            ]

        dispatched = 0
        for exp_id in open_exps:
            dispatched += len(self._planner.plan_exploration(exp_id))

        # Fan out typed specialist desk workers in parallel
        completed = 0
        with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
            futures = [
                pool.submit(
                    SpecialistWorker(desk_code, f"worker-{desk_code}-1", self._db, self._router).run_once
                )
                for desk_code in active_desks
            ]
            for fut in futures:
                if fut.result() is not None:
                    completed += 1

        approvals = self._consensus.evaluate_and_enqueue_approvals()
        if completed > 0 or approvals:
            try:
                from bfc.ops.model_portfolios import rebalance_all_model_portfolios

                rebalance_all_model_portfolios(self._db)
            except Exception:  # noqa: BLE001
                log.debug("Model portfolio rebalance skipped/failed", exc_info=True)
        stats = {
            "open_explorations": len(open_exps),
            "intents_dispatched": dispatched,
            "intents_completed": completed,
            "approvals_enqueued": len(approvals),
        }
        log.info("Engine cycle complete: %s", stats)
        return stats

    def run_forever(self, poll_interval_sec: int = 15) -> None:
        log.info("Starting Bud Fox Capital EngineRuntime (poll=%ss, workers=%s)", poll_interval_sec, self._max_workers)
        while True:
            try:
                self.run_one_cycle()
            except KeyboardInterrupt:
                log.info("EngineRuntime interrupted; exiting cleanly.")
                break
            except Exception:
                log.exception("Error in engine cycle; continuing after backoff")
            time.sleep(poll_interval_sec)
