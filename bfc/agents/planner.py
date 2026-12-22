"""Event-driven Planner: resolves eligible core + sector-conditional desks,
enforces budgets, dispatches typed intents, and triggers cold-graph compaction.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from bfc.coldgraph import GraphEdge, GraphNode, compute_hot_nodes, find_foldable_cold_blocks
from bfc.config import Settings
from bfc.db import Database


@dataclass(frozen=True)
class DeskSpec:
    code: str
    category: str
    sector_filter: list[str] | None
    model_tier: str
    is_mandatory: bool
    enabled: bool
    exclude_sectors: list[str] | None = None
    industry_filter: list[str] | None = None


def select_eligible_desks(
    desks: list[DeskSpec],
    company_sector: str,
    company_industry: str | None = None,
) -> list[DeskSpec]:
    """Selects enabled core desks plus conditional desks matching the company's sector/industry,
    while honoring per-desk `exclude_sectors` (e.g., equity-only desks skipped on Crypto)."""
    sector_norm = (company_sector or "").strip().lower()
    ind_norm = (company_industry or "").strip().lower()
    out: list[DeskSpec] = []
    for d in desks:
        if not d.enabled or d.category == "structuring":
            continue
        if d.exclude_sectors:
            blocked = {s.strip().lower() for s in d.exclude_sectors}
            if sector_norm in blocked:
                continue
        if d.sector_filter:
            allowed = {s.strip().lower() for s in d.sector_filter}
            if sector_norm not in allowed:
                continue
        if d.industry_filter:
            allowed_ind = {i.strip().lower() for i in d.industry_filter}
            if ind_norm not in allowed_ind:
                continue
        out.append(d)
    return out


class Planner:
    """Sole intent generator for Bud Fox Capital's dual-graph engine."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._settings = settings
        self._db = db

    def plan_exploration(self, exploration_id: int) -> list[int]:
        """Advances one planning round for an exploration and emits missing desk intents."""
        emitted_intent_ids: list[int] = []

        with self._db.connection() as conn:
            exp = conn.execute(
                """
                SELECT e.id, e.company_id, e.status, e.round_no, e.token_budget, e.tokens_used,
                       e.trigger_source, c.ticker, c.sector, c.industry
                FROM explorations e
                JOIN companies c ON c.id = e.company_id
                WHERE e.id = %s
                FOR UPDATE OF e
                """,
                (exploration_id,),
            ).fetchone()
            if not exp or exp["status"] not in ("open", "running"):
                return []

            # Hard budget guard (ARTEX budget pattern)
            if exp["tokens_used"] >= exp["token_budget"]:
                conn.execute("UPDATE explorations SET status = 'settled' WHERE id = %s", (exploration_id,))
                conn.commit()
                return []

            # Advance round counter
            next_round = int(exp["round_no"]) + 1
            conn.execute(
                "UPDATE explorations SET round_no = %s, status = 'running' WHERE id = %s",
                (next_round, exploration_id),
            )

            # Fetch root mandate node (including high_priority flag for Tri-Lab Opus routing)
            mandate = conn.execute(
                """
                SELECT id, payload FROM exploration_nodes
                WHERE exploration_id = %s AND kind = 'mandate'
                ORDER BY id ASC LIMIT 1
                """,
                (exploration_id,),
            ).fetchone()
            mandate_id = mandate["id"] if mandate else None
            mandate_payload = (mandate["payload"] or {}) if mandate else {}
            is_high_priority = bool(mandate_payload.get("high_priority")) or (exp["trigger_source"] == "tier1_screener")

            # Resolve eligible desks (core + sector/industry-conditional, e.g., Biotech, Banks & Crypto!)
            desk_rows = conn.execute(
                "SELECT code, category, sector_filter, exclude_sectors, industry_filter, model_tier, is_mandatory, enabled FROM desk_registry"
            ).fetchall()
            specs = [
                DeskSpec(
                    code=r["code"],
                    category=r["category"],
                    sector_filter=r["sector_filter"],
                    model_tier=r["model_tier"],
                    is_mandatory=r["is_mandatory"],
                    enabled=r["enabled"],
                    exclude_sectors=r.get("exclude_sectors"),
                    industry_filter=r.get("industry_filter"),
                )
                for r in desk_rows
            ]
            eligible = select_eligible_desks(specs, exp["sector"], exp.get("industry"))

            # Find desks that already have a live/completed intent in this exploration (NEVER count 'blocked' as completed!)
            existing_intents = {
                r["desk_code"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT desk_code FROM exploration_nodes
                    WHERE exploration_id = %s
                      AND kind = 'intent'
                      AND state IN ('open','running','paused','done')
                      AND desk_code IS NOT NULL
                    """,
                    (exploration_id,),
                ).fetchall()
            }
            blocked_intents = {
                r["desk_code"]
                for r in conn.execute(
                    """
                    SELECT DISTINCT desk_code FROM exploration_nodes
                    WHERE exploration_id = %s
                      AND kind = 'intent'
                      AND state = 'blocked'
                      AND desk_code IS NOT NULL
                    """,
                    (exploration_id,),
                ).fetchall()
            }
            is_force_refresh = bool(mandate_payload.get("force_refresh")) or (exp["trigger_source"] == "manual")
            if is_force_refresh:
                fresh_verdicts = {
                    r["desk_code"]
                    for r in conn.execute(
                        "SELECT DISTINCT desk_code FROM desk_verdicts WHERE exploration_id = %s AND verified_provenance = true",
                        (exploration_id,),
                    ).fetchall()
                }
            else:
                fresh_verdicts = {
                    r["desk_code"]
                    for r in conn.execute(
                        "SELECT desk_code FROM v_latest_fresh_verdicts WHERE company_id = %s",
                        (exp["company_id"],),
                    ).fetchall()
                }

            # Dispatch normal desks first; hold adversarial challenger until >= 3 peer desks have reported
            normal_desks = [d for d in eligible if d.code != "bear_critic"]
            bear_desks = [d for d in eligible if d.code == "bear_critic"]
            min_peers_for_challenger = min(4, max(2, len(normal_desks) - 1))

            to_dispatch: list[tuple[DeskSpec, int]] = []
            for d in normal_desks:
                if d.code in existing_intents or d.code in blocked_intents or d.code in fresh_verdicts:
                    continue
                priority = 100 if d.is_mandatory else (80 if d.category == "domain_conditional" else 50)
                to_dispatch.append((d, priority))

            # Once enough peer desks have reported, dispatch the mandatory direction-neutral challenger.
            # Allow up to 1 automatic retry if an earlier bear_critic attempt failed JSON parsing or provenance.
            if bear_desks and len(fresh_verdicts - {"bear_critic"}) >= min_peers_for_challenger:
                bd = bear_desks[0]
                if bd.code not in fresh_verdicts:
                    bear_counts = conn.execute(
                        """
                        SELECT count(*) AS total_attempts,
                               count(*) FILTER (WHERE state IN ('open','running','paused')) AS active_attempts
                        FROM exploration_nodes
                        WHERE exploration_id = %s AND kind = 'intent' AND desk_code = 'bear_critic'
                        """,
                        (exploration_id,),
                    ).fetchone()
                    total_att = int(bear_counts["total_attempts"]) if bear_counts else 0
                    active_att = int(bear_counts["active_attempts"]) if bear_counts else 0
                    if active_att == 0 and total_att < 2:
                        to_dispatch.append((bd, 95))

            for spec, priority in to_dispatch:
                payload = {
                    "ticker": exp["ticker"],
                    "company_id": exp["company_id"],
                    "desk_code": spec.code,
                    "round_no": next_round,
                    "high_priority": is_high_priority,
                }
                row = conn.execute(
                    """
                    INSERT INTO exploration_nodes
                        (exploration_id, kind, desk_code, state, priority, origin, payload)
                    VALUES (%s, 'intent', %s, 'open', %s, 'planner', %s::jsonb)
                    RETURNING id
                    """,
                    (exploration_id, spec.code, priority, json.dumps(payload)),
                ).fetchone()
                assert row is not None
                intent_id = row["id"]

                conn.execute(
                    "INSERT INTO exploration_anchors (node_id, company_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (intent_id, exp["company_id"]),
                )
                if mandate_id:
                    conn.execute(
                        """
                        INSERT INTO exploration_edges (exploration_id, src_id, dst_id, rel)
                        VALUES (%s, %s, %s, 'spawns') ON CONFLICT DO NOTHING
                        """,
                        (exploration_id, mandate_id, intent_id),
                    )
                emitted_intent_ids.append(intent_id)

            # Cold-graph compaction disabled on the planning hot path (2.5 GB DB / 25-40 node graphs — unnecessary write churn).

            # Settle the exploration ONLY when all non-blocked eligible desks have fresh verdicts/done intents and no live intents remain
            if not emitted_intent_ids:
                live_row = conn.execute(
                    """
                    SELECT count(*) AS cnt FROM exploration_nodes
                    WHERE exploration_id = %s
                      AND kind = 'intent'
                      AND state IN ('open','running','paused')
                    """,
                    (exploration_id,),
                ).fetchone()
                live_cnt = int(live_row["cnt"]) if live_row else 0
                covered_desks = existing_intents | blocked_intents | fresh_verdicts
                all_eligible_covered = all(d.code in covered_desks for d in eligible)
                if live_cnt == 0 and all_eligible_covered:
                    conn.execute(
                        "UPDATE explorations SET status = 'settled' WHERE id = %s",
                        (exploration_id,),
                    )

            conn.commit()
        return emitted_intent_ids

    def _maintain_cold_nodes(self, conn, exploration_id: int, current_round: int) -> int:
        """Stamps newly cold nodes and folds blocks continuously cold >= R rounds into digests."""
        node_rows = conn.execute(
            "SELECT id, kind, state, cold_since_round FROM exploration_nodes WHERE exploration_id = %s",
            (exploration_id,),
        ).fetchall()
        edge_rows = conn.execute(
            "SELECT src_id, rel, dst_id FROM exploration_edges WHERE exploration_id = %s",
            (exploration_id,),
        ).fetchall()

        nodes = [GraphNode(r["id"], r["kind"], r["state"], r["cold_since_round"]) for r in node_rows]
        edges = [GraphEdge(r["src_id"], r["rel"], r["dst_id"]) for r in edge_rows]
        hot = compute_hot_nodes(nodes, edges)

        # Stamp newly cold nodes; clear cold stamp on re-heated nodes
        for n in nodes:
            if n.id in hot and n.cold_since_round is not None:
                conn.execute("UPDATE exploration_nodes SET cold_since_round = NULL WHERE id = %s", (n.id,))
            elif n.id not in hot and n.cold_since_round is None and n.kind in ("intent", "fact"):
                conn.execute(
                    "UPDATE exploration_nodes SET cold_since_round = %s WHERE id = %s",
                    (current_round, n.id),
                )

        # Fold continuously cold blocks into compact digest nodes linked by `covers` edges
        blocks = find_foldable_cold_blocks(
            nodes,
            edges,
            current_round=current_round,
            debounce_rounds=self._settings.cold_debounce_rounds,
            min_block_size=self._settings.cold_min_block_size,
        )
        folded = 0
        for block in blocks:
            # Skip blocks already covered by an active digest
            already = conn.execute(
                """
                SELECT 1 FROM exploration_edges e
                JOIN exploration_nodes d ON d.id = e.src_id
                WHERE e.exploration_id = %s AND e.rel = 'covers'
                  AND d.kind = 'digest' AND d.state = 'active'
                  AND e.dst_id = ANY(%s)
                LIMIT 1
                """,
                (exploration_id, block),
            ).fetchone()
            if already:
                continue

            digest_payload = {
                "covered_node_ids": block,
                "folded_at_round": current_round,
                "summary": f"Compacted {len(block)} settled historical nodes (ids {block[0]}..{block[-1]}).",
            }
            drow = conn.execute(
                """
                INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
                VALUES (%s, 'digest', 'active', 'compactor', %s::jsonb)
                RETURNING id
                """,
                (exploration_id, json.dumps(digest_payload)),
            ).fetchone()
            assert drow is not None
            for nid in block:
                conn.execute(
                    """
                    INSERT INTO exploration_edges (exploration_id, src_id, dst_id, rel)
                    VALUES (%s, %s, %s, 'covers') ON CONFLICT DO NOTHING
                    """,
                    (exploration_id, drow["id"], nid),
                )
            folded += 1
        return folded
