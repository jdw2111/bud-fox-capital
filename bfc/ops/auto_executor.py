"""Autonomous Personal Mandate Auto-Executor & Live Trade Tracker.

Replaces manual Trade Approval triage with autonomous Paper-Trading execution
governed strictly by each user's saved portfolio mandate (`user_profiles.portfolio_prefs`),
turning the Trade Approval Queue into a Live Trade Tracker showing execution timestamps,
live mark-to-market P&L, R-multiples, thesis drift, and broker receipts.

Safety guardrail:
  - Strictly executes ONLY against Paper Trading accounts (never live real-money routing).
  - Enforces target position count, sector caps, single-name caps, Catalyst Guard,
    and stop-loss / thesis-flip / profit-target exits.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.alpaca import AlpacaAccountRouter
from bfc.ops.performance import close_paper_trade, fetch_user_paper_book
from bfc.ops.portfolio_advisor import (
    DEFAULT_NAV_USD,
    _days_until,
    _is_defined_risk,
    evaluate_holdings_actions,
    load_user_portfolio_prefs,
)

log = logging.getLogger("bfc.auto_executor")

MAX_OPTION_SPREAD_WIDTH_PCT = 22.0
MIN_OPTION_LEG_OI = 25


def _check_option_legs_liquidity(
    structure_kind: str,
    legs: list[dict[str, Any]] | None,
) -> tuple[bool, str]:
    """Validates that an options proposal has real strike legs, two-sided quotes, tight bid-ask, and OI."""
    sk = str(structure_kind or "").lower()
    if sk not in ("call_spread", "put_spread", "collar", "iron_condor", "calendar_spread", "long_call", "long_put"):
        return True, "ok"

    min_legs = 1 if sk in ("long_call", "long_put") else 2
    if not legs or not isinstance(legs, list) or len(legs) < min_legs:
        return False, "Missing option strike legs"

    debit_sum = 0.0
    strikes: list[float] = []
    for lg in legs:
        bid = lg.get("bid")
        ask = lg.get("ask")
        mid = lg.get("mid")
        oi = lg.get("oi") if lg.get("oi") is not None else lg.get("open_interest")
        if bid is not None and ask is not None:
            bf, af = float(bid), float(ask)
            if bf <= 0 or af <= bf:
                return False, f"Illiquid option leg (${lg.get('strike')}: bid={bf:.2f}/ask={af:.2f})"
            mf = 0.5 * (bf + af)
            spread_abs = af - bf
            spread_pct = (spread_abs / mf) * 100.0 if mf > 0 else 999.0
            # Allow up to $0.15 tick spread on low-priced (<$1) options; otherwise enforce <=22% bid-ask width
            if spread_pct > MAX_OPTION_SPREAD_WIDTH_PCT and spread_abs > 0.15:
                return False, f"Wide option bid-ask ({spread_pct:.0f}% > {MAX_OPTION_SPREAD_WIDTH_PCT:.0f}% max)"
        if oi is not None and int(oi) < MIN_OPTION_LEG_OI:
            return False, f"Low option OI ({int(oi)} < {MIN_OPTION_LEG_OI} min)"

        side = str(lg.get("side") or "BUY").upper()
        sign = 1.0 if side == "BUY" else -1.0
        px_m = float(mid) if (mid is not None and float(mid) > 0) else (0.5 * (float(bid) + float(ask)) if (bid and ask) else 0.0)
        debit_sum += sign * px_m
        if lg.get("strike") is not None:
            strikes.append(float(lg["strike"]))

    if sk in ("call_spread", "put_spread") and len(strikes) == 2:
        width = abs(strikes[0] - strikes[1])
        if width > 0 and debit_sum > 0 and (debit_sum / width) > 0.70:
            return False, f"Rich spread cost ({debit_sum/width*100:.0f}% of width > 70% max)"

    return True, "ok"


def _score_pending_proposal_for_mandate(
    prop_row: dict[str, Any],
    *,
    held_tickers: set[str],
    sector_counts: dict[str, int],
    total_open: int,
    prefs: dict[str, Any],
    today: date,
    bull_count: int | None = None,
    bear_count: int | None = None,
    squeeze_gate: dict[str, Any] | None = None,
) -> tuple[bool, float, str]:
    """Determines whether a pending trade proposal satisfies the user's mandate.

    Enforces:
      - No duplicate tickers & sector concentration cap
      - Catalyst Guard on unhedged equities
      - Options liquidity gate (real legs, two-sided quotes, <=22% bid-ask width, >=25 OI)
      - Directional net-exposure balance guardrail (stays inside mandate net exposure band)

    Returns (eligible, score, reason_or_skip_label).
    """
    tkr = str(prop_row.get("ticker") or "").upper()
    if tkr in held_tickers:
        return False, -1.0, "Already held in book"

    p = prop_row.get("proposed_structure") or {}
    sk = str(p.get("structure_kind") or "other")
    if sk == "no_trade":
        return False, -1.0, "No trade structure"

    # Options liquidity & leg completeness gate (when legs are present or required by spread structure)
    liq_ok, liq_why = _check_option_legs_liquidity(sk, p.get("legs"))
    if not liq_ok:
        return False, 0.0, liq_why

    cs = float(p.get("consensus_score") or 0.0)
    abs_cs = abs(cs)
    min_buy = max(0.45, float(prefs.get("min_consensus_buy") or 0.55) - 0.05)
    if abs_cs < min_buy:
        return False, 0.0, f"Conviction {abs_cs:.2f} below {min_buy:.2f} floor"

    sec = str(prop_row.get("sector") or "Other")
    max_sec_pct = float(prefs.get("max_sector_pct") or 25.0)
    target_pos = max(4, int(prefs.get("target_positions") or 15))
    denom = max(total_open + 1, min(target_pos, 8))
    projected_sec_pct = 100.0 * (sector_counts.get(sec, 0) + 1) / denom
    if total_open >= 3 and projected_sec_pct > max_sec_pct + 2.0:
        return False, 0.0, f"{sec} at {max_sec_pct:.0f}% sector cap"

    # Directional net-exposure guardrail (prevents book from skewing heavily one-sided)
    direction = str(p.get("direction") or ("bearish" if sk in ("put_spread", "equity_short", "long_put") else "bullish")).lower()
    is_bear = direction == "bearish" or sk in ("put_spread", "equity_short", "long_put")

    # Deterministic ticker short-squeeze guardrail for bearish trades
    squeeze_penalty = 0.0
    if is_bear and squeeze_gate:
        if squeeze_gate.get("block_short"):
            return False, 0.0, f"Short-squeeze gate ({squeeze_gate.get('summary') or 'extreme crowding'})"
        extra_req = float(squeeze_gate.get("extra_short_threshold") or 0.0)
        if extra_req > 0 and abs_cs < (min_buy + extra_req):
            return (
                False,
                0.0,
                f"Elevated squeeze risk ({squeeze_gate.get('summary')}): conviction {abs_cs:.2f} < {min_buy + extra_req:.2f}",
            )
        if squeeze_gate.get("level") == "elevated_squeeze_risk":
            squeeze_penalty = 12.0
    net_min = float(prefs.get("net_exposure_min") if prefs.get("net_exposure_min") is not None else 15.0)
    net_max = float(prefs.get("net_exposure_max") if prefs.get("net_exposure_max") is not None else 55.0)
    dir_balance_bonus = 0.0
    if bull_count is not None and bear_count is not None and total_open >= 4:
        proj_bull = bull_count + (0 if is_bear else 1)
        proj_bear = bear_count + (1 if is_bear else 0)
        proj_tot = max(1, proj_bull + proj_bear)
        proj_net_pct = 100.0 * (proj_bull - proj_bear) / proj_tot
        cur_net_pct = 100.0 * (bull_count - bear_count) / max(1, bull_count + bear_count)
        mid_net = 0.5 * (net_min + net_max)

        # Hard cap: never let bearish trades push net exposure below mandate floor (with small 5% buffer)
        if is_bear and proj_net_pct < (net_min - 5.0):
            return False, 0.0, f"Bearish cap (net {cur_net_pct:+.0f}% below mandate {net_min:+.0f}% floor)"
        # Hard cap: once book has >=6 positions, don't push bullish exposure far past mandate ceiling
        if (not is_bear) and total_open >= 6 and proj_net_pct > (net_max + 15.0) and net_max < 85.0:
            return False, 0.0, f"Bullish cap (net {cur_net_pct:+.0f}% above mandate {net_max:+.0f}% cap)"

        # Reward trades that move current net exposure closer to mandate midpoint
        if abs(proj_net_pct - mid_net) < abs(cur_net_pct - mid_net):
            dir_balance_bonus = 12.0

    # Catalyst guard on unhedged equities
    cat_days = int(prefs.get("catalyst_guard_days") or 10)
    ev_days = _days_until(prop_row.get("next_event_date"), today)
    is_def = _is_defined_risk(sk)
    if ev_days is not None and 0 <= ev_days <= cat_days and not is_def:
        return False, 0.0, f"Unhedged event in {ev_days}d (Catalyst Guard)"

    # Score (0-100+) rewarding conviction, diversification, directional balance, R:R, and defined-risk protection
    score = min(45.0, abs_cs * 55.0) + dir_balance_bonus - squeeze_penalty
    if sector_counts.get(sec, 0) == 0:
        score += 25.0
    elif sector_counts.get(sec, 0) == 1:
        score += 14.0
    else:
        score += 4.0

    ml = float(p.get("est_max_loss_usd") or 0.0)
    mg = float(p.get("est_max_gain_usd") or 0.0)
    if ml > 0 and mg > 0:
        rr = mg / ml
        if rr >= 2.2:
            score += 15.0
        elif rr >= 1.6:
            score += 10.0
    if is_def:
        score += 8.0
    if ev_days is None or ev_days > cat_days:
        score += 7.0

    why = f"Mandate fit {int(round(score))}/100 ({sec}, {'defined-risk' if is_def else 'core equity'}, signal {cs:+.2f})"
    return True, round(score, 2), why


def run_user_mandate_auto_execution(
    admin_db: Database,
    app_db: Database,
    settings: Settings,
    *,
    user_handle: str = "bud",
    dry_run: bool = False,
    max_new_per_run: int = 6,
) -> dict[str, Any]:
    """Autonomously manages exits and executes top mandate-compliant proposals for `user_handle`."""
    with admin_db.connection() as conn:
        u = conn.execute(
            """
            SELECT u.id, u.handle, up.sharing_default
            FROM users u
            JOIN user_profiles up ON up.user_id = u.id
            WHERE u.handle = %s
            """,
            (user_handle,),
        ).fetchone()
    if not u:
        return {"skipped": True, "reason": f"user_not_found:{user_handle}"}

    uid: UUID = u["id"]
    prefs = load_user_portfolio_prefs(admin_db, uid)
    if not prefs.get("auto_execute_enabled", True):
        return {
            "skipped": True,
            "reason": "auto_execute_paused",
            "handle": user_handle,
            "mandate": prefs.get("label"),
        }

    # Resolve live paper NAV & paper-only Alpaca bridge
    alpaca_bridge = None
    nav_usd = float(prefs.get("nav_usd") or DEFAULT_NAV_USD)
    try:
        router = AlpacaAccountRouter.for_user(settings, admin_db, user_handle=user_handle)
        candidate = router.bridge_for_manual()
        if candidate and candidate.is_configured:
            # Hard safety guardrail: NEVER auto-execute on live real-money URL!
            base_url = str(getattr(candidate, "_base", None) or getattr(candidate, "_base_url", None) or "").lower()
            if "paper" in base_url:
                alpaca_bridge = candidate
                summary = candidate.get_account_summary()
                if summary.get("equity_usd") and float(summary["equity_usd"]) > 1000:
                    nav_usd = float(summary["equity_usd"])
    except Exception as exc:  # noqa: BLE001
        log.warning("Auto-executor Alpaca lookup skipped for %s: %s", user_handle, exc)

    prefs["nav_usd"] = round(nav_usd, 2)
    paper_book = fetch_user_paper_book(admin_db, app_db, uid)
    open_trades = [t for t in (paper_book.get("trades") or []) if t.get("status") == "open"]

    # Step 1: Evaluate open holdings for urgent auto-exits (thesis flip, stop hit, DTE<=5, +2R target)
    held_cids = list({int(t["company_id"]) for t in open_trades})
    live_signals: dict[int, dict[str, Any]] = {}
    next_events: dict[int, dict[str, Any]] = {}
    if held_cids:
        with admin_db.connection() as conn:
            sig_rows = conn.execute(
                """
                SELECT company_id, consensus_score::float8 AS consensus_score, desks_reporting,
                       (GREATEST(bullish_desks, bearish_desks)::float8 / GREATEST(desks_reporting, 1)::float8) AS agreement_ratio
                FROM v_user_consensus_signals
                WHERE user_id = %s AND company_id = ANY(%s)
                """,
                (uid, held_cids),
            ).fetchall()
            live_signals = {int(r["company_id"]): dict(r) for r in sig_rows}
            ev_rows = conn.execute(
                """
                SELECT DISTINCT ON (company_id) company_id, event_type, event_date, title
                FROM corporate_events
                WHERE company_id = ANY(%s) AND event_date >= CURRENT_DATE
                ORDER BY company_id, event_date ASC
                """,
                (held_cids,),
            ).fetchall()
            next_events = {int(r["company_id"]): dict(r) for r in ev_rows}

    actions, _holds, _metrics = evaluate_holdings_actions(open_trades, live_signals, next_events, {}, prefs)
    auto_closed: list[dict[str, Any]] = []
    closed_ids: set[str] = set()
    for act in actions:
        # Auto-execute hard risk/exit triggers (OPRA -50% debit stop, 60% max-profit cap, thesis flip, DTE<=5, +2.5R)
        is_hard_exit = (
            act["action"] in ("SELL · THESIS FLIP", "SELL · STOP HIT", "ROLL / CLOSE · DTE", "TAKE PROFIT · 60% MAX")
            or (act["action"].startswith("TRIM 50%") and float(act.get("live_r") or 0.0) >= float(prefs["take_profit_r"]) + 0.5)
        )
        if not is_hard_exit:
            continue
        tid = str(act["trade_id"])
        if dry_run:
            auto_closed.append({"trade_id": tid, "ticker": act["ticker"], "action": act["action"], "dry_run": True})
            closed_ids.add(tid)
            continue
        res = close_paper_trade(admin_db, app_db, user_id=uid, trade_id=UUID(tid))
        if res:
            closed_ids.add(tid)
            if alpaca_bridge is not None:
                try:
                    t_match = next((t for t in open_trades if str(t["id"]) == tid), None)
                    spec = (t_match or {}).get("structure_spec") or {}
                    alpaca_bridge.close_position_or_spread(
                        ticker=act["ticker"],
                        structure_kind=str(act["structure_kind"]),
                        legs=spec.get("legs") or [],
                        is_crypto=(act.get("sector") == "Crypto"),
                        db=admin_db,
                        company_id=int(act["company_id"]),
                        source_id=f"auto_{tid}",
                        exit_reason=act["action"],
                        created_by=f"auto_mandate:{user_handle}",
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("Auto-exit Alpaca mirror skipped for %s: %s", act["ticker"], exc)
            auto_closed.append({
                "trade_id": tid,
                "ticker": act["ticker"],
                "action": act["action"],
                "realized_pct": res.get("realized_pct"),
                "realized_r": res.get("realized_r"),
            })

    # Recompute remaining open holdings state after exits (including live bull/bear directional mix)
    remaining_open = [t for t in open_trades if str(t["id"]) not in closed_ids]
    held_tickers = {str(t["ticker"]).upper() for t in remaining_open}
    sector_counts: dict[str, int] = {}
    bull_count = 0
    bear_count = 0
    for t in remaining_open:
        s = str(t.get("sector") or "Other")
        sector_counts[s] = sector_counts.get(s, 0) + 1
        is_b = t.get("direction") == "bearish" or str(t.get("structure_kind") or "") in ("put_spread", "equity_short", "long_put")
        if is_b:
            bear_count += 1
        else:
            bull_count += 1

    target_pos = int(prefs.get("target_positions") or 15)
    slots_open = max(0, target_pos - len(remaining_open))

    # Step 2: Load pending trade_approvals and rank by Mandate Fit
    with app_db.user_rls_transaction(uid) as conn:
        pending_rows = conn.execute(
            """
            SELECT a.id, a.company_id, a.trade_idea_node_id, c.ticker, c.name, c.sector,
                   a.proposed_structure, a.created_at,
                   b.close::float8 AS spot_px,
                   ev.event_date AS next_event_date
            FROM trade_approvals a
            JOIN companies c ON c.id = a.company_id
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
            ) b ON true
            LEFT JOIN LATERAL (
                SELECT event_date FROM corporate_events
                WHERE company_id = c.id AND event_date >= CURRENT_DATE
                ORDER BY event_date ASC LIMIT 1
            ) ev ON true
            WHERE a.user_id = %s AND a.decision = 'pending'
            ORDER BY a.created_at DESC
            LIMIT 160
            """,
            (uid,),
        ).fetchall()

    today_d = date.today()
    # Deduplicate by ticker (keep newest pending proposal per ticker)
    dedup_pending: list[dict[str, Any]] = []
    seen_pending_tkrs: set[str] = set()
    dup_ids: list[int] = []
    for r in pending_rows:
        tkr = str(r["ticker"]).upper()
        if tkr in seen_pending_tkrs:
            dup_ids.append(int(r["id"]))
            continue
        seen_pending_tkrs.add(tkr)
        dedup_pending.append(dict(r))

    # Clean up duplicate pending rows cleanly
    if dup_ids and not dry_run:
        with app_db.user_rls_transaction(uid) as conn:
            conn.execute(
                """
                UPDATE trade_approvals
                SET decision = 'expired', decided_via = 'auto_mandate_dedupe',
                    decision_note = 'Superseded by newer proposal for same ticker', decided_at = now()
                WHERE id = ANY(%s) AND decision = 'pending'
                """,
                (dup_ids,),
            )

    # Iteratively select best mandate-compliant proposals up to open slots
    executed: list[dict[str, Any]] = []
    risk_pct = float(prefs.get("max_risk_per_trade_pct") or 1.25)
    max_single = float(prefs.get("max_single_pct") or 8.0)
    vis = u["sharing_default"] or "private"

    squeeze_by_cid: dict[int, dict[str, Any]] = {}
    with admin_db.connection() as conn:
        circle = conn.execute(
            "SELECT circle_id FROM user_circle_members WHERE user_id = %s LIMIT 1",
            (uid,),
        ).fetchone()
        try:
            from bfc.ops.credit_context import load_ticker_short_squeeze_map

            pending_cids = [int(r["company_id"]) for r in dedup_pending if r.get("company_id") is not None]
            if pending_cids:
                squeeze_by_cid = load_ticker_short_squeeze_map(conn, pending_cids)
        except Exception as exc:  # noqa: BLE001
            log.warning("Auto-exec short-squeeze map load failed (continuing): %s", exc)
    cid_circle = circle["circle_id"] if (circle and vis == "trusted_circle") else None

    pool = list(dedup_pending)
    while slots_open > 0 and len(executed) < max_new_per_run and pool:
        scored_pool: list[tuple[float, dict[str, Any], str]] = []
        for row in pool:
            ok, sc, why = _score_pending_proposal_for_mandate(
                row,
                held_tickers=held_tickers,
                sector_counts=sector_counts,
                total_open=len(remaining_open) + len(executed),
                prefs=prefs,
                today=today_d,
                bull_count=bull_count,
                bear_count=bear_count,
                squeeze_gate=squeeze_by_cid.get(int(row["company_id"])) if row.get("company_id") is not None else None,
            )
            if ok:
                scored_pool.append((sc, row, why))
        if not scored_pool:
            break
        scored_pool.sort(key=lambda x: -x[0])
        best_score, best_row, best_why = scored_pool[0]
        pool = [r for r in pool if r["id"] != best_row["id"]]

        prop = best_row["proposed_structure"] or {}
        sk = str(prop.get("structure_kind") or "equity_long")
        direction = str(prop.get("direction") or ("bearish" if sk in ("put_spread", "equity_short") else "bullish"))
        spot_px = best_row.get("spot_px")
        is_def = _is_defined_risk(sk)

        if is_def:
            alloc_pct = round(risk_pct, 2)
            notional_usd = round(nav_usd * (alloc_pct / 100.0), 2)
        else:
            alloc_pct = round(min(max_single, risk_pct / 0.07), 2)
            notional_usd = round(nav_usd * (alloc_pct / 100.0), 2)

        tkr = str(best_row["ticker"]).upper()
        sec = str(best_row.get("sector") or "Other")

        if dry_run:
            executed.append({
                "approval_id": int(best_row["id"]),
                "ticker": tkr,
                "name": best_row.get("name"),
                "sector": sec,
                "structure_kind": sk,
                "direction": direction,
                "notional_usd": notional_usd,
                "score": best_score,
                "why": best_why,
                "dry_run": True,
            })
            held_tickers.add(tkr)
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
            if direction == "bearish" or sk in ("put_spread", "equity_short", "long_put"):
                bear_count += 1
            else:
                bull_count += 1
            slots_open -= 1
            continue

        # Execute: approve proposal -> mirror on Alpaca Paper -> book into user_trades
        alpaca_receipt: dict[str, Any] | None = None
        if alpaca_bridge is not None:
            try:
                legs = prop.get("legs") or []
                if sk in ("call_spread", "put_spread") and len(legs) == 2:
                    alpaca_receipt = alpaca_bridge.submit_multi_leg_option_spread(
                        ticker=tkr,
                        structure_kind=sk,
                        legs=legs,
                        notional_usd=float(notional_usd),
                        net_debit=prop.get("net_debit"),
                        db=admin_db,
                        company_id=int(best_row["company_id"]),
                        source_type="auto_mandate",
                        source_id=str(best_row["id"]),
                        code_or_handle=user_handle,
                        created_by=f"auto_mandate:{user_handle}",
                    )
                elif sk in ("equity_long", "equity_short"):
                    alpaca_receipt = alpaca_bridge.submit_paper_equity_order(
                        ticker=tkr,
                        side="buy" if direction == "bullish" else "sell",
                        notional_usd=float(notional_usd),
                        spot_px=spot_px,
                        is_crypto=(sec == "Crypto"),
                        db=admin_db,
                        company_id=int(best_row["company_id"]),
                        source_type="auto_mandate",
                        source_id=str(best_row["id"]),
                        code_or_handle=user_handle,
                        created_by=f"auto_mandate:{user_handle}",
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("Auto-execute Alpaca paper routing skipped for %s: %s", tkr, exc)

        with app_db.user_rls_transaction(uid) as conn:
            conn.execute(
                """
                UPDATE trade_approvals
                SET decision = 'approved',
                    decided_via = %s,
                    decision_note = %s,
                    decided_at = now()
                WHERE id = %s AND decision = 'pending'
                """,
                (f"auto_mandate:{prefs.get('preset', 'capital_preservation_alpha')}", best_why, int(best_row["id"])),
            )
            port = conn.execute("SELECT id FROM user_portfolios WHERE user_id = %s LIMIT 1", (uid,)).fetchone()
            if not port:
                port = conn.execute(
                    """
                    INSERT INTO user_portfolios (user_id, name, is_paper, visibility, shared_circle_id)
                    VALUES (%s, 'Primary Paper Book', true, %s, %s)
                    RETURNING id
                    """,
                    (uid, vis, cid_circle),
                ).fetchone()
            note_txt = f"[Auto-Executed · {prefs.get('label')}] {best_why}. {str(prop.get('rationale') or '')[:220]}".strip()
            tr = conn.execute(
                """
                INSERT INTO user_trades (
                    portfolio_id, user_id, company_id, trade_idea_node_id,
                    structure_kind, structure_spec, direction, visibility, shared_circle_id,
                    pct_portfolio_wt, risk_r_budget, entry_px, private_notional_usd, thesis_note
                )
                VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id, opened_at
                """,
                (
                    port["id"],
                    uid,
                    int(best_row["company_id"]),
                    best_row["trade_idea_node_id"],
                    sk,
                    json.dumps(prop),
                    direction,
                    vis,
                    cid_circle,
                    alloc_pct,
                    risk_pct,
                    spot_px,
                    notional_usd,
                    note_txt,
                ),
            ).fetchone()

        # Pin an immutable entry baseline snapshot for Baseline-Diff Re-Assessment
        try:
            from bfc.ops.thesis_drift import record_thesis_snapshot

            if tr and tr.get("id"):
                with admin_db.connection() as aconn:
                    record_thesis_snapshot(
                        aconn,
                        int(best_row["company_id"]),
                        snapshot_kind="trade_entry",
                        ref_id=str(tr["id"]),
                        user_id=uid,
                    )
                    aconn.commit()
        except Exception:  # noqa: BLE001
            pass

        executed.append({
            "approval_id": int(best_row["id"]),
            "trade_id": str(tr["id"]) if tr else None,
            "ticker": tkr,
            "name": best_row.get("name"),
            "sector": sec,
            "structure_kind": sk,
            "direction": direction,
            "notional_usd": notional_usd,
            "entry_px": spot_px,
            "score": best_score,
            "why": best_why,
            "alpaca_status": (alpaca_receipt or {}).get("status"),
        })
        held_tickers.add(tkr)
        sector_counts[sec] = sector_counts.get(sec, 0) + 1
        if direction == "bearish" or sk in ("put_spread", "equity_short", "long_put"):
            bear_count += 1
        else:
            bull_count += 1
        slots_open -= 1

    return {
        "skipped": False,
        "handle": user_handle,
        "mandate": prefs.get("label"),
        "nav_usd": nav_usd,
        "open_after": len(remaining_open) + len(executed),
        "target_positions": target_pos,
        "auto_closed_count": len(auto_closed),
        "auto_closed": auto_closed,
        "auto_executed_count": len(executed),
        "auto_executed": executed,
        "duplicates_cleaned": len(dup_ids),
        "ran_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_trade_tracker(
    admin_db: Database,
    app_db: Database,
    *,
    user_id: UUID,
    user_handle: str = "bud",
    nav_override_usd: float | None = None,
) -> dict[str, Any]:
    """Returns rich executed-trade tracking data (open + closed) + waiting queue for the Trade Tracker UI."""
    prefs = load_user_portfolio_prefs(admin_db, user_id)
    nav_usd = float(nav_override_usd) if (nav_override_usd and nav_override_usd > 1000) else float(prefs.get("nav_usd") or DEFAULT_NAV_USD)
    paper_book = fetch_user_paper_book(admin_db, app_db, user_id)
    trades = paper_book.get("trades") or []
    cids = list({int(t["company_id"]) for t in trades})

    # Pull live signals, IV30/IVR, next events, lead & bear critic theses, and approval execution origin
    sig_map: dict[int, dict[str, Any]] = {}
    vol_map: dict[int, dict[str, Any]] = {}
    ev_map: dict[int, dict[str, Any]] = {}
    thesis_map: dict[int, dict[str, Any]] = {}
    decided_via_by_node: dict[int, dict[str, Any]] = {}

    if cids:
        with admin_db.connection() as conn:
            for r in conn.execute(
                """
                SELECT company_id, consensus_score::float8 AS consensus_score,
                       bullish_desks, bearish_desks, desks_reporting
                FROM v_user_consensus_signals
                WHERE user_id = %s AND company_id = ANY(%s)
                """,
                (user_id, cids),
            ).fetchall():
                sig_map[int(r["company_id"])] = dict(r)

            for r in conn.execute(
                """
                SELECT DISTINCT ON (company_id)
                       company_id,
                       ROUND((iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM options_surface_daily
                WHERE company_id = ANY(%s)
                ORDER BY company_id, trade_date DESC
                """,
                (cids,),
            ).fetchall():
                vol_map[int(r["company_id"])] = dict(r)

            for r in conn.execute(
                """
                SELECT DISTINCT ON (company_id)
                       company_id, event_date, event_type, title
                FROM corporate_events
                WHERE company_id = ANY(%s) AND event_date >= CURRENT_DATE
                ORDER BY company_id, event_date ASC
                """,
                (cids,),
            ).fetchall():
                ev_map[int(r["company_id"])] = dict(r)

            for r in conn.execute(
                """
                SELECT c.id AS company_id,
                       lead.summary AS lead_thesis,
                       lead.desk_code AS lead_desk,
                       bc.summary AS bear_critic_thesis
                FROM companies c
                LEFT JOIN LATERAL (
                    SELECT summary, desk_code FROM v_latest_fresh_verdicts
                    WHERE company_id = c.id AND desk_code <> 'bear_critic' AND stance <> 0
                    ORDER BY verified_provenance DESC, confidence DESC LIMIT 1
                ) lead ON true
                LEFT JOIN LATERAL (
                    SELECT summary FROM v_latest_fresh_verdicts
                    WHERE company_id = c.id AND desk_code = 'bear_critic'
                    ORDER BY as_of_ts DESC LIMIT 1
                ) bc ON true
                WHERE c.id = ANY(%s)
                """,
                (cids,),
            ).fetchall():
                thesis_map[int(r["company_id"])] = dict(r)

    with app_db.user_rls_transaction(user_id) as conn:
        for r in conn.execute(
            """
            SELECT trade_idea_node_id, id AS approval_id, decided_via, decision_note, decided_at
            FROM trade_approvals
            WHERE user_id = %s AND decision = 'approved'
            ORDER BY decided_at DESC LIMIT 200
            """,
            (user_id,),
        ).fetchall():
            if r["trade_idea_node_id"] is not None:
                decided_via_by_node[int(r["trade_idea_node_id"])] = dict(r)

        # Also fetch private_notional_usd and trade_idea_node_id per trade
        priv_rows = conn.execute(
            """
            SELECT id, trade_idea_node_id, private_notional_usd::float8 AS private_notional_usd
            FROM user_trades
            WHERE user_id = %s
            ORDER BY opened_at DESC LIMIT 120
            """,
            (user_id,),
        ).fetchall()
        priv_map = {str(r["id"]): dict(r) for r in priv_rows}

        # Top queued proposals waiting for open slots or sector room
        pending_rows = conn.execute(
            """
            SELECT a.id, a.company_id, c.ticker, c.name, c.sector, a.proposed_structure, a.created_at,
                   b.close::float8 AS spot_px,
                   ev.event_date AS next_event_date, ev.event_type AS next_event_type, ev.title AS next_event_title,
                   lead.summary AS lead_thesis, lead.desk_code AS lead_desk,
                   bc.summary AS bear_critic_thesis,
                   ROUND((osurf.iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                   ROUND(osurf.iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
            FROM trade_approvals a
            JOIN companies c ON c.id = a.company_id
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1) b ON true
            LEFT JOIN LATERAL (SELECT event_date, event_type, title FROM corporate_events WHERE company_id = c.id AND event_date >= CURRENT_DATE ORDER BY event_date ASC LIMIT 1) ev ON true
            LEFT JOIN LATERAL (SELECT summary, desk_code FROM v_latest_fresh_verdicts WHERE company_id = c.id AND desk_code <> 'bear_critic' AND stance <> 0 ORDER BY verified_provenance DESC, confidence DESC LIMIT 1) lead ON true
            LEFT JOIN LATERAL (SELECT summary FROM v_latest_fresh_verdicts WHERE company_id = c.id AND desk_code = 'bear_critic' ORDER BY as_of_ts DESC LIMIT 1) bc ON true
            LEFT JOIN LATERAL (SELECT iv30, iv_rank_252d FROM options_surface_daily WHERE company_id = c.id ORDER BY trade_date DESC LIMIT 1) osurf ON true
            WHERE a.user_id = %s AND a.decision = 'pending'
            ORDER BY a.created_at DESC
            LIMIT 40
            """,
            (user_id,),
        ).fetchall()

    # Build enriched executed trade cards
    enriched_trades: list[dict[str, Any]] = []
    open_trades_list = [t for t in trades if t.get("status") == "open"]
    held_tickers = {str(t["ticker"]).upper() for t in open_trades_list}
    sector_counts: dict[str, int] = {}
    for t in open_trades_list:
        s = str(t.get("sector") or "Other")
        sector_counts[s] = sector_counts.get(s, 0) + 1

    total_pnl_usd = 0.0
    auto_exec_cnt = 0

    # Compute Baseline-Diff Re-Assessment (entry drift + active SEC premise revocations)
    entry_drift_map: dict[str, dict[str, Any]] = {}
    try:
        from bfc.ops.thesis_drift import get_positions_entry_drift_map

        with admin_db.connection() as conn:
            entry_drift_map = get_positions_entry_drift_map(conn, trades, user_id=user_id)
    except Exception:  # noqa: BLE001
        entry_drift_map = {}

    for t in trades:
        tid = str(t["id"])
        cid = int(t["company_id"])
        priv = priv_map.get(tid) or {}
        node_id = priv.get("trade_idea_node_id")
        app_meta = decided_via_by_node.get(int(node_id)) if node_id is not None else None
        decided_via = str((app_meta or {}).get("decided_via") or "")
        is_auto = decided_via.startswith("auto_mandate") or "[Auto-Executed" in str(t.get("thesis_note") or "")
        if is_auto:
            auto_exec_cnt += 1

        spec = t.get("structure_spec") or {}
        sk = str(t.get("structure_kind") or "equity_long")
        is_bear = t.get("direction") == "bearish" or sk in ("put_spread", "equity_short")
        wt_pct = float(t.get("pct_portfolio_wt") or 1.5)
        alloc_usd = float(priv.get("private_notional_usd") or 0.0) or round(nav_usd * (wt_pct / 100.0), 2)
        live_pct = float(t.get("live_pct") or 0.0)
        live_r = float(t.get("live_r") or 0.0)
        pnl_usd = round(alloc_usd * (live_pct / 100.0), 2)
        total_pnl_usd += pnl_usd

        sig = sig_map.get(cid) or {}
        vol = vol_map.get(cid) or {}
        ev = ev_map.get(cid) or {}
        th = thesis_map.get(cid) or {}

        cur_cs = sig.get("consensus_score")
        entry_cs = spec.get("consensus_score")
        thesis_intact = True
        if cur_cs is not None:
            signed = (-float(cur_cs)) if is_bear else float(cur_cs)
            if signed < float(prefs.get("min_consensus_hold") or 0.25):
                thesis_intact = False

        enriched_trades.append({
            "trade_id": tid,
            "approval_id": (app_meta or {}).get("approval_id"),
            "ticker": t["ticker"],
            "name": t.get("name") or t["ticker"],
            "sector": t.get("sector") or "Other",
            "structure_kind": sk,
            "structure_spec": spec,
            "direction": t.get("direction") or ("bearish" if is_bear else "bullish"),
            "status": t.get("status"),
            "execution_mode": "auto_mandate" if is_auto else "manual",
            "decided_via": decided_via or ("auto_mandate" if is_auto else "manual"),
            "executed_at": t["opened_at"].isoformat() if hasattr(t.get("opened_at"), "isoformat") else str(t.get("opened_at") or ""),
            "closed_at": t["closed_at"].isoformat() if hasattr(t.get("closed_at"), "isoformat") else (str(t["closed_at"]) if t.get("closed_at") else None),
            "entry_px": t.get("entry_px"),
            "mark_px": t.get("mark_px"),
            "exit_px": t.get("exit_px"),
            "live_pct": round(live_pct, 2),
            "live_r": round(live_r, 2),
            "pnl_usd": pnl_usd,
            "allocated_usd": round(alloc_usd, 2),
            "pct_portfolio_wt": wt_pct,
            "risk_r_budget": t.get("risk_r_budget"),
            "entry_consensus": float(entry_cs) if entry_cs is not None else None,
            "current_consensus": round(float(cur_cs), 3) if cur_cs is not None else None,
            "desks_reporting": sig.get("desks_reporting"),
            "thesis_intact": thesis_intact,
            "entry_drift": entry_drift_map.get(tid),
            "active_revocation": (entry_drift_map.get(tid) or {}).get("active_revocation"),
            "iv30_pct": vol.get("iv30_pct"),
            "iv_rank_52w": vol.get("iv_rank_52w"),
            "next_event_date": str(ev["event_date"]) if ev.get("event_date") else None,
            "next_event_type": ev.get("event_type"),
            "next_event_title": ev.get("title"),
            "lead_thesis": th.get("lead_thesis") or spec.get("rationale") or t.get("thesis_note") or "",
            "lead_desk": th.get("lead_desk"),
            "bear_critic_thesis": th.get("bear_critic_thesis") or "",
            "thesis_note": t.get("thesis_note") or "",
        })

    # Score & annotate queued proposals (deduped by ticker)
    today_d = date.today()
    q_squeeze_by_cid: dict[int, dict[str, Any]] = {}
    try:
        from bfc.ops.credit_context import load_ticker_short_squeeze_map

        q_cids = [int(r["company_id"]) for r in pending_rows if r.get("company_id") is not None]
        if q_cids:
            with admin_db.connection() as conn:
                q_squeeze_by_cid = load_ticker_short_squeeze_map(conn, q_cids)
    except Exception:  # noqa: BLE001
        q_squeeze_by_cid = {}
    q_bull = sum(
        1 for t in open_trades_list
        if not (t.get("direction") == "bearish" or str(t.get("structure_kind") or "") in ("put_spread", "equity_short", "long_put"))
    )
    q_bear = len(open_trades_list) - q_bull
    queued_out: list[dict[str, Any]] = []
    seen_q: set[str] = set()
    for r in pending_rows:
        tkr = str(r["ticker"]).upper()
        if tkr in seen_q:
            continue
        seen_q.add(tkr)
        d = dict(r)
        ok, sc, why = _score_pending_proposal_for_mandate(
            d,
            held_tickers=held_tickers,
            sector_counts=sector_counts,
            total_open=len(open_trades_list),
            prefs=prefs,
            today=today_d,
            bull_count=q_bull,
            bear_count=q_bear,
            squeeze_gate=q_squeeze_by_cid.get(int(d["company_id"])) if d.get("company_id") is not None else None,
        )
        wait_reason = (
            f"Ready for next open slot ({why})"
            if ok and len(open_trades_list) >= int(prefs.get("target_positions") or 15)
            else (f"Eligible — click Sync Mandate to auto-execute ({why})" if ok else why)
        )
        queued_out.append({
            "approval_id": int(d["id"]),
            "ticker": tkr,
            "name": d.get("name") or tkr,
            "sector": d.get("sector") or "Other",
            "proposed_structure": d.get("proposed_structure") or {},
            "spot_px": d.get("spot_px"),
            "created_at": d["created_at"].isoformat() if hasattr(d.get("created_at"), "isoformat") else str(d.get("created_at") or ""),
            "eligible": ok,
            "mandate_score": sc,
            "wait_reason": wait_reason,
            "iv30_pct": d.get("iv30_pct"),
            "iv_rank_52w": d.get("iv_rank_52w"),
            "next_event_date": str(d["next_event_date"]) if d.get("next_event_date") else None,
            "next_event_type": d.get("next_event_type"),
            "next_event_title": d.get("next_event_title"),
            "lead_thesis": d.get("lead_thesis") or "",
            "lead_desk": d.get("lead_desk"),
            "bear_critic_thesis": d.get("bear_critic_thesis") or "",
        })
    queued_out.sort(key=lambda x: (0 if x["eligible"] else 1, -(x["mandate_score"] or 0.0)))

    s = paper_book.get("summary") or {}
    return {
        "handle": user_handle,
        "summary": {
            "open_trades": s.get("open_trades", 0),
            "closed_trades": s.get("closed_trades", 0),
            "total_trades": s.get("total_trades", 0),
            "target_positions": int(prefs.get("target_positions") or 15),
            "win_rate_pct": s.get("win_rate_pct"),
            "avg_return_pct": s.get("avg_return_pct"),
            "total_r": s.get("total_r", 0.0),
            "total_pnl_usd": round(total_pnl_usd, 2),
            "auto_executed_count": auto_exec_cnt,
            "queued_count": len(queued_out),
            "queued_eligible_count": sum(1 for q in queued_out if q["eligible"]),
            "auto_execute_enabled": bool(prefs.get("auto_execute_enabled", True)),
            "mandate_label": prefs.get("label"),
            "max_sector_pct": prefs.get("max_sector_pct"),
            "max_risk_per_trade_pct": prefs.get("max_risk_per_trade_pct"),
            "nav_usd": round(nav_usd, 2),
        },
        "trades": enriched_trades,
        "queued": queued_out[:25],
    }
