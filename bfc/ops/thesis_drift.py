"""Baseline-Diff Re-Assessment (Thesis Drift) & Lightweight Transitive Fact Revocation.

Two high-ROI reliability & PM decision-support primitives:
  1. Baseline-Diff Re-Assessment (`compute_thesis_delta`, `get_company_thesis_drift`, `get_positions_entry_drift_map`):
     Compares a stock's live research state against both its prior completed sweep AND any open
     position's pinned entry baseline, surfacing structured changes:
       - `NEW`: new risk flag or adverse catalyst that was absent in baseline
       - `RESOLVED`: prior risk flag cleared *ONLY* when current coverage is comparable/complete
       - `REGRESSED`: adverse consensus shift (>= 0.15), Bear Critic flip against thesis, or new critical risk
       - `IMPROVED`: favorable consensus strengthening (>= 0.15) with zero new risk flags
       - `INCOMPLETE`: coverage dropped (>= 1 missing desk vs baseline) — absence NEVER masquerades as RESOLVED
       - `PREMISE_REVOKED`: active unresolved material SEC filing revocation awaiting re-underwriting
  2. Transitive Fact Revocation (`revoke_dependent_verdicts`):
     When a material SEC filing (`8-K` earnings/guidance/M&A/dilution/restatement, `S-3`/`424B5` shelf,
     `10-Q`/`10-K`/`20-F`) lands in `sec_live_poller`, automatically marks ONLY the dependent specialist
     desks stale, logs an audit record in `premise_revocations`, enqueues a targeted re-underwriting
     exploration, and flags any open position holding that ticker.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence

log = logging.getLogger("bfc.ops.thesis_drift")

# Material 8-K item codes that invalidate fundamental / catalyst / risk premises
MATERIAL_8K_ITEMS = {
    "1.01",  # Entry into Material Definitive Agreement (M&A, licensing, financing)
    "1.02",  # Termination of a Material Definitive Agreement
    "1.03",  # Bankruptcy or Receivership
    "2.01",  # Completion of Acquisition or Disposition of Assets
    "2.02",  # Results of Operations and Financial Condition (Earnings)
    "2.04",  # Triggering Events That Accelerate or Increase a Direct Financial Obligation
    "2.05",  # Costs Associated with Exit or Disposal Activities (Restructuring)
    "2.06",  # Material Impairments
    "3.01",  # Notice of Delisting or Failure to Satisfy Listing Rule
    "4.02",  # Non-Reliance on Previously Issued Financial Statements (Restatement!)
    "5.02",  # Departure/Election of Directors or Principal Officers (CEO/CFO change)
}

MATERIAL_8K_CATEGORIES = {
    "earnings",
    "guidance",
    "ma_deal",
    "restatement",
    "financing_dilution",
    "leadership_change",
    "clinical_regulatory",
    "bankruptcy_default",
    "restructuring",
}

DILUTION_FORMS = {"S-3", "S-3ASR", "424B5", "424B2", "F-3", "F-3ASR"}
PERIODIC_FORMS = {"10-K", "10-Q", "20-F", "10-K/A", "10-Q/A"}

# Strict dependency map: which specialist desks rely on each SEC filing family
FILING_DEPENDENT_DESKS: dict[str, tuple[str, ...]] = {
    "periodic": ("fundamentals", "earnings_guidance", "biotech_runway_dilution", "sentiment_news", "bear_critic"),
    "dilution": ("fundamentals", "biotech_runway_dilution", "short_interest", "sentiment_news", "bear_critic"),
    "8k_material": (
        "fundamentals",
        "earnings_guidance",
        "biotech_runway_dilution",
        "clinical_catalysts",
        "sentiment_news",
        "bear_critic",
    ),
}

RISK_FLAG_LABELS: dict[str, str] = {
    "premise_revoked": "Active SEC Premise Revocation",
    "bear_critic_opposed": "Bear Critic Opposes Thesis",
    "sec_dilution_flag": "SEC Filing Dilution / Shelf Flag",
    "sec_risk_novelty_high": "High 10-Q/10-K Risk-Factor Novelty",
    "short_squeeze_extreme": "Extreme Short-Squeeze Crowding",
    "short_squeeze_elevated": "Elevated Short-Squeeze Risk",
    "refi_risk_high": "High Refinancing / Balance-Sheet Risk",
}

CRITICAL_RISK_FLAGS = {
    "premise_revoked",
    "sec_dilution_flag",
    "short_squeeze_extreme",
    "refi_risk_high",
}


def classify_material_revocation_filing(
    *,
    form_type: str,
    event_category: str = "",
    severity_flag: str = "normal",
    items: Sequence[str] = (),
) -> tuple[bool, str, tuple[str, ...]]:
    """Determines whether a newly ingested SEC filing should transitively revoke dependent desk verdicts.

    Returns `(should_revoke, severity, dependent_desk_codes)`.
    """
    form_u = (form_type or "").strip().upper()
    cat_l = (event_category or "").strip().lower()
    sev_l = (severity_flag or "normal").strip().lower()
    item_set = {str(x).strip() for x in (items or ()) if str(x).strip()}

    if form_u in DILUTION_FORMS:
        return True, "critical", FILING_DEPENDENT_DESKS["dilution"]

    if form_u in PERIODIC_FORMS:
        return True, "material", FILING_DEPENDENT_DESKS["periodic"]

    if form_u.startswith("8-K"):
        is_crit_item = bool(item_set & {"1.03", "2.04", "3.01", "4.02"})
        is_mat_item = bool(item_set & MATERIAL_8K_ITEMS)
        is_mat_cat = cat_l in MATERIAL_8K_CATEGORIES
        if is_crit_item or sev_l == "critical" or cat_l in ("restatement", "bankruptcy_default", "financing_dilution"):
            return True, "critical", FILING_DEPENDENT_DESKS["8k_material"]
        if is_mat_item or is_mat_cat or sev_l == "high":
            return True, "material", FILING_DEPENDENT_DESKS["8k_material"]

    return False, "watch", ()


def compute_thesis_delta(
    baseline: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    position_direction: str | None = None,
    active_revocation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure, deterministic Baseline-Diff Re-Assessment engine.

    Strict comparison correctness:
      - Missing desks in `current` that were present in `baseline` are NEVER treated as resolved;
        they emit `INCOMPLETE` and block any risk-flag `RESOLVED` classification.
      - Compares by stable entity keys (`desk_code`, `risk_flag` IDs), decoupled from volatile DB IDs.
    """
    changes: list[dict[str, Any]] = []
    cur_score = float(current["consensus_score"]) if current.get("consensus_score") is not None else None
    cur_desks: dict[str, int] = {str(k): int(v) for k, v in (current.get("desk_stances") or {}).items()}
    cur_flags: set[str] = {str(f) for f in (current.get("risk_flags") or [])}
    cur_complete = bool(current.get("coverage_complete", len(cur_desks) >= 4))
    cur_bear = current.get("bear_critic_stance")
    cur_bear_i = int(cur_bear) if cur_bear is not None else None

    if active_revocation:
        cur_flags.add("premise_revoked")
        changes.append(
            {
                "kind": "PREMISE_REVOKED",
                "key": "premise_revoked",
                "label": f"Premise Revoked ({active_revocation.get('form_type') or 'SEC'})",
                "detail": str(active_revocation.get("reason") or "Material filing invalidated dependent desks — re-underwriting."),
            }
        )

    if not baseline:
        status = "PREMISE_REVOKED" if active_revocation else ("INCOMPLETE" if not cur_complete else "UNCHANGED")
        return {
            "has_baseline": False,
            "status": status,
            "headline": changes[0]["label"] if changes else ("Coverage incomplete" if not cur_complete else "Baseline established"),
            "consensus_delta": None,
            "baseline_score": None,
            "current_score": round(cur_score, 3) if cur_score is not None else None,
            "baseline_at": None,
            "missing_desks": [],
            "changes": changes,
            "counts": {
                "new": sum(1 for c in changes if c["kind"] == "NEW"),
                "resolved": 0,
                "regressed": 0,
                "improved": 0,
                "incomplete": 0 if cur_complete else 1,
                "revoked": 1 if active_revocation else 0,
            },
        }

    base_score = float(baseline["consensus_score"]) if baseline.get("consensus_score") is not None else None
    base_desks: dict[str, int] = {str(k): int(v) for k, v in (baseline.get("desk_stances") or {}).items()}
    base_flags: set[str] = {str(f) for f in (baseline.get("risk_flags") or [])}
    base_bear = baseline.get("bear_critic_stance")
    base_bear_i = int(base_bear) if base_bear is not None else None

    # 1. Coverage completeness check (absence NEVER masquerades as resolved)
    missing_desks = sorted(d for d in base_desks if d not in cur_desks)
    comparable_complete = cur_complete and len(missing_desks) == 0
    if missing_desks:
        changes.append(
            {
                "kind": "INCOMPLETE",
                "key": "coverage_drop",
                "label": f"{len(missing_desks)} desk(s) missing vs baseline",
                "detail": f"Unverified/missing desks: {', '.join(missing_desks)}. Prior risks cannot be marked resolved until refreshed.",
            }
        )

    # 2. Consensus score delta (oriented by position_direction if tracking a held trade)
    score_delta: float | None = None
    favorable_delta: float | None = None
    if base_score is not None and cur_score is not None:
        score_delta = round(cur_score - base_score, 3)
        if position_direction == "bearish":
            favorable_delta = round(-score_delta, 3)
        elif position_direction == "bullish":
            favorable_delta = score_delta
        else:
            # For rolling non-position comparison, evaluate alignment relative to baseline polarity
            favorable_delta = score_delta if base_score >= 0 else round(-score_delta, 3)

        if position_direction in ("bullish", "bearish"):
            if favorable_delta <= -0.15:
                changes.append(
                    {
                        "kind": "REGRESSED",
                        "key": "consensus_drift",
                        "label": f"Consensus weakened {base_score:+.2f} → {cur_score:+.2f}",
                        "detail": f"Thesis score moved {favorable_delta:+.2f} against your {position_direction} position.",
                    }
                )
            elif favorable_delta >= 0.15:
                changes.append(
                    {
                        "kind": "IMPROVED",
                        "key": "consensus_drift",
                        "label": f"Consensus strengthened {base_score:+.2f} → {cur_score:+.2f}",
                        "detail": f"Thesis score improved {favorable_delta:+.2f} in favor of your {position_direction} position.",
                    }
                )
        elif abs(score_delta) >= 0.18:
            flipped = (base_score > 0.10 and cur_score < -0.10) or (base_score < -0.10 and cur_score > 0.10)
            changes.append(
                {
                    "kind": "REGRESSED" if flipped else ("IMPROVED" if abs(cur_score) > abs(base_score) else "REGRESSED"),
                    "key": "consensus_drift",
                    "label": f"Consensus {'flipped' if flipped else 'shifted'} {base_score:+.2f} → {cur_score:+.2f}",
                    "detail": f"Net consensus delta {score_delta:+.2f} vs prior baseline sweep.",
                }
            )

    # 3. Comparable Bear Critic & specialist desk flips (only when desk completed in BOTH runs)
    if base_bear_i is not None and cur_bear_i is not None and cur_bear_i != base_bear_i:
        ref_dir = position_direction or ("bullish" if (base_score or 0.0) >= 0 else "bearish")
        adverse_bear = (ref_dir == "bullish" and cur_bear_i < base_bear_i) or (ref_dir == "bearish" and cur_bear_i > base_bear_i)
        changes.append(
            {
                "kind": "REGRESSED" if adverse_bear else "IMPROVED",
                "key": "bear_critic_flip",
                "label": f"Bear Critic {base_bear_i:+d} → {cur_bear_i:+d}",
                "detail": "Adversarial challenger intensified objection." if adverse_bear else "Adversarial challenger softened objection.",
            }
        )

    desk_flips: list[str] = []
    for dk in sorted(set(base_desks) & set(cur_desks)):
        if dk == "bear_critic":
            continue
        b_st, c_st = base_desks[dk], cur_desks[dk]
        if (b_st > 0 and c_st < 0) or (b_st < 0 and c_st > 0):
            desk_flips.append(f"{dk} ({b_st:+d}→{c_st:+d})")
    if desk_flips:
        changes.append(
            {
                "kind": "REGRESSED",
                "key": "desk_polarity_flips",
                "label": f"{len(desk_flips)} desk polarity flip(s)",
                "detail": ", ".join(desk_flips[:4]),
            }
        )

    # 4. Stable risk-flag diff (`NEW` vs `RESOLVED` — strictly gated by `comparable_complete`)
    for fl in sorted(cur_flags - base_flags):
        if fl == "premise_revoked":
            continue
        changes.append(
            {
                "kind": "NEW",
                "key": fl,
                "label": f"New: {RISK_FLAG_LABELS.get(fl, fl.replace('_', ' ').title())}",
                "detail": "Risk flag emerged since baseline.",
            }
        )

    for fl in sorted(base_flags - cur_flags):
        if fl == "premise_revoked":
            changes.append(
                {
                    "kind": "RESOLVED",
                    "key": fl,
                    "label": "Resolved: Premise Re-underwritten",
                    "detail": "Dependent desks completed fresh re-underwriting after material filing.",
                }
            )
            continue
        if comparable_complete:
            changes.append(
                {
                    "kind": "RESOLVED",
                    "key": fl,
                    "label": f"Resolved: {RISK_FLAG_LABELS.get(fl, fl.replace('_', ' ').title())}",
                    "detail": "Verified cleared on comparable full-coverage refresh.",
                }
            )
        else:
            changes.append(
                {
                    "kind": "INCOMPLETE",
                    "key": f"unconfirmed_{fl}",
                    "label": f"Unconfirmed: {RISK_FLAG_LABELS.get(fl, fl)}",
                    "detail": "Absent from partial run — not marked resolved until full desk coverage completes.",
                }
            )

    # 5. Overall status precedence
    has_revoked = bool(active_revocation)
    has_regressed = any(c["kind"] == "REGRESSED" for c in changes) or any(
        c["kind"] == "NEW" and c["key"] in CRITICAL_RISK_FLAGS for c in changes
    )
    has_new_risk = any(c["kind"] == "NEW" for c in changes)
    has_improved = any(c["kind"] in ("IMPROVED", "RESOLVED") for c in changes)

    if has_revoked:
        status = "PREMISE_REVOKED"
    elif has_regressed:
        status = "REGRESSED"
    elif has_new_risk:
        status = "NEW_RISK"
    elif not comparable_complete and len(missing_desks) >= 2:
        status = "INCOMPLETE"
    elif has_improved:
        status = "IMPROVED"
    else:
        status = "UNCHANGED"

    # Concise human headline
    if changes:
        headline = " · ".join(c["label"] for c in changes[:2])
    else:
        headline = "Thesis unchanged vs baseline"

    return {
        "has_baseline": True,
        "status": status,
        "headline": headline[:180],
        "consensus_delta": score_delta,
        "baseline_score": round(base_score, 3) if base_score is not None else None,
        "current_score": round(cur_score, 3) if cur_score is not None else None,
        "baseline_at": baseline.get("created_at"),
        "missing_desks": missing_desks,
        "changes": changes[:8],
        "counts": {
            "new": sum(1 for c in changes if c["kind"] == "NEW"),
            "resolved": sum(1 for c in changes if c["kind"] == "RESOLVED"),
            "regressed": sum(1 for c in changes if c["kind"] == "REGRESSED"),
            "improved": sum(1 for c in changes if c["kind"] == "IMPROVED"),
            "incomplete": sum(1 for c in changes if c["kind"] == "INCOMPLETE"),
            "revoked": 1 if has_revoked else 0,
        },
    }


def build_live_thesis_state(
    conn,
    company_id: int,
    *,
    user_id: Any | None = None,
) -> dict[str, Any]:
    """Builds the structured live thesis state for `company_id` from verified DB tables."""
    verdicts = conn.execute(
        """
        SELECT desk_code, stance, confidence::float8 AS confidence, verified_provenance, as_of_ts
        FROM v_latest_fresh_verdicts
        WHERE company_id = %s
        """,
        (company_id,),
    ).fetchall()

    desk_stances: dict[str, int] = {}
    bull = 0
    bear = 0
    bear_critic_stance: int | None = None
    for v in verdicts:
        dc = str(v["desk_code"])
        st = int(v["stance"])
        desk_stances[dc] = st
        if dc == "bear_critic":
            bear_critic_stance = st
        if st > 0:
            bull += 1
        elif st < 0:
            bear += 1

    consensus_score: float | None = None
    if user_id is not None:
        sr = conn.execute(
            """
            SELECT consensus_score::float8 AS consensus_score
            FROM v_user_consensus_signals
            WHERE user_id = %s AND company_id = %s
            LIMIT 1
            """,
            (user_id, company_id),
        ).fetchone()
        if sr and sr["consensus_score"] is not None:
            consensus_score = float(sr["consensus_score"])
    if consensus_score is None and verdicts:
        # Lightweight symmetric specialist mean fallback when user_id not scoped
        spec = [v for v in verdicts if v["desk_code"] != "bear_critic"]
        if spec:
            def _int(st: int) -> float:
                return 1.0 if st >= 2 else (0.78 if st == 1 else (-1.0 if st <= -2 else (-0.78 if st == -1 else 0.0)))
            num = sum(_int(int(v["stance"])) * float(v["confidence"] or 0.5) for v in spec)
            den = sum(max(0.25, float(v["confidence"] or 0.5)) for v in spec)
            consensus_score = round(num / den, 4) if den > 0 else 0.0

    risk_flags: list[str] = []
    if bear_critic_stance is not None and consensus_score is not None:
        if (consensus_score >= 0.25 and bear_critic_stance < 0) or (consensus_score <= -0.25 and bear_critic_stance > 0):
            risk_flags.append("bear_critic_opposed")

    # SEC filing diff risk flags
    try:
        sd = conn.execute(
            """
            SELECT dilution_flag, COALESCE(risk_factors_novelty, novelty_score)::float8 AS rf_nov
            FROM sec_filing_diffs
            WHERE company_id = %s
            ORDER BY new_filing_date DESC
            LIMIT 1
            """,
            (company_id,),
        ).fetchone()
        if sd:
            if sd["dilution_flag"]:
                risk_flags.append("sec_dilution_flag")
            if sd["rf_nov"] is not None and float(sd["rf_nov"]) >= 0.35:
                risk_flags.append("sec_risk_novelty_high")
    except Exception:  # noqa: BLE001
        pass

    # Refinancing / balance-sheet stress flag
    try:
        rf = conn.execute(
            "SELECT refi_tier FROM company_refi_profiles WHERE company_id = %s LIMIT 1",
            (company_id,),
        ).fetchone()
        if rf and str(rf["refi_tier"] or "").lower() in ("high", "critical", "stressed"):
            risk_flags.append("refi_risk_high")
    except Exception:  # noqa: BLE001
        pass

    # Deterministic Short-Squeeze flag
    try:
        from bfc.ops.credit_context import load_ticker_short_squeeze_map

        sq = load_ticker_short_squeeze_map(conn, [company_id]).get(company_id)
        if sq:
            if sq.get("block_short"):
                risk_flags.append("short_squeeze_extreme")
            elif sq.get("level") == "elevated_squeeze_risk":
                risk_flags.append("short_squeeze_elevated")
    except Exception:  # noqa: BLE001
        pass

    return {
        "company_id": company_id,
        "consensus_score": round(consensus_score, 4) if consensus_score is not None else None,
        "desks_reporting": len(desk_stances),
        "bullish_desks": bull,
        "bearish_desks": bear,
        "bear_critic_stance": bear_critic_stance,
        "desk_stances": desk_stances,
        "risk_flags": sorted(set(risk_flags)),
        "coverage_complete": len(desk_stances) >= 4 and (bear_critic_stance is not None),
    }


def record_thesis_snapshot(
    conn,
    company_id: int,
    *,
    snapshot_kind: str = "sweep",
    ref_id: str | None = None,
    user_id: Any | None = None,
    state: Mapping[str, Any] | None = None,
) -> int | None:
    """Persists a structured thesis baseline snapshot (deduping identical recent sweep snapshots)."""
    st = dict(state) if state is not None else build_live_thesis_state(conn, company_id, user_id=user_id)
    if st.get("desks_reporting", 0) == 0:
        return None

    if snapshot_kind == "sweep":
        prev = conn.execute(
            """
            SELECT id, consensus_score::float8 AS consensus_score, desk_stances_json, risk_flags_json, created_at
            FROM thesis_baseline_snapshots
            WHERE company_id = %s AND snapshot_kind = 'sweep'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (company_id,),
        ).fetchone()
        if prev:
            age_sec = (datetime.now(timezone.utc) - prev["created_at"]).total_seconds()
            same_stances = dict(prev["desk_stances_json"] or {}) == dict(st["desk_stances"])
            same_flags = sorted(prev["risk_flags_json"] or []) == sorted(st["risk_flags"])
            if age_sec < 21600 and same_stances and same_flags:
                return int(prev["id"])

    row = conn.execute(
        """
        INSERT INTO thesis_baseline_snapshots (
            company_id, snapshot_kind, ref_id, consensus_score,
            desks_reporting, bullish_desks, bearish_desks, bear_critic_stance,
            desk_stances_json, risk_flags_json, coverage_complete
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s)
        RETURNING id
        """,
        (
            company_id,
            snapshot_kind,
            ref_id,
            st.get("consensus_score"),
            int(st.get("desks_reporting") or 0),
            int(st.get("bullish_desks") or 0),
            int(st.get("bearish_desks") or 0),
            st.get("bear_critic_stance"),
            json.dumps(st.get("desk_stances") or {}),
            json.dumps(st.get("risk_flags") or []),
            bool(st.get("coverage_complete", False)),
        ),
    ).fetchone()
    return int(row["id"]) if row else None


def auto_resolve_completed_revocations(conn, company_ids: Sequence[int]) -> int:
    """Marks active `premise_revocations` resolved once fresh verdicts exist AFTER revocation creation."""
    cids = [int(c) for c in company_ids]
    if not cids:
        return 0
    open_revs = conn.execute(
        """
        SELECT id, company_id, revoked_desks, created_at
        FROM premise_revocations
        WHERE company_id = ANY(%s) AND status = 'reunderwriting'
        """,
        (cids,),
    ).fetchall()
    resolved = 0
    for rev in open_revs:
        cid = int(rev["company_id"])
        req_desks = list(rev["revoked_desks"] or [])
        fresh = conn.execute(
            """
            SELECT desk_code, as_of_ts
            FROM v_latest_fresh_verdicts
            WHERE company_id = %s AND as_of_ts > %s
            """,
            (cid, rev["created_at"]),
        ).fetchall()
        fresh_codes = {str(r["desk_code"]) for r in fresh}
        # Resolved once bear_critic + at least 2 dependent desks have been re-underwritten fresh
        if "bear_critic" in fresh_codes and (len(fresh_codes & set(req_desks)) >= min(2, len(req_desks))):
            conn.execute(
                "UPDATE premise_revocations SET status = 'resolved', resolved_at = now() WHERE id = %s",
                (rev["id"],),
            )
            resolved += 1
    return resolved


def revoke_dependent_verdicts(
    conn,
    *,
    company_id: int,
    ticker: str,
    form_type: str,
    accession_number: str | None,
    event_date: str | date,
    event_category: str = "",
    severity_flag: str = "normal",
    items: Sequence[str] = (),
    headline: str = "",
    enqueue_exploration: bool = True,
) -> dict[str, Any]:
    """Transitive Fact Revocation: invalidates dependent desk verdicts upon a material SEC filing.

    - Leaves non-dependent pure price/options desks untouched.
    - Deduplicates idempotently on `(company_id, accession_number)`.
    - Enqueues a targeted re-underwriting exploration (`trigger_source='premise_revocation'`).
    - Emits a high-priority `premise_revoked` alert to any user holding the ticker open.
    """
    should_revoke, sev, dep_desks = classify_material_revocation_filing(
        form_type=form_type,
        event_category=event_category,
        severity_flag=severity_flag,
        items=items,
    )
    if not should_revoke:
        return {"revoked": False, "reason": "non_material_filing"}

    ev_date_str = event_date.isoformat() if isinstance(event_date, date) else str(event_date)[:10]
    reason_txt = (
        f"New SEC {form_type} ({headline or event_category or 'material event'}) on {ev_date_str} "
        f"invalidated dependent research premises."
    )[:360]

    # Idempotent dedupe check
    if accession_number:
        dup = conn.execute(
            "SELECT id FROM premise_revocations WHERE company_id = %s AND accession_number = %s LIMIT 1",
            (company_id, accession_number),
        ).fetchone()
        if dup:
            return {"revoked": False, "reason": "already_revoked", "revocation_id": int(dup["id"])}

    # Mark ONLY dependent active verdicts & fact nodes stale
    stale_tag = f"premise_revoked:{form_type}:{accession_number or ev_date_str}"[:120]
    desk_list = list(dep_desks)
    cur_v = conn.execute(
        """
        UPDATE desk_verdicts
        SET is_stale = TRUE
        WHERE company_id = %s
          AND desk_code = ANY(%s)
          AND NOT is_stale
          AND as_of_ts < now()
        """,
        (company_id, desk_list),
    )
    invalidated = int(cur_v.rowcount or 0)

    conn.execute(
        """
        UPDATE exploration_nodes
        SET is_stale = TRUE, stale_reason = %s
        WHERE kind = 'fact'
          AND desk_code = ANY(%s)
          AND NOT is_stale
          AND id IN (SELECT node_id FROM exploration_anchors WHERE company_id = %s)
        """,
        (stale_tag, desk_list, company_id),
    )

    # Enqueue a targeted re-underwriting exploration (settle prior open explorations first)
    exp_id: int | None = None
    if enqueue_exploration:
        conn.execute(
            "UPDATE explorations SET status = 'settled' WHERE company_id = %s AND status IN ('open', 'running')",
            (company_id,),
        )
        exp_row = conn.execute(
            """
            INSERT INTO explorations (company_id, title, mandate, trigger_source, status)
            VALUES (%s, %s, %s, 'premise_revocation', 'open')
            RETURNING id
            """,
            (
                company_id,
                f"{ticker} Premise Revocation Re-Underwrite ({form_type})",
                f"Material SEC {form_type} ({headline or event_category}) invalidated {', '.join(desk_list)}. Re-underwrite affected desks and Bear Critic.",
            ),
        ).fetchone()
        if exp_row:
            exp_id = int(exp_row["id"])
            conn.execute(
                """
                INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
                VALUES (%s, 'mandate', 'open', 'premise_revocation', %s::jsonb)
                """,
                (
                    exp_id,
                    json.dumps(
                        {
                            "ticker": ticker,
                            "company_id": company_id,
                            "form_type": form_type,
                            "accession_number": accession_number,
                            "revoked_desks": desk_list,
                            "high_priority": (sev == "critical"),
                        }
                    ),
                ),
            )

    rev_row = conn.execute(
        """
        INSERT INTO premise_revocations (
            company_id, ticker, source_kind, form_type, accession_number, event_date,
            severity, reason, revoked_desks, verdicts_invalidated, exploration_id, status
        ) VALUES (%s, %s, 'sec_filing', %s, %s, %s::date, %s, %s, %s, %s, %s, 'reunderwriting')
        ON CONFLICT (company_id, accession_number) WHERE accession_number IS NOT NULL DO NOTHING
        RETURNING id
        """,
        (
            company_id,
            ticker,
            form_type,
            accession_number,
            ev_date_str,
            sev,
            reason_txt,
            desk_list,
            invalidated,
            exp_id,
        ),
    ).fetchone()
    rev_id = int(rev_row["id"]) if rev_row else None

    # Flag any open personal paper book holders with a high-priority alert
    holders = conn.execute(
        "SELECT DISTINCT user_id FROM user_trades WHERE company_id = %s AND status = 'open'",
        (company_id,),
    ).fetchall()
    holder_alerts = 0
    for h in holders:
        dedupe = f"premise_revoked:{company_id}:{accession_number or ev_date_str}"
        ins = conn.execute(
            """
            INSERT INTO user_alerts (
                user_id, company_id, ticker, alert_type, severity, title, detail, dedupe_key
            ) VALUES (%s, %s, %s, 'premise_revoked', %s, %s, %s, %s)
            ON CONFLICT (user_id, dedupe_key) DO NOTHING
            RETURNING id
            """,
            (
                h["user_id"],
                company_id,
                ticker,
                "critical" if sev == "critical" else "high",
                f"{ticker}: Premise Revoked ({form_type}) — Re-underwriting {len(desk_list)} Desks"[:200],
                reason_txt[:500],
                dedupe,
            ),
        ).fetchone()
        if ins:
            holder_alerts += 1

    return {
        "revoked": True,
        "revocation_id": rev_id,
        "severity": sev,
        "revoked_desks": desk_list,
        "verdicts_invalidated": invalidated,
        "exploration_id": exp_id,
        "holder_alerts": holder_alerts,
    }


def load_active_revocations_map(conn, company_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Loads latest active (`status='reunderwriting'`) premise revocation per company_id."""
    cids = [int(c) for c in company_ids]
    if not cids:
        return {}
    rows = conn.execute(
        """
        SELECT DISTINCT ON (company_id)
               id, company_id, ticker, source_kind, form_type, accession_number,
               event_date, severity, reason, revoked_desks, verdicts_invalidated,
               status, created_at
        FROM premise_revocations
        WHERE company_id = ANY(%s) AND status = 'reunderwriting'
        ORDER BY company_id, created_at DESC
        """,
        (cids,),
    ).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        if d.get("event_date") is not None:
            d["event_date"] = str(d["event_date"])
        if hasattr(d.get("created_at"), "isoformat"):
            d["created_at"] = d["created_at"].isoformat()
        out[int(r["company_id"])] = d
    return out


def _load_prior_historical_baseline(conn, company_id: int) -> dict[str, Any] | None:
    """Falls back to the latest archived/stale desk_verdicts cohort for currently enabled eligible desks."""
    rows = conn.execute(
        """
        SELECT DISTINCT ON (dv.desk_code)
               dv.desk_code, dv.stance, dv.confidence::float8 AS confidence, dv.as_of_ts
        FROM desk_verdicts dv
        JOIN companies c ON c.id = dv.company_id
        JOIN desk_registry dr ON dr.code = dv.desk_code AND dr.enabled = TRUE
        WHERE dv.company_id = %s
          AND dv.is_stale = TRUE
          AND dv.desk_code <> 'trade_structurer'
          AND (dr.sector_filter IS NULL OR COALESCE(c.sector, 'Unknown') = ANY(dr.sector_filter))
          AND (dr.exclude_sectors IS NULL OR NOT (COALESCE(c.sector, 'Unknown') = ANY(dr.exclude_sectors)))
          AND (dr.industry_filter IS NULL OR COALESCE(c.industry, '') = ANY(dr.industry_filter))
        ORDER BY dv.desk_code, dv.as_of_ts DESC
        """,
        (company_id,),
    ).fetchall()
    if not rows:
        return None
    desk_stances: dict[str, int] = {}
    bear_st: int | None = None
    spec = []
    latest_ts = None
    for r in rows:
        dc = str(r["desk_code"])
        st = int(r["stance"])
        desk_stances[dc] = st
        if dc == "bear_critic":
            bear_st = st
        else:
            spec.append(r)
        if latest_ts is None or (r["as_of_ts"] and r["as_of_ts"] > latest_ts):
            latest_ts = r["as_of_ts"]
    score: float | None = None
    if spec:
        def _int(st: int) -> float:
            return 1.0 if st >= 2 else (0.78 if st == 1 else (-1.0 if st <= -2 else (-0.78 if st == -1 else 0.0)))
        num = sum(_int(int(v["stance"])) * float(v["confidence"] or 0.5) for v in spec)
        den = sum(max(0.25, float(v["confidence"] or 0.5)) for v in spec)
        score = round(num / den, 4) if den > 0 else 0.0
    flags: list[str] = []
    if bear_st is not None and score is not None:
        if (score >= 0.25 and bear_st < 0) or (score <= -0.25 and bear_st > 0):
            flags.append("bear_critic_opposed")
    return {
        "consensus_score": score,
        "desks_reporting": len(desk_stances),
        "bear_critic_stance": bear_st,
        "desk_stances": desk_stances,
        "risk_flags": flags,
        "coverage_complete": len(desk_stances) >= 4 and (bear_st is not None),
        "created_at": latest_ts.isoformat() if hasattr(latest_ts, "isoformat") else None,
        "source": "prior_archived_verdicts",
    }


def get_company_thesis_drift(
    conn,
    company_id: int,
    *,
    user_id: Any | None = None,
) -> dict[str, Any]:
    """Returns rolling Baseline-Diff Re-Assessment + active Premise Revocation for Stock Dossier."""
    current = build_live_thesis_state(conn, company_id, user_id=user_id)
    active_rev = load_active_revocations_map(conn, [company_id]).get(company_id)

    snaps = conn.execute(
        """
        SELECT id, consensus_score::float8 AS consensus_score, desks_reporting,
               bear_critic_stance, desk_stances_json, risk_flags_json,
               coverage_complete, created_at
        FROM thesis_baseline_snapshots
        WHERE company_id = %s AND snapshot_kind = 'sweep'
        ORDER BY created_at DESC
        LIMIT 2
        """,
        (company_id,),
    ).fetchall()

    baseline: dict[str, Any] | None = None
    if len(snaps) >= 2:
        p = snaps[1]
        baseline = {
            "consensus_score": p["consensus_score"],
            "desks_reporting": int(p["desks_reporting"] or 0),
            "bear_critic_stance": p["bear_critic_stance"],
            "desk_stances": dict(p["desk_stances_json"] or {}),
            "risk_flags": list(p["risk_flags_json"] or []),
            "coverage_complete": bool(p["coverage_complete"]),
            "created_at": p["created_at"].isoformat() if hasattr(p["created_at"], "isoformat") else None,
            "source": "prior_sweep_snapshot",
        }
    else:
        baseline = _load_prior_historical_baseline(conn, company_id)

    delta = compute_thesis_delta(baseline, current, active_revocation=active_rev)
    delta["active_revocation"] = active_rev
    return delta


def get_positions_entry_drift_map(
    conn,
    trades: Sequence[Mapping[str, Any]],
    *,
    user_id: Any | None = None,
) -> dict[str, dict[str, Any]]:
    """Computes Baseline-Diff Re-Assessment vs each open position's pinned entry baseline."""
    open_trades = [t for t in trades if str(t.get("status") or "") == "open" and t.get("company_id")]
    if not open_trades:
        return {}

    cids = sorted({int(t["company_id"]) for t in open_trades})
    tids = [str(t["id"]) for t in open_trades]

    rev_map = load_active_revocations_map(conn, cids)
    # Load pinned trade_entry snapshots if available
    entry_snaps: dict[str, dict[str, Any]] = {}
    try:
        rows = conn.execute(
            """
            SELECT ref_id, consensus_score::float8 AS consensus_score, desks_reporting,
                   bear_critic_stance, desk_stances_json, risk_flags_json,
                   coverage_complete, created_at
            FROM thesis_baseline_snapshots
            WHERE snapshot_kind = 'trade_entry' AND ref_id = ANY(%s)
            """,
            (tids,),
        ).fetchall()
        for r in rows:
            entry_snaps[str(r["ref_id"])] = {
                "consensus_score": r["consensus_score"],
                "desks_reporting": int(r["desks_reporting"] or 0),
                "bear_critic_stance": r["bear_critic_stance"],
                "desk_stances": dict(r["desk_stances_json"] or {}),
                "risk_flags": list(r["risk_flags_json"] or []),
                "coverage_complete": bool(r["coverage_complete"]),
                "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else None,
            }
    except Exception:  # noqa: BLE001
        pass

    live_cache: dict[int, dict[str, Any]] = {}
    out: dict[str, dict[str, Any]] = {}
    for t in open_trades:
        tid = str(t["id"])
        cid = int(t["company_id"])
        if cid not in live_cache:
            live_cache[cid] = build_live_thesis_state(conn, cid, user_id=user_id)
        cur = live_cache[cid]

        sk = str(t.get("structure_kind") or "equity_long")
        is_bear = str(t.get("direction") or "") == "bearish" or sk in ("put_spread", "equity_short", "long_put")
        pos_dir = "bearish" if is_bear else "bullish"

        base = entry_snaps.get(tid)
        if not base:
            # Lightweight fallback baseline from trade's entry structure_spec
            spec = t.get("structure_spec") or {}
            if spec.get("consensus_score") is not None:
                base = {
                    "consensus_score": float(spec["consensus_score"]),
                    "desks_reporting": cur.get("desks_reporting", 0),
                    "bear_critic_stance": None,
                    "desk_stances": {},
                    "risk_flags": [],
                    "coverage_complete": True,
                    "created_at": t["opened_at"].isoformat() if hasattr(t.get("opened_at"), "isoformat") else str(t.get("opened_at") or ""),
                }

        delta = compute_thesis_delta(
            base,
            cur,
            position_direction=pos_dir,
            active_revocation=rev_map.get(cid),
        )
        delta["active_revocation"] = rev_map.get(cid)
        out[tid] = delta
    return out

