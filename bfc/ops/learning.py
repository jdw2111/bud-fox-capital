"""Self-Improvement Engine v1 for Bud Fox Capital.

Closes the feedback loop across all 25 specialist desks:
  1. Empirical Desk Calibration: tracks per-desk hit rate, directional return,
     Information Coefficient (IC), Brier score, sector-specific edge, and
     Bayesian shrinkage-regularized weight proposals.
  2. Confidence Calibration: adjusts raw LLM stated confidence toward actual
     empirical hit probability (counteracting LLM overconfidence).
  3. Closed-Loop Post-Mortem Memory (`desk_postmortems`): converts stopped-out
     trades and large directional misses/wins into concise, reusable rules
     injected into future desk prompts for the same ticker or sector.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

from bfc.db import Database
from bfc.llm.router import LLMRouter, extract_json_object

log = logging.getLogger("bfc.ops.learning")


# ---------------------------------------------------------------------------
# Pure Deterministic Calibration & Statistical Helpers (100% Unit-Testable)
# ---------------------------------------------------------------------------


def compute_brier_score(pairs: list[tuple[float, int]]) -> float | None:
    """Computes Brier score mean((p - y)^2) where p in [0.05, 0.95], y in {0, 1}.

    Lower is better: 0.0 = perfect, 0.25 = random 50/50 coin flip.
    """
    if not pairs:
        return None
    total = 0.0
    for prob, outcome in pairs:
        p = max(0.05, min(0.95, float(prob)))
        y = 1.0 if outcome else 0.0
        total += (p - y) ** 2
    return round(total / len(pairs), 4)


def compute_information_coefficient(pairs: list[tuple[float, float]]) -> float | None:
    """Pearson correlation between signed conviction (stance*conf) and realized return."""
    n = len(pairs)
    if n < 3:
        return None
    xs = [float(a) for a, _ in pairs]
    ys = [float(b) for _, b in pairs]
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 1e-12 or dy <= 1e-12:
        return 0.0
    return round(max(-1.0, min(1.0, num / (dx * dy))), 4)


def compute_confidence_calibration_ratio(
    avg_stated_conf: float | None,
    actual_hit_rate: float | None,
    sample_count: int,
    shrink_k: float = 25.0,
) -> float:
    """Computes shrinkage-regularized multiplier mapping stated confidence -> actual hit rate."""
    if (
        sample_count <= 0
        or avg_stated_conf is None
        or actual_hit_rate is None
        or avg_stated_conf <= 0.05
    ):
        return 1.0
    raw_ratio = float(actual_hit_rate) / float(avg_stated_conf)
    shrink = sample_count / (sample_count + shrink_k)
    blended = 1.0 + shrink * (raw_ratio - 1.0)
    return round(max(0.60, min(1.15, blended)), 4)


def compute_bayesian_weight(
    current_weight: float,
    hit_rate: float | None,
    ic: float | None,
    sample_count: int,
    *,
    prior_weight: float = 1.0,
    min_samples: int = 15,
    shrink_k: float = 35.0,
) -> float:
    """Computes empirical-Bayes suggested desk weight with anti-overfitting shrinkage.

    - Below `min_samples`, stays strictly at `current_weight` (never overfits tiny samples).
    - Above `min_samples`, smoothly combines hit-rate edge (hit_rate - 0.50) and IC edge,
      shrunk toward `prior_weight` by `n / (n + shrink_k)` and clamped to `[0.35, 1.85]`.
    """
    if sample_count < min_samples or hit_rate is None:
        return round(float(current_weight), 2)

    hr_edge = (float(hit_rate) - 0.50) * 2.2  # +10% hit rate -> +0.22 raw boost
    ic_edge = (float(ic) if ic is not None else 0.0) * 1.1
    raw_target = float(prior_weight) * (1.0 + hr_edge + ic_edge)
    shrink = sample_count / (sample_count + shrink_k)
    blended = float(prior_weight) + shrink * (raw_target - float(prior_weight))
    return round(max(0.35, min(1.85, blended)), 2)


def apply_calibrated_confidence(raw_confidence: float, cal_ratio: float | None) -> float:
    """Applies a desk's empirical calibration ratio cleanly within [0.05, 0.98]."""
    ratio = float(cal_ratio) if cal_ratio is not None else 1.0
    return round(max(0.05, min(0.98, float(raw_confidence) * ratio)), 3)


# ---------------------------------------------------------------------------
# Database Calibration, Post-Mortem Memory & Overview Orchestrators
# ---------------------------------------------------------------------------


def calibrate_all_desks(db: Database, *, lookback_days: int = 180) -> dict[str, Any]:
    """Evaluates every enabled desk's out-of-sample skill using horizon-matched SPY-excess returns.

    Hardened against self-referential calibration bugs:
      - Evaluates strictly on `COALESCE(dv.raw_confidence, dv.confidence)` (never previously calibrated conf).
      - Only resolves matured verdicts where `as_of_ts + clamped_horizon <= now()` (fixed 20D or verdict horizon).
      - Marks at the first trading bar on/after the horizon maturity date (frozen outcome, not latest close).
      - Scores directional excess return vs SPY over the exact same window (removes raw market beta).
      - Deduplicates overlapping calls: at most 1 independent draw per `(desk_code, company_id, iso_week)`.
    """
    with db.connection() as conn:
        desks = conn.execute(
            """
            SELECT code, name, category, default_weight::float8 AS current_weight
            FROM desk_registry
            WHERE enabled = TRUE
            ORDER BY code
            """
        ).fetchall()

        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        spy_cid = int(spy_row["id"]) if spy_row else None

        # Pull matured, provenance-verified directional verdicts joined to entry & horizon-maturity bars
        verdicts = conn.execute(
            """
            SELECT dv.id, dv.desk_code, dv.company_id, c.ticker, COALESCE(c.sector, 'Unknown') AS sector,
                   dv.stance, COALESCE(dv.raw_confidence, dv.confidence)::float8 AS raw_confidence,
                   LEAST(GREATEST(COALESCE(dv.horizon_days, 20), 5), 60) AS eval_horizon_days,
                   dv.as_of_ts,
                   b_entry.close::float8 AS entry_px,
                   b_entry.ts::date AS entry_date,
                   b_mat.close::float8 AS mark_px,
                   b_mat.ts::date AS mark_date,
                   spy_e.close::float8 AS spy_entry_px,
                   spy_m.close::float8 AS spy_mark_px
            FROM desk_verdicts dv
            JOIN companies c ON c.id = dv.company_id
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m
                WHERE company_id = dv.company_id AND ts >= dv.as_of_ts
                ORDER BY ts ASC LIMIT 1
            ) b_entry ON TRUE
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m
                WHERE company_id = dv.company_id
                  AND ts >= dv.as_of_ts + (LEAST(GREATEST(COALESCE(dv.horizon_days, 20), 5), 60) || ' days')::interval
                ORDER BY ts ASC LIMIT 1
            ) b_mat ON TRUE
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m
                WHERE company_id = %s AND b_entry.ts IS NOT NULL AND ts::date <= b_entry.ts::date
                ORDER BY ts DESC LIMIT 1
            ) spy_e ON %s IS NOT NULL
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m
                WHERE company_id = %s AND b_mat.ts IS NOT NULL AND ts::date <= b_mat.ts::date
                ORDER BY ts DESC LIMIT 1
            ) spy_m ON %s IS NOT NULL
            WHERE dv.as_of_ts >= now() - (%s || ' days')::interval
              AND dv.stance <> 0
              AND COALESCE(dv.verified_provenance, TRUE) = TRUE
            ORDER BY dv.as_of_ts ASC
            """,
            (spy_cid, spy_cid, spy_cid, spy_cid, int(lookback_days)),
        ).fetchall()

        by_desk: dict[str, list[dict[str, Any]]] = {}
        for v in verdicts:
            by_desk.setdefault(v["desk_code"], []).append(v)

        snapshots_saved = 0
        results: list[dict[str, Any]] = []

        for d in desks:
            code = d["code"]
            curr_w = float(d["current_weight"])
            rows = by_desk.get(code, [])

            brier_pairs: list[tuple[float, int]] = []
            ic_pairs: list[tuple[float, float]] = []
            dir_returns: list[float] = []
            stated_confs: list[float] = []
            sector_buckets: dict[str, list[tuple[int, float]]] = {}
            seen_windows: set[tuple[int, int, int]] = set()

            for r in rows:
                ep = r["entry_px"]
                mp = r["mark_px"]
                ed = r["entry_date"]
                md = r["mark_date"]
                if not ep or not mp or ep <= 0 or not ed or not md or md <= ed:
                    continue
                # Deduplicate overlapping calls: 1 independent draw per (company, ISO year, ISO week)
                iso = ed.isocalendar()
                wkey = (int(r["company_id"]), int(iso[0]), int(iso[1]))
                if wkey in seen_windows:
                    continue
                seen_windows.add(wkey)

                stock_ret = (mp / ep) - 1.0
                spy_ep = r["spy_entry_px"]
                spy_mp = r["spy_mark_px"]
                spy_ret = ((spy_mp / spy_ep) - 1.0) if (spy_ep and spy_mp and spy_ep > 0) else 0.0
                excess_ret = stock_ret - spy_ret

                stance_val = int(r["stance"])
                sign = 1.0 if stance_val > 0 else -1.0
                dir_ret_pct = excess_ret * sign * 100.0
                hit = 1 if dir_ret_pct > 0 else 0
                conf = float(r["raw_confidence"])

                brier_pairs.append((conf, hit))
                ic_pairs.append(((stance_val / 2.0) * conf, excess_ret * 100.0))
                dir_returns.append(dir_ret_pct)
                stated_confs.append(conf)
                sector_buckets.setdefault(r["sector"], []).append((hit, dir_ret_pct))

            resolved = len(brier_pairs)
            hit_rate = round(sum(y for _, y in brier_pairs) / resolved, 4) if resolved else None
            avg_ret = round(sum(dir_returns) / resolved, 3) if resolved else None
            avg_conf = round(sum(stated_confs) / resolved, 4) if resolved else None
            brier = compute_brier_score(brier_pairs)
            ic = compute_information_coefficient(ic_pairs)
            cal_ratio = compute_confidence_calibration_ratio(avg_conf, hit_rate, resolved)
            sugg_w = compute_bayesian_weight(curr_w, hit_rate, ic, resolved)

            sector_edge: dict[str, dict[str, Any]] = {}
            for sec, items in sector_buckets.items():
                if len(items) < 2:
                    continue
                sector_edge[sec] = {
                    "n": len(items),
                    "hit_rate": round(sum(h for h, _ in items) / len(items), 3),
                    "avg_dir_ret_pct": round(sum(ret for _, ret in items) / len(items), 2),
                }

            conn.execute(
                """
                INSERT INTO desk_calibration_snapshots (
                    desk_code, lookback_days, total_calls, resolved_count,
                    hit_rate, avg_dir_return_pct, info_coefficient, brier_score,
                    avg_stated_conf, conf_calibration_ratio, current_weight,
                    suggested_weight, sector_edge_json, status
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,'pending')
                """,
                (
                    code,
                    int(lookback_days),
                    len(rows),
                    resolved,
                    hit_rate,
                    avg_ret,
                    ic,
                    brier,
                    avg_conf,
                    cal_ratio,
                    curr_w,
                    sugg_w,
                    json.dumps(sector_edge),
                ),
            )
            snapshots_saved += 1
            results.append(
                {
                    "desk_code": code,
                    "total_calls": len(rows),
                    "resolved": resolved,
                    "hit_rate": hit_rate,
                    "ic": ic,
                    "brier": brier,
                    "cal_ratio": cal_ratio,
                    "current_weight": curr_w,
                    "suggested_weight": sugg_w,
                }
            )

        conn.commit()

    return {
        "snapshots_saved": snapshots_saved,
        "lookback_days": lookback_days,
        "desks_with_resolved": sum(1 for r in results if r["resolved"] > 0),
        "results": results,
    }


def apply_calibrated_weights(
    db: Database,
    *,
    min_resolved: int = 20,
    actor: str = "system",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Applies latest Bayesian suggested weights to `desk_registry` where resolved >= min_resolved."""
    with db.connection() as conn:
        latest = conn.execute(
            """
            SELECT DISTINCT ON (desk_code)
                   id, desk_code, resolved_count, current_weight::float8 AS current_weight,
                   suggested_weight::float8 AS suggested_weight, hit_rate::float8 AS hit_rate,
                   info_coefficient::float8 AS ic
            FROM desk_calibration_snapshots
            ORDER BY desk_code, computed_at DESC
            """
        ).fetchall()

        changes: list[dict[str, Any]] = []
        for row in latest:
            if int(row["resolved_count"]) < int(min_resolved):
                continue
            cw = float(row["current_weight"])
            sw = float(row["suggested_weight"])
            if abs(sw - cw) < 0.02:
                continue
            changes.append(
                {
                    "snapshot_id": row["id"],
                    "desk_code": row["desk_code"],
                    "resolved_count": row["resolved_count"],
                    "hit_rate": row["hit_rate"],
                    "ic": row["ic"],
                    "old_weight": cw,
                    "new_weight": sw,
                }
            )
            if not dry_run:
                conn.execute(
                    "UPDATE desk_registry SET default_weight = %s WHERE code = %s",
                    (sw, row["desk_code"]),
                )
                conn.execute(
                    "UPDATE desk_calibration_snapshots SET status = 'applied' WHERE id = %s",
                    (row["id"],),
                )

        if changes and not dry_run:
            conn.execute(
                """
                INSERT INTO calibration_runs (actor, min_resolved, changes_json)
                VALUES (%s, %s, %s::jsonb)
                """,
                (actor, int(min_resolved), json.dumps(changes)),
            )
            conn.commit()

    return {"dry_run": dry_run, "min_resolved": min_resolved, "applied_count": len(changes), "changes": changes}


def get_desk_calibration_ratio(conn, desk_code: str) -> float:
    """Lookup of explicitly APPROVED ('applied') confidence calibration multiplier.

    Returns 1.0 unless an admin-approved snapshot exists with >= 25 independent matured calls,
    preventing unapproved 'pending' snapshots from creating feedback oscillations.
    """
    row = conn.execute(
        """
        SELECT conf_calibration_ratio::float8 AS ratio, resolved_count
        FROM desk_calibration_snapshots
        WHERE desk_code = %s AND status = 'applied'
        ORDER BY computed_at DESC
        LIMIT 1
        """,
        (desk_code,),
    ).fetchone()
    if not row or int(row["resolved_count"] or 0) < 25:
        return 1.0
    return float(row["ratio"] or 1.0)


def fetch_relevant_lessons(
    conn,
    *,
    desk_code: str,
    company_id: int,
    sector: str | None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Retrieves top active post-mortem lessons for this desk (same ticker -> same sector -> global)."""
    return conn.execute(
        """
        SELECT ticker, sector, outcome_kind, realized_dir_return_pct::float8 AS realized_dir_return_pct,
               root_cause, lesson_rule, created_at::date AS lesson_date
        FROM desk_postmortems
        WHERE desk_code = %s AND is_active = TRUE
        ORDER BY
            (company_id = %s) DESC,
            (COALESCE(sector, '') = COALESCE(%s, '')) DESC,
            created_at DESC
        LIMIT %s
        """,
        (desk_code, company_id, sector or "", int(limit)),
    ).fetchall()


def _deterministic_postmortem(item: dict[str, Any]) -> tuple[str, str]:
    """Zero-cost deterministic fallback post-mortem if LLM router is unavailable."""
    ticker = item["ticker"]
    desk = item["desk_code"]
    ret = float(item["realized_dir_return_pct"])
    stance_lbl = "bullish" if int(item["original_stance"]) > 0 else "bearish"
    inv = (item.get("invalidation_rule") or "no explicit stop trigger")[:140]
    if item["outcome_kind"] in ("big_miss", "stop_out"):
        root = (
            f"{desk} called {ticker} {stance_lbl} (conf {item['original_confidence']:.2f}) "
            f"but realized {ret:+.1f}% against thesis; prior invalidation was '{inv}'."
        )
        lesson = (
            f"Before assigning high conviction ({stance_lbl}) in {item.get('sector') or 'this sector'}, "
            f"stress-test the primary invalidation condition ({inv}) and reduce confidence if price trend contradicts thesis."
        )
    else:
        root = (
            f"{desk} correctly called {ticker} {stance_lbl} (conf {item['original_confidence']:.2f}) "
            f"delivering {ret:+.1f}% directional return."
        )
        lesson = (
            f"Reinforce the evidence combination that drove {ticker}'s {stance_lbl} edge in "
            f"{item.get('sector') or 'this sector'} when liquidity and peer confirmation align."
        )
    return root, lesson


def generate_postmortems(
    db: Database,
    *,
    router: LLMRouter | None = None,
    min_adverse_pct: float = -8.0,
    min_win_pct: float = 15.0,
    limit: int = 12,
) -> dict[str, Any]:
    """Scans resolved directional calls & closed model positions for high-signal lessons."""
    candidates: list[dict[str, Any]] = []
    with db.connection() as conn:
        # 1. Big directional misses or big wins on desk_verdicts not yet post-mortemed
        verdict_rows = conn.execute(
            """
            SELECT dv.id AS verdict_id, dv.desk_code, dv.company_id, c.ticker,
                   COALESCE(c.sector, 'Unknown') AS sector,
                   dv.stance AS original_stance, dv.confidence::float8 AS original_confidence,
                   dv.summary, dv.invalidation_rule,
                   b_entry.close::float8 AS entry_price,
                   b_now.close::float8 AS mark_price,
                   b_entry.ts::date AS entry_date,
                   b_now.ts::date AS mark_date
            FROM desk_verdicts dv
            JOIN companies c ON c.id = dv.company_id
            LEFT JOIN desk_postmortems pm ON pm.verdict_id = dv.id
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m
                WHERE company_id = dv.company_id AND ts <= dv.as_of_ts
                ORDER BY ts DESC LIMIT 1
            ) b_entry ON TRUE
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m
                WHERE company_id = dv.company_id
                ORDER BY ts DESC LIMIT 1
            ) b_now ON TRUE
            WHERE pm.id IS NULL
              AND dv.stance <> 0
              AND b_entry.close > 0 AND b_now.close > 0
              AND b_now.ts::date > b_entry.ts::date
            ORDER BY dv.as_of_ts DESC
            LIMIT 400
            """
        ).fetchall()

        for r in verdict_rows:
            sign = 1.0 if int(r["original_stance"]) > 0 else -1.0
            dir_ret = ((r["mark_price"] / r["entry_price"]) - 1.0) * sign * 100.0
            if dir_ret <= min_adverse_pct:
                kind = "big_miss"
            elif dir_ret >= min_win_pct:
                kind = "big_win"
            else:
                continue
            item = dict(r)
            item["realized_dir_return_pct"] = round(dir_ret, 3)
            item["outcome_kind"] = kind
            item["trade_position_id"] = None
            candidates.append(item)

        # 2. Closed model portfolio stop-outs (attributed to the strongest aligned desk on that ticker)
        closed_pos = conn.execute(
            """
            SELECT mp.id AS trade_position_id, mp.company_id, mp.ticker,
                   COALESCE(c.sector, 'Unknown') AS sector,
                   mp.direction, mp.entry_px::float8 AS entry_price,
                   mp.exit_px::float8 AS mark_price,
                   mp.realized_pct::float8 AS realized_dir_return_pct,
                   mp.exit_reason,
                   (SELECT dv.desk_code FROM desk_verdicts dv
                    WHERE dv.company_id = mp.company_id
                    ORDER BY abs(dv.stance) * dv.confidence DESC, dv.as_of_ts DESC
                    LIMIT 1) AS desk_code
            FROM model_portfolio_positions mp
            JOIN companies c ON c.id = mp.company_id
            LEFT JOIN desk_postmortems pm ON pm.trade_position_id = mp.id
            WHERE mp.status = 'closed'
              AND pm.id IS NULL
              AND mp.realized_pct IS NOT NULL
              AND (mp.exit_reason ILIKE '%%stop%%' OR mp.realized_pct <= %s OR mp.realized_pct >= %s)
            ORDER BY mp.closed_at DESC NULLS LAST
            LIMIT 25
            """,
            (min_adverse_pct, min_win_pct),
        ).fetchall()

        for p in closed_pos:
            if not p["desk_code"]:
                continue
            candidates.append(
                {
                    "verdict_id": None,
                    "trade_position_id": p["trade_position_id"],
                    "desk_code": p["desk_code"],
                    "company_id": p["company_id"],
                    "ticker": p["ticker"],
                    "sector": p["sector"],
                    "original_stance": 1 if p["direction"] in ("bullish", "long") else -1,
                    "original_confidence": 0.70,
                    "entry_price": p["entry_price"],
                    "mark_price": p["mark_price"],
                    "realized_dir_return_pct": round(float(p["realized_dir_return_pct"]), 3),
                    "outcome_kind": "stop_out" if float(p["realized_dir_return_pct"]) < 0 else "big_win",
                    "summary": f"Closed model trade ({p['exit_reason']})",
                    "invalidation_rule": p["exit_reason"] or "stop_loss",
                }
            )

        # 3. Closed personal Paper Book trades (options + equities, including IV/theta vs direction attribution)
        closed_user = conn.execute(
            """
            SELECT ut.id, ut.company_id, c.ticker, COALESCE(c.sector, 'Unknown') AS sector,
                   ut.structure_kind, ut.structure_spec, ut.direction,
                   ut.entry_px::float8 AS entry_price,
                   ut.exit_px::float8 AS mark_price,
                   ut.realized_pct::float8 AS realized_dir_return_pct,
                   ut.closed_at,
                   (SELECT dv.desk_code FROM desk_verdicts dv
                    WHERE dv.company_id = ut.company_id
                    ORDER BY abs(dv.stance) * dv.confidence DESC, dv.as_of_ts DESC
                    LIMIT 1) AS desk_code
            FROM user_trades ut
            JOIN companies c ON c.id = ut.company_id
            WHERE ut.status = 'closed'
              AND ut.realized_pct IS NOT NULL
              AND (ut.realized_pct <= %s OR ut.realized_pct >= %s)
              AND NOT EXISTS (
                  SELECT 1 FROM desk_postmortems pm
                  WHERE pm.company_id = ut.company_id
                    AND pm.created_at >= ut.closed_at - INTERVAL '1 hour'
                    AND pm.root_cause ILIKE '%%[Paper Book]%%'
              )
            ORDER BY ut.closed_at DESC NULLS LAST
            LIMIT 12
            """,
            (min_adverse_pct, min_win_pct),
        ).fetchall()

        for ut in closed_user:
            if not ut["desk_code"]:
                continue
            spec = ut.get("structure_spec") if isinstance(ut.get("structure_spec"), dict) else {}
            rc = spec.get("realized_close") if isinstance(spec.get("realized_close"), dict) else {}
            stk_pct = rc.get("stock_pct")
            opt_note = ""
            if rc.get("mark_source") == "opra_spread" and stk_pct is not None:
                opt_note = (
                    f" Spread {rc.get('entry_net_px')}->{rc.get('exit_net_px')} "
                    f"(stock move {float(stk_pct):+.1f}% vs option {float(ut['realized_dir_return_pct']):+.1f}% — "
                    f"{'direction + leverage' if (float(stk_pct) * float(ut['realized_dir_return_pct']) > 0) else 'IV crush / theta drag'})."
                )
            candidates.append(
                {
                    "verdict_id": None,
                    "trade_position_id": None,
                    "desk_code": ut["desk_code"],
                    "company_id": ut["company_id"],
                    "ticker": ut["ticker"],
                    "sector": ut["sector"],
                    "original_stance": 1 if ut["direction"] in ("bullish", "long") else -1,
                    "original_confidence": 0.72,
                    "entry_price": ut["entry_price"] or 0.0,
                    "mark_price": ut["mark_price"] or ut["entry_price"] or 0.0,
                    "realized_dir_return_pct": round(float(ut["realized_dir_return_pct"]), 3),
                    "outcome_kind": "stop_out" if float(ut["realized_dir_return_pct"]) < 0 else "big_win",
                    "summary": f"[Paper Book] Closed {ut['structure_kind']} ({ut['direction']}).{opt_note}",
                    "invalidation_rule": f"Paper Book {ut['structure_kind']} exit",
                }
            )

    # Prioritize largest magnitude moves first
    candidates.sort(key=lambda x: abs(float(x["realized_dir_return_pct"])), reverse=True)
    selected = candidates[: int(limit)]

    created = 0
    for item in selected:
        model_used = "deterministic"
        root_cause, lesson_rule = _deterministic_postmortem(item)

        if router is not None:
            try:
                sys_p = (
                    "You are the Chief Risk Officer & Post-Mortem Reviewer at Bud Fox Capital. "
                    "Return ONLY a JSON object with keys `root_cause` (<= 220 chars) and "
                    "`lesson_rule` (<= 220 chars, concrete future checklist rule for this specialist desk)."
                )
                usr_p = json.dumps(
                    {
                        "desk_code": item["desk_code"],
                        "ticker": item["ticker"],
                        "sector": item["sector"],
                        "outcome_kind": item["outcome_kind"],
                        "original_stance": item["original_stance"],
                        "original_confidence": item["original_confidence"],
                        "entry_price": item["entry_price"],
                        "mark_price": item["mark_price"],
                        "realized_dir_return_pct": item["realized_dir_return_pct"],
                        "original_summary": (item.get("summary") or "")[:400],
                        "invalidation_rule": (item.get("invalidation_rule") or "")[:200],
                    }
                )
                resp = router.complete(tier="fast", system_prompt=sys_p, user_prompt=usr_p)
                parsed = extract_json_object(resp.text)
                if parsed.get("root_cause") and parsed.get("lesson_rule"):
                    root_cause = str(parsed["root_cause"]).strip()[:400]
                    lesson_rule = str(parsed["lesson_rule"]).strip()[:400]
                    model_used = resp.model
            except Exception as exc:  # noqa: BLE001
                log.warning("Post-mortem LLM fallback for %s/%s: %s", item["desk_code"], item["ticker"], exc)

        with db.connection() as conn:
            conn.execute(
                """
                INSERT INTO desk_postmortems (
                    desk_code, company_id, ticker, sector, verdict_id, trade_position_id,
                    outcome_kind, original_stance, original_confidence, entry_price,
                    mark_price, realized_dir_return_pct, root_cause, lesson_rule, model_used
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING
                """,
                (
                    item["desk_code"],
                    item["company_id"],
                    item["ticker"],
                    item["sector"],
                    item["verdict_id"],
                    item["trade_position_id"],
                    item["outcome_kind"],
                    item["original_stance"],
                    item["original_confidence"],
                    item["entry_price"],
                    item["mark_price"],
                    item["realized_dir_return_pct"],
                    root_cause,
                    lesson_rule,
                    model_used,
                ),
            )
            conn.commit()
            created += 1

    return {"candidates_found": len(candidates), "postmortems_created": created}


def fetch_learning_overview(db: Database) -> dict[str, Any]:
    """Returns full Self-Improvement Engine state for the UI & MCP."""
    with db.connection() as conn:
        cal_rows = conn.execute(
            """
            SELECT DISTINCT ON (s.desk_code)
                   s.id, s.desk_code, dr.name AS desk_name, dr.category,
                   s.computed_at, s.lookback_days, s.total_calls, s.resolved_count,
                   s.hit_rate::float8 AS hit_rate,
                   s.avg_dir_return_pct::float8 AS avg_dir_return_pct,
                   s.info_coefficient::float8 AS info_coefficient,
                   s.brier_score::float8 AS brier_score,
                   s.avg_stated_conf::float8 AS avg_stated_conf,
                   s.conf_calibration_ratio::float8 AS conf_calibration_ratio,
                   dr.default_weight::float8 AS current_weight,
                   s.suggested_weight::float8 AS suggested_weight,
                   s.sector_edge_json, s.status
            FROM desk_calibration_snapshots s
            JOIN desk_registry dr ON dr.code = s.desk_code
            ORDER BY s.desk_code, s.computed_at DESC
            """
        ).fetchall()

        lessons = conn.execute(
            """
            SELECT pm.id, pm.desk_code, dr.name AS desk_name, pm.ticker, pm.sector,
                   pm.outcome_kind, pm.original_stance,
                   pm.original_confidence::float8 AS original_confidence,
                   pm.realized_dir_return_pct::float8 AS realized_dir_return_pct,
                   pm.root_cause, pm.lesson_rule, pm.model_used, pm.created_at
            FROM desk_postmortems pm
            JOIN desk_registry dr ON dr.code = pm.desk_code
            WHERE pm.is_active = TRUE
            ORDER BY pm.created_at DESC
            LIMIT 40
            """
        ).fetchall()

        runs = conn.execute(
            """
            SELECT id, applied_at, actor, min_resolved, changes_json
            FROM calibration_runs
            ORDER BY applied_at DESC
            LIMIT 10
            """
        ).fetchall()

    total_resolved = sum(int(r["resolved_count"] or 0) for r in cal_rows)
    valid_briers = [float(r["brier_score"]) for r in cal_rows if r["brier_score"] is not None]
    valid_ics = [float(r["info_coefficient"]) for r in cal_rows if r["info_coefficient"] is not None]
    pending_proposals = sum(
        1
        for r in cal_rows
        if int(r["resolved_count"] or 0) >= 20
        and abs(float(r["suggested_weight"]) - float(r["current_weight"])) >= 0.02
    )

    # Head-to-Head Alpha Proof (Regime Meta-Weighted AI vs Equal-Weight AI vs Vol Alpha vs Dumb Momentum vs SPY)
    head_to_head_proof: dict[str, Any] = {"rows": [], "spy_return_pct": None, "meta_vs_momentum_pct": None, "ai_vs_momentum_pct": None}
    try:
        from bfc.ops.model_portfolios import fetch_model_portfolios_overview

        mp_ov = fetch_model_portfolios_overview(db)
        by_code = {str(p.get("code")): p for p in (mp_ov.get("portfolios") or [])}
        featured = [
            ("meta_adaptive_shadow", "Regime Meta-Weighted AI", "ai_meta"),
            ("broad_ls_045", "Equal-Weight 14-Desk AI (L/S)", "ai_equal"),
            ("long_only_045", "14-Desk Long-Only AI", "ai_long"),
            ("smart_money_insiders", "Smart Money & Insider Conviction (Form 4 + 13F)", "ai_smart_money"),
            ("vol_regime_alpha", "Volatility Regime Alpha (Options)", "ai_vol"),
            ("baseline_momentum", "Dumb Price Momentum ($0 AI Control)", "control"),
        ]
        rows_h2h: list[dict[str, Any]] = []
        spy_ret: float | None = None
        for code, label, role in featured:
            p = by_code.get(code)
            if not p:
                continue
            m = p.get("metrics") or {}
            if spy_ret is None and m.get("spy_return_pct") is not None:
                spy_ret = float(m["spy_return_pct"])
            rows_h2h.append({
                "code": code,
                "label": label,
                "role": role,
                "nav_usd": m.get("nav_usd", 100000.0),
                "total_return_pct": float(m.get("total_return_pct") or 0.0),
                "alpha_vs_spy_pct": m.get("alpha_vs_spy_pct"),
                "win_rate_pct": m.get("win_rate_pct"),
                "open_positions": int(m.get("open_positions") or 0),
                "closed_positions": int(m.get("closed_positions") or 0),
            })
        mom_row = next((x for x in rows_h2h if x["code"] == "baseline_momentum"), None)
        meta_row = next((x for x in rows_h2h if x["code"] == "meta_adaptive_shadow"), None)
        ai_rows = [x for x in rows_h2h if x["role"] != "control"]
        ai_avg = round(sum(x["total_return_pct"] for x in ai_rows) / len(ai_rows), 2) if ai_rows else None
        meta_vs_mom = round(meta_row["total_return_pct"] - mom_row["total_return_pct"], 2) if (meta_row and mom_row) else None
        ai_vs_mom = round(ai_avg - mom_row["total_return_pct"], 2) if (ai_avg is not None and mom_row) else None
        head_to_head_proof = {
            "rows": rows_h2h,
            "spy_return_pct": round(spy_ret, 2) if spy_ret is not None else None,
            "ai_avg_return_pct": ai_avg,
            "momentum_return_pct": mom_row["total_return_pct"] if mom_row else None,
            "meta_vs_momentum_pct": meta_vs_mom,
            "ai_vs_momentum_pct": ai_vs_mom,
        }
    except Exception:
        pass

    return {
        "summary": {
            "desks_tracked": len(cal_rows),
            "total_resolved_calls": total_resolved,
            "avg_brier_score": round(sum(valid_briers) / len(valid_briers), 4) if valid_briers else None,
            "avg_ic": round(sum(valid_ics) / len(valid_ics), 4) if valid_ics else None,
            "active_lessons": len(lessons),
            "ready_weight_proposals": pending_proposals,
        },
        "head_to_head_proof": head_to_head_proof,
        "desks": [dict(r) for r in cal_rows],
        "postmortems": [dict(r) for r in lessons],
        "calibration_runs": [dict(r) for r in runs],
    }
