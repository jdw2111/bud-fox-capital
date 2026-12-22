"""Specialist Desk Worker: claims one typed intent, executes desk research,
verifies anti-hallucination provenance, and writes structured verdicts back.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from bfc.agents.prompts import build_desk_system_prompt
from bfc.agents.tools import build_desk_evidence_packet
from bfc.db import Database
from bfc.llm.router import LLMRouter, extract_json_object
from bfc.models import DeskVerdict
from bfc.ops.learning import apply_calibrated_confidence, get_desk_calibration_ratio
from bfc.provenance import verify_fact_provenance


class SpecialistWorker:
    """Typed specialist desk worker bound to a single `desk_code`."""

    def __init__(self, desk_code: str, worker_id: str, db: Database, router: LLMRouter) -> None:
        self.desk_code = desk_code
        self.worker_id = worker_id
        self._db = db
        self._router = router

    def run_once(self) -> int | None:
        """Claims and executes a single open intent for this desk. Returns intent_id or None."""
        with self._db.connection() as conn:
            claim = conn.execute(
                "SELECT * FROM fn_claim_next_desk_intent(%s, %s)",
                (self.desk_code, self.worker_id),
            ).fetchone()
            conn.commit()

        if not claim:
            return None

        intent_id: int = claim["node_id"]
        exp_id: int = claim["exploration_id"]
        payload: dict = claim["payload"] or {}
        company_id: int = int(payload["company_id"])

        try:
            with self._db.connection() as conn:
                desk = conn.execute(
                    "SELECT model_tier, default_ttl_hrs, system_prompt FROM desk_registry WHERE code = %s",
                    (self.desk_code,),
                ).fetchone()
                if not desk:
                    raise ValueError(f"Unknown desk_code: {self.desk_code}")

            packet = build_desk_evidence_packet(
                self._db,
                company_id=company_id,
                desk_code=self.desk_code,
                exploration_id=exp_id,
            )
            sys_prompt = build_desk_system_prompt(self.desk_code, desk["system_prompt"])
            llm_kwargs = dict(
                tier=desk["model_tier"],
                system_prompt=sys_prompt,
                user_prompt=packet.formatted_prompt,
                desk_code=self.desk_code,
                high_priority=bool(payload.get("high_priority", False)),
            )
            llm_resp = self._router.complete(**llm_kwargs)
            try:
                parsed_json = extract_json_object(llm_resp.text)
            except ValueError:
                # One automatic retry on truncated/malformed JSON before blocking the intent
                llm_resp = self._router.complete(**llm_kwargs)
                parsed_json = extract_json_object(llm_resp.text)
            parsed_json["desk_code"] = self.desk_code
            # Guard against overly verbose model prose tripping strict Pydantic max_length caps
            if isinstance(parsed_json.get("invalidation_rule"), str) and len(parsed_json["invalidation_rule"]) > 495:
                parsed_json["invalidation_rule"] = parsed_json["invalidation_rule"][:492].rstrip() + "..."
            if isinstance(parsed_json.get("summary"), str) and len(parsed_json["summary"]) > 1795:
                parsed_json["summary"] = parsed_json["summary"][:1792].rstrip() + "..."
            verdict = DeskVerdict.model_validate(parsed_json)

            now = datetime.now(timezone.utc)
            max_valid = now + timedelta(hours=int(desk["default_ttl_hrs"]))
            valid_until = min(verdict.valid_until, max_valid) if verdict.valid_until else max_valid
            prov = verify_fact_provenance(verdict.evidence_quotes, packet.raw_tool_outputs)
            fact_state = "confirmed" if prov.verified else "unverified"
            out_hash = hashlib.sha256(llm_resp.text.encode("utf-8")).hexdigest()

            with self._db.connection() as conn:
                cal_ratio = 1.0
                try:
                    cal_ratio = get_desk_calibration_ratio(conn, self.desk_code)
                except Exception:  # noqa: BLE001
                    cal_ratio = 1.0
                calibrated_conf = apply_calibrated_confidence(verdict.confidence, cal_ratio)

                fact_payload = verdict.model_dump(mode="json")
                fact_payload["raw_confidence"] = verdict.confidence
                fact_payload["calibration_ratio"] = cal_ratio
                fact_payload["confidence"] = calibrated_conf
                fact_payload["provenance_reason"] = prov.reason
                fact_payload["llm_model"] = f"{llm_resp.provider}:{llm_resp.model}"
                fact_row = conn.execute(
                    """
                    INSERT INTO exploration_nodes (
                        exploration_id, kind, desk_code, state, origin, owner, payload,
                        as_of_ts, valid_until, evidence_snapshot_id, verified_provenance
                    )
                    VALUES (%s, 'fact', %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        exp_id,
                        self.desk_code,
                        fact_state,
                        f"desk:{self.desk_code}",
                        self.worker_id,
                        json.dumps(fact_payload),
                        now,
                        valid_until,
                        packet.primary_snapshot_id,
                        prov.verified,
                    ),
                ).fetchone()
                assert fact_row is not None
                fact_id = fact_row["id"]

                # Link intent -> fact and anchor fact -> company
                conn.execute(
                    """
                    INSERT INTO exploration_edges (exploration_id, src_id, dst_id, rel)
                    VALUES (%s, %s, %s, 'yields') ON CONFLICT DO NOTHING
                    """,
                    (exp_id, intent_id, fact_id),
                )
                conn.execute(
                    "INSERT INTO exploration_anchors (node_id, company_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (fact_id, company_id),
                )

                # Materialize structured verdict for <5ms SQL consensus queries (with provenance + immutable raw_confidence)
                conn.execute(
                    """
                    INSERT INTO desk_verdicts (
                        exploration_id, node_id, company_id, desk_code, stance, confidence,
                        raw_confidence, verified_provenance,
                        horizon_days, liquidity_ok, invalidation_rule, summary,
                        evidence_snapshot_id, as_of_ts, valid_until
                    )
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    (
                        exp_id,
                        fact_id,
                        company_id,
                        self.desk_code,
                        verdict.stance,
                        calibrated_conf,
                        verdict.confidence,
                        prov.verified,
                        verdict.horizon_days,
                        verdict.liquidity_ok,
                        verdict.invalidation_rule,
                        verdict.summary,
                        packet.primary_snapshot_id,
                        now,
                        valid_until,
                    ),
                )

                # Token accounting & immutable activity log
                total_toks = llm_resp.input_tokens + llm_resp.output_tokens
                conn.execute(
                    "UPDATE explorations SET tokens_used = tokens_used + %s WHERE id = %s",
                    (total_toks, exp_id),
                )
                conn.execute(
                    """
                    INSERT INTO activity_log (
                        exploration_id, node_id, desk_code, kind, tool_name,
                        tool_output_sha256, summary, input_tokens, output_tokens, cache_read_tokens
                    )
                    VALUES (%s, %s, %s, 'model_turn', %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        exp_id,
                        intent_id,
                        self.desk_code,
                        f"{llm_resp.provider}:{llm_resp.model}",
                        out_hash,
                        f"stance={verdict.stance} conf={verdict.confidence:.2f} prov={prov.reason}",
                        llm_resp.input_tokens,
                        llm_resp.output_tokens,
                        llm_resp.cache_read_tokens,
                    ),
                )

                # Mark intent completed ONLY if we still hold the claim lease (prevents stale worker overwrites)
                conn.execute(
                    """
                    UPDATE exploration_nodes
                    SET state = 'done', unclaim_token = NULL, completed_at = now()
                    WHERE id = %s AND owner = %s
                    """,
                    (intent_id, self.worker_id),
                )
                conn.commit()
            return intent_id

        except Exception as exc:  # noqa: BLE001
            with self._db.connection() as conn:
                conn.execute(
                    """
                    UPDATE exploration_nodes
                    SET state = 'blocked', unclaim_token = NULL,
                        payload = payload || jsonb_build_object('error', %s::text)
                    WHERE id = %s AND owner = %s
                    """,
                    (str(exc)[:500], intent_id, self.worker_id),
                )
                conn.execute(
                    """
                    INSERT INTO activity_log (exploration_id, node_id, desk_code, kind, summary)
                    VALUES (%s, %s, %s, 'error', %s)
                    """,
                    (exp_id, intent_id, self.desk_code, str(exc)[:500]),
                )
                conn.commit()
            return intent_id
